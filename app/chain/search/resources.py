"""
把宿主已过滤的种子和插件的独立搜索候选投影为资源，不提交获取任务。
"""

import asyncio
import inspect
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional, TypedDict

from app.application.subscription.activity import current_activity_run
from app.chain.search.contract import _SearchOwnerBase
from app.chain.tmdb import TmdbChain
from app.domain.context import Context, MediaInfo
from app.domain.resources import (
    BUILTIN_BT_SOURCE_ID,
    BUILTIN_BT_TYPE_ID,
    Resource,
    ResourceExpansion,
    ResourceGroup,
    SearchRequest,
    SubscriptionGroup,
    validate_source_keys,
)
from app.domain.search import search_page_signature, search_resource_id
from app.runtime.extensions.plugin.resources import RegisteredSource, ResourceRegistry
from app.runtime.log import bind_plugin_instance, logger
from app.schemas.download import ResourceDownloadRequest
from app.schemas.media import resolve_media_identity
from app.schemas.types import MediaSource, MediaType

if TYPE_CHECKING:
    from app.schemas.context import Context as SearchContext
    from app.schemas.search import SearchGroupRequest, SearchGroupResult, SearchLastContextData

# 含排队在内的单轮等待上限，避免慢源让整页结果一直不能交付。
_SOURCE_TIMEOUT_SECONDS = 20.0
_MAX_ACTIVE_SOURCES = 4
# 独立订阅刷新以分钟计，拒绝越界声明，防止错误配置造成高频查询。
_MIN_REFRESH_MINUTES = 15
_MAX_REFRESH_MINUTES = 7 * 24 * 60
# 单次补查只取前一百条。核对未知集号时，每个来源至多查询四季的分集资料。
_MAX_EXPANSION_ITEMS = 100
_MAX_CHOICE_SEASONS = 4
# 每个来源的分集核验共享总预算，给候选投影预留时间。
_CHOICE_TIMEOUT_SECONDS = 3.0
_PROJECTION_RESERVE_SECONDS = 0.1
# 分组补查共用名额且不排队，同一用户限一次在途请求，进程内共用四个名额。
_expansion_guard = threading.Lock()
_active_expansions: set[int] = set()
# 除类型校验外，拒绝扩展属性中常见的凭据字段和传输地址。来源只需提供稳定标识。
_PRIVATE_FIELD = re.compile(
    r"(?:cookie|authorization|password|passkey|secret|token|ticket|api[_-]?key|signature|enclosure)$", re.I
)
_PRIVATE_VALUE = re.compile(
    r"://|magnet:\?|(?:^|[?&\s])(?:cookie|authorization|passkey|sig|token|ticket|api[_-]?key|signature)\s*[:=]",
    re.I,
)


def _is_public(value: object) -> bool:
    """
    检查规范化后的展示值和嵌套属性，不把拒绝的值写入日志。
    """
    if isinstance(value, str):
        return not _PRIVATE_VALUE.search(value)
    if isinstance(value, dict):
        return all(not _PRIVATE_FIELD.search(key) and _is_public(key) and _is_public(item)
                   for key, item in value.items())
    if isinstance(value, list):
        return all(_is_public(item) for item in value)
    return True


def _text(value: object) -> Optional[str]:
    """
    清理媒体资料中的多余空白，未知值保持空缺。
    """
    return (" ".join(value.split()) or None) if isinstance(value, str) else None


def _director(media: MediaInfo) -> tuple[Optional[str], Optional[str]]:
    """
    优先使用有明确导演职务的演职员，缺少职务时保留首位可用姓名。
    """
    fallback: tuple[Optional[str], Optional[str]] = (None, None)
    for person in media.directors or ():
        if not isinstance(person, dict) or person.get("job") not in (None, "Director", "导演"):
            continue
        names = _text(person.get("name")), _text(person.get("original_name"))
        if any(names):
            if person.get("job"):
                return names
            if not any(fallback):
                fallback = names
    return fallback


class _Identity(TypedDict, total=False):
    """
    仅在三个字段完整时传入检索契约，避免从候选标题猜测媒体编号。
    """

    # 元数据来源枚举值
    media_source: str
    # 宿主媒体类型枚举值
    media_type: str
    # 对应来源内的原生编号
    media_id: str


def _identity(media: Optional[MediaInfo]) -> _Identity:
    """
    仅投影已识别的完整媒体身份，未知类型和零编号不作绑定。
    """
    source, media_id = resolve_media_identity(media=media)
    if not media or not source or not media_id:
        return {}
    if not isinstance(media.type, MediaType) or media.type == MediaType.UNKNOWN:
        return {}
    return {"media_source": source.value, "media_type": media.type.value, "media_id": media_id}


def torrent_resource(context: Context) -> Optional[Resource]:
    """
    为已通过原有搜索流程的种子补充内置资源身份，保留原种子和下载语义。

    :param context: 宿主原有搜索上下文
    :return: 按站点编号和原有去重键取摘要的候选，无法安全投影时留空
    """
    torrent = context.torrent_info
    if not torrent or not (title := _text(torrent.title)):
        return None
    media = context.media_info if isinstance(context.media_info, MediaInfo) else None
    key = search_page_signature((str(torrent.site), search_resource_id(torrent)))
    if not key:
        return None
    try:
        candidate = Resource(
            type_id=BUILTIN_BT_TYPE_ID, source_id=BUILTIN_BT_SOURCE_ID,
            resource_id=key, title=title, **_identity(media),
        )
    except ValueError:
        return None
    return candidate if _is_public(candidate.model_dump(mode="json")) else None


def _request(
    media: MediaInfo, season: Optional[int], raw_title: bool, episodes: tuple[int, ...] = (),
) -> Optional[SearchRequest]:
    """
    关键词搜索不冒充已识别媒体；详情搜索只传递检索必要的字段。
    """
    title = _text(media.title)
    if not title:
        return None
    if raw_title:
        return SearchRequest(query=title)
    identity = _identity(media)
    if not identity or (media.type == MediaType.TV and media.episode_group):
        return None
    director, original_director = _director(media)
    year = str(media.year or "")
    return SearchRequest(
        query=title, season=season, episodes=episodes, **identity,
        year=int(year) if re.fullmatch(r"[12][0-9]{3}", year) else None,
        original_title=_text(media.original_title), en_title=_text(media.en_title),
        director=director, original_director=original_director,
        runtime_minutes=media.runtime if type(media.runtime) is int and media.runtime > 0 else None,
    )


def _matches(request: SearchRequest, candidate: Resource) -> bool:
    """
    详情候选必须回传本次媒体身份和指定季，电影不接受季集声明。
    """
    if request.media_id is not None and (
        request.media_source != candidate.media_source or request.media_type != candidate.media_type
        or request.media_id != candidate.media_id
    ):
        return False
    if candidate.media_type == MediaType.MOVIE.value and candidate.season is not None:
        return False
    if request.season is not None and request.season != candidate.season:
        return False
    if candidate.view_only or request.media_type == MediaType.MOVIE.value:
        return True
    if candidate.match_warning:
        if request.media_type != MediaType.TV.value or len(candidate.episodes) > 1:
            return False
        if not candidate.episodes:
            # 未识别集号时不根据请求猜测，仅允许在核实范围中手动选择。
            return True
    return not request.episodes or (len(candidate.episodes) == 1 and candidate.episodes[0] in request.episodes)


def _validate(source: RegisteredSource, request: SearchRequest, value: object) -> Optional[Resource]:
    """
    以注册时的来源和类型子集为准，单条无效候选不影响同批其它版本。
    """
    try:
        if not isinstance(value, Resource) or value.source_id != source.source_id:
            return None
        declared = source.types.get(value.type_id)
        if not declared:
            return None
        candidate = declared.validate_resource(value)
        # 只有经过契约白名单校验的地址例外；分组说明和编号同样要进行公开性检查。
        public = candidate.model_dump(mode="json", exclude={
            "page_url": True, "thumbnail_url": True, "source_name": True, "groups": {"__all__": {"page_url"}},
        })
        if _matches(request, candidate) and _is_public(public):
            return candidate
    # 扩展属性的验证器和序列化器由插件提供，异常正文可能含原始资源。
    except Exception:  # noqa: BLE001
        logger.debug(f"忽略来源 {source.source_id} 的无效资源")
    return None


def resource_selection(item: Resource) -> Optional[ResourceDownloadRequest]:
    """
    用下载接口的同一份身份约束判断候选，保留无法直接交付的只读结果。

    :param item: 已按来源类型校验的资源候选
    :return: 可提交的电影或单集身份，缺失身份或多集包返回空
    """
    if item.view_only or item.episode_choices or (item.match_level in ("possible", "low") and not item.match_warning):
        return None
    try:
        identity = item.model_dump(include=set(ResourceDownloadRequest.model_fields), exclude_defaults=True)
        return ResourceDownloadRequest.model_validate(identity)
    except ValueError:
        return None


def _downloadable_types(
    registry: ResourceRegistry, source: RegisteredSource, request: SearchRequest, items: Sequence[Resource],
) -> set[str]:
    """
    仅在详情检索时按候选类型核对本批次的同步交付能力。

    :return: 可展示下载入口的类型。获取方声明异常时保留检索结果，提交时由下载链独立鉴权。
    """
    if request.media_source != MediaSource.TMDB.value:
        return set()
    available: set[str] = set()
    for type_id in {item.type_id for item in items}:
        try:
            if registry.staged_provider(source, type_id) is not None:
                available.add(type_id)
        except Exception:  # noqa: BLE001
            logger.debug(f"来源 {source.source_id} 的 {type_id} 获取方不可用")
    return available


def select_episode(item: Resource, episodes: tuple[int, ...]) -> Optional[Resource]:
    """
    将已核实范围内的一次人工选择落实为具体单集，不得改写已声明集号的资源。

    :param item: 宿主留存的候选
    :param episodes: 本次选择的集号，电影为空
    :return: 具备明确目标的候选，不符合范围返回空
    """
    if item.view_only:
        return None
    if not item.episode_choices:
        return item
    if item.episodes or not item.match_warning or len(episodes) != 1 or episodes[0] not in item.episode_choices:
        return None
    return item.model_copy(update={"episodes": episodes, "episode_choices": ()})


async def _verified_choices(request: SearchRequest, season: int, stop: float) -> set[int]:
    """
    独立核验原始分集编号，缺失、重复或有歧义的资料不授予手动选择权限。
    """
    if request.media_source != MediaSource.TMDB.value or not request.media_id or request.media_type != MediaType.TV.value:
        return set()
    try:
        async with asyncio.timeout_at(stop) as budget:
            rows = await TmdbChain().async_tmdb_episodes(tmdbid=int(request.media_id), season=season)
        if budget.expired():
            return set()
        numbers = {row.episode_number for row in rows if row.season_number == season}
        if len(numbers) != len(rows):
            return set()
        return {n for n in numbers if type(n) is int and n > 0 and (not request.episodes or n in request.episodes)}
    except Exception as error:  # noqa: BLE001
        logger.debug(f"未能核实手动选集范围：{type(error).__name__}")
        return set()


async def _manual_choices(
    request: SearchRequest, items: list[Resource], source_deadline: Optional[float],
) -> list[Resource]:
    """
    只收窄来源声明的范围，按季复用核验结果，核验失败仍保留可浏览的候选。
    """
    clock = asyncio.get_running_loop().time
    stop = clock() + _CHOICE_TIMEOUT_SECONDS
    if source_deadline is not None:
        stop = min(stop, source_deadline - _PROJECTION_RESERVE_SECONDS)
    verified: dict[int, set[int]] = {}
    result = []
    for item in items:
        if not item.episode_choices:
            result.append(item)
            continue
        allowed: set[int] = set()
        season = item.season
        if season is not None and not item.episodes and not item.view_only and item.match_warning:
            if season not in verified and len(verified) < _MAX_CHOICE_SEASONS and clock() < stop:
                verified[season] = await _verified_choices(request, season, stop)
            allowed = verified.get(season, set())
        choices = tuple(sorted(allowed.intersection(item.episode_choices)))
        result.append(item.model_copy(update={"episode_choices": choices, "view_only": not choices}))
    return result


def automatic_resource(item: Resource) -> bool:
    """
    自动检索仅接受无须人工干预的明确结果，兼容尚未声明匹配等级的来源。
    """
    return not (item.view_only or item.match_warning or item.episode_choices) and item.match_level in (None, "high")


def _member(item: Resource, anchor: "SearchGroupRequest") -> Optional[ResourceGroup]:
    """
    以资源类型和分组编号核实来源声明的归属，隐藏成员可用于证明补查结果的范围。
    """
    if item.type_id != anchor.type_id:
        return None
    return next((group for group in item.groups if group.id == anchor.group_id), None)


def _subscription_types(
    registry: ResourceRegistry, source: RegisteredSource, media_type: str, *, method: Optional[str] = None,
) -> set[str]:
    """
    只向有对应媒体声明和可用交付方的来源发送订阅查询。单个插件不可用不影响其余来源。

    :param registry: 当前宿主的资源注册表
    :param source: 当前来源的注册快照
    :param media_type: 订阅的媒体类型
    :param method: 实际查询时要求的异步方法，列举选项时只检查类型
    :return: 可用于此订阅的资源类型标识
    """
    try:
        if method and not inspect.iscoroutinefunction(getattr(source.source, method, None)):
            return set()
        return {
            key for key, item in source.types.items()
            if media_type in item.subscription_media_types and registry.staged_provider(source, key) is not None
        }
    except Exception:  # noqa: BLE001
        logger.debug(f"来源 {source.source_id} 的订阅交付方不可用")
        return set()


def _subscription_query_types(
    registry: ResourceRegistry, source: RegisteredSource, media_type: str, group: Optional[SubscriptionGroup],
) -> set[str]:
    """
    计划刷新和实际执行共用能力校验。已绑定范围的来源不可退回到全范围查询。

    :param registry: 当前宿主的资源注册表
    :param source: 获准查询的来源快照
    :param media_type: 订阅的媒体类型
    :param group: 此来源的长期范围，普通查询留空
    :return: 可在此范围内自动交付的类型
    """
    if group is None:
        return _subscription_types(registry, source, media_type, method="search_subscription")
    if media_type != MediaType.TV.value or group.source_key != source.source_key:
        return set()
    types = _subscription_types(registry, source, media_type, method="search_group_subscription")
    return types & {group.type_id}


def subscription_refresh_minutes(
    registry: ResourceRegistry, source: RegisteredSource, media_type: str, group: Optional[SubscriptionGroup],
) -> Optional[int]:
    """
    在注册锁外读取来源当前的同步周期声明。未声明或重载中的来源不安排独立刷新。

    :param registry: 当前宿主的资源注册表
    :param source: 获准查询的来源快照
    :param media_type: 订阅的媒体类型
    :param group: 仅传此来源自己的范围，普通订阅留空
    :return: 有效的刷新分钟数，无法安排时返回 None
    """
    if not _subscription_query_types(registry, source, media_type, group):
        return None
    return _refresh_minutes(registry, source, group)


def _refresh_minutes(
    registry: ResourceRegistry, source: RegisteredSource, group: Optional[SubscriptionGroup],
) -> Optional[int]:
    """
    调用来源的可选周期方法，异常只记录类别，避免泄露插件配置或范围。

    :param registry: 当前宿主的资源注册表
    :param source: 已核实订阅能力的注册快照
    :param group: 当前来源的授权范围
    :return: 来源启用的合法周期，其他情况返回 None
    """
    try:
        with bind_plugin_instance(source.plugin_id):
            method = getattr(source.source, "subscription_refresh_minutes", None)
            if not callable(method) or inspect.iscoroutinefunction(method) or not registry.is_current(source):
                return None
            minutes = method(group.scope_id if group else None)
            if inspect.iscoroutine(minutes):
                minutes.close()
            if type(minutes) is int and _MIN_REFRESH_MINUTES <= minutes <= _MAX_REFRESH_MINUTES:
                return minutes if registry.is_current(source) else None
    except Exception as error:
        logger.debug(f"来源 {source.source_id} 的订阅刷新声明不可用（{type(error).__name__}）")
    return None


def subscription_source_options(
    registry: ResourceRegistry, media_type: str,
) -> list[dict[str, str | bool]]:
    """
    从本次注册快照生成可选来源，区分允许普通订阅和只能按组订阅的插件。

    :param registry: 宿主的资源能力注册表
    :param media_type: 电影或电视剧
    :return: 可公开展示的来源列表，不含插件对象、注册批次或指定范围
    """
    if media_type not in (MediaType.MOVIE.value, MediaType.TV.value):
        return []
    result: list[dict[str, str | bool]] = [
        {"id": BUILTIN_BT_SOURCE_ID, "name": "PT 站点", "can_search": True, "can_bind": False},
    ]
    for source in registry.source_snapshot():
        if not _subscription_types(registry, source, media_type):
            continue
        try:
            validate_source_keys([source.source_key])
            search = inspect.iscoroutinefunction(getattr(source.source, "search_subscription", None))
            bind = media_type == MediaType.TV.value and inspect.iscoroutinefunction(
                getattr(source.source, "search_group_subscription", None),
            )
        except Exception:  # noqa: BLE001
            logger.debug(f"来源 {source.source_id} 的订阅声明不可用")
            continue
        if (search or bind) and registry.is_current(source):
            result.append({"id": source.source_key, "name": source.source_name, "can_search": search, "can_bind": bind})
    return result


def validate_subscription_sources(
    registry: ResourceRegistry, media_type: str, sources: list[str], *,
    bound_key: str | None = None, existing: list[str] | None = None,
) -> None:
    """
    校验新授权。编辑时可保留暂不可用的原有来源，指定范围的来源不得无意转成全范围。

    :param registry: 宿主的资源能力注册表
    :param media_type: 本次订阅媒体类型
    :param sources: 将要写入的来源顺序
    :param bound_key: 同一目标已核实的指定来源
    :param existing: 同一订阅原有的来源顺序
    :raises ValueError: 包含未经授权的来源或移除了绑定项
    """
    keys = validate_source_keys(sources)
    if bound_key is not None and bound_key not in keys:
        raise ValueError("请先解除本季已指定的来源")
    if keys == [BUILTIN_BT_SOURCE_ID]:
        return
    options = {item["id"]: item for item in subscription_source_options(registry, media_type)}
    for key in keys:
        item = options.get(key)
        if existing and key in existing and item is None:
            continue
        if not item or not item["can_bind" if key == bound_key else "can_search"]:
            raise ValueError("订阅来源暂不可用或需要先指定范围")


def _subscribable(
    source: RegisteredSource, group: ResourceGroup, *, type_id: str, available: bool,
) -> bool:
    """
    订阅须有稳定范围、自动交付能力和来源明确授权。
    """
    return bool(
        available and group.visible and group.can_subscribe and group.scope_id
        and MediaType.TV.value in source.types[type_id].subscription_media_types
        and inspect.iscoroutinefunction(getattr(source.source, "search_group_subscription", None))
    )


def _groups(
    source: RegisteredSource, item: Resource, request: SearchRequest, *, available: bool,
) -> tuple[ResourceGroup, ...]:
    """
    来源决定分组。宿主仅收窄操作，隐藏成员、指定单集和不可用的交付方都不能授权整季入库。
    """
    expandable = inspect.iscoroutinefunction(getattr(source.source, "expand_group", None))
    return tuple(group.model_copy(update={
        "expand_label": group.expand_label if group.visible and expandable else None,
        "can_batch": group.visible and group.can_batch and available and not request.episodes,
        "scope_id": group.scope_id if group.visible and not request.episodes else None,
        "can_subscribe": _subscribable(
            source, group, type_id=item.type_id, available=available and not request.episodes,
        ),
    }) for group in item.groups)


def _project(
    source: RegisteredSource, request: SearchRequest, item: Resource, available: set[str], *,
    subscription: bool, group: Optional[SubscriptionGroup],
) -> Resource:
    """
    由宿主核实交付和分组操作。手动剧集详情以外不提供分组入口。
    """
    selected = select_episode(item, item.episode_choices[:1])
    manual_tv = (
        not subscription and item.season is not None and len(item.resource_id) <= 256
        and request.media_type == MediaType.TV.value and request.media_source == MediaSource.TMDB.value
    )
    supported = item.type_id in available
    groups = _groups(source, item, request, available=supported) if manual_tv else ()
    if group:
        # 指定订阅在获取前还会复核该证明，不能提前清除。
        groups = tuple(member for member in item.groups if member.visible and member.scope_id == group.scope_id)
    return item.model_copy(update={
        "source_name": source.source_name,
        "registration_id": source.registration_id,
        "can_download": supported and selected is not None and resource_selection(selected) is not None,
        "groups": groups,
        "season_episode_numbers": item.season_episode_numbers if manual_tv else (),
        "library_episodes": item.library_episodes if manual_tv else (),
    })


@dataclass(slots=True)
class _Expansion:
    """
    一次补查。是否还有后续页由来源独立于本页条目数量声明。

    :param anchor: 本人确认的组锚点
    :param known: 从同一快照提取的全部同范围候选
    :param has_more: 本页成功返回后是否可继续补查
    """

    anchor: "SearchGroupRequest"
    known: tuple[Resource, ...]
    has_more: bool = False

    async def query(self, source: RegisteredSource, request: SearchRequest) -> tuple[Resource, ...]:
        """
        来源仅接收隔离副本。无能力、非法返回或异常均不能关闭用户仍可重试的入口。
        """
        method = getattr(source.source, "expand_group", None)
        if not inspect.iscoroutinefunction(method):
            raise ValueError("来源未启用分组补查")
        copies = tuple(item.model_copy(deep=True) for item in self.known)
        result = await method(request, self.anchor.group_id, copies)
        if not isinstance(result, ResourceExpansion) or type(result.has_more) is not bool:
            raise ValueError("来源未返回有效的分组结果")
        self.has_more = result.has_more
        return result.items[:_MAX_EXPANSION_ITEMS]


async def _source_items(
    source: RegisteredSource, request: SearchRequest, subscription: bool, page: Optional[_Expansion],
    group: Optional[SubscriptionGroup],
) -> Sequence[object]:
    """
    分组补查和指定范围的订阅均须有对应的异步能力，不回退到普通搜索。
    """
    if page is not None:
        return await page.query(source, request)
    if group is not None:
        method = getattr(source.source, "search_group_subscription", None)
        if not inspect.iscoroutinefunction(method):
            return []
        items = await method(request, group.scope_id)
    elif subscription:
        method = getattr(source.source, "search_subscription", None)
        if not inspect.iscoroutinefunction(method):
            return []
        items = await method(request)
    else:
        items = await source.source.search(request)
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        raise ValueError("来源未返回候选序列")
    return items


def in_subscription_scope(item: Resource, group: SubscriptionGroup) -> bool:
    """
    展示分组可以跨重载变化，只以同一资源类型和来源证明的长期范围筛选。
    """
    return item.source_id == group.source_id and item.type_id == group.type_id and any(
        member.visible and member.scope_id == group.scope_id for member in item.groups
    )


async def _search_source(
    registry: ResourceRegistry, source: RegisteredSource, request: SearchRequest, limit: asyncio.Semaphore,
    *, subscription: bool, page: Optional[_Expansion] = None,
    group: Optional[SubscriptionGroup] = None,
) -> list[Resource]:
    """
    在请求的并发与时间限制内调用一个来源；等待名额期间被停用的实例不能再调用。
    """
    try:
        async with asyncio.timeout(_SOURCE_TIMEOUT_SECONDS) as deadline, limit:
            if not registry.is_current(source):
                return []
            with bind_plugin_instance(source.plugin_id):
                items = await _source_items(source, request, subscription, page, group)
                # 插件可能捕获取消后自行返回；逾期或已卸载的实例不再执行其属性校验器。
                if deadline.expired():
                    raise TimeoutError
                if not registry.is_current(source):
                    return []
                candidates = [candidate for item in items if (candidate := _validate(source, request, item))]
                if subscription:
                    candidates = [item for item in candidates if automatic_resource(item)]
                    if group is not None:
                        candidates = [item for item in candidates if in_subscription_scope(item, group)]
                if page is not None:
                    candidates = [
                        item for item in candidates if _member(item, page.anchor)
                        and (not request.episodes or not item.episodes or request.episodes == item.episodes)
                    ]
                available = _downloadable_types(registry, source, request, candidates)
            if not subscription:
                candidates = await _manual_choices(request, candidates, deadline.when())
                if not registry.is_current(source):
                    return []
            if deadline.expired():
                raise TimeoutError
            return [_project(source, request, item, available, subscription=subscription, group=group)
                    for item in candidates]
    # 单个来源超时或失败不取消其它来源，调用方的取消仍向上传播。
    except Exception as error:  # noqa: BLE001
        logger.warning(f"资源来源 {source.source_id} 检索失败：{type(error).__name__}")
        raise


async def search_resources(
    media: MediaInfo, *, season: Optional[int] = None, raw_title: bool = False,
    registry: Optional[ResourceRegistry] = None, episodes: tuple[int, ...] = (),
    outcomes: Optional[set[str]] = None,
) -> list[Resource]:
    """
    并发查询已启用的资源来源，按注册顺序和来源内排序合并，不参与订阅。

    :param media: 宿主本次识别结果或关键词
    :param season: 用户选择的季号，零表示特别篇
    :param episodes: 已指定的季内集号，空元组表示未指定
    :param raw_title: 是否为未绑定媒体身份的关键词检索
    :param registry: 当前处理链注入的资源注册表
    :param outcomes: 可选的本页调用结果集合，仅记录成功、超时或失败
    :return: 按类型、来源、来源内编号和季集去重的有效资源
    """
    if registry is None or current_activity_run() is not None:
        return []
    try:
        request = _request(media, season, raw_title, episodes)
    except ValueError:
        return []
    return await _search(registry, request, subscription=False, outcomes=outcomes) if request else []


async def search_subscription_resources(
    media: MediaInfo, *, season: Optional[int], episodes: tuple[int, ...], registry: ResourceRegistry,
    source_key: str, group: Optional[SubscriptionGroup] = None, outcomes: Optional[set[str]] = None,
    refresh: bool = False,
) -> list[Resource]:
    """
    仅向显式支持自动匹配的来源申请订阅需要的电影或缺集，绝不回退到普通手动搜索。

    :param media: 宿主确认的订阅目标
    :param season: 电视剧季号，电影留空
    :param episodes: 本次允许补齐的具体集号，电影为空
    :param source_key: 本轮唯一获准查询的来源，必须与指定范围的来源一致
    :param group: 用户核对的单一剧季来源，不存在对应插件实例或分组能力时不回退
    :param registry: 当前订阅链注入的资源注册表
    :param outcomes: 本轮唯一来源的实际查询结果，未发起查询时保持为空
    :param refresh: 独立周期任务还需复核来源当前仍启用该范围的刷新
    :return: 具备当前交付能力的候选，仍须由订阅链核实权限和选择唯一版本
    """
    if media.type == MediaType.TV:
        if season is None or not episodes:
            return []
    elif media.type != MediaType.MOVIE or season is not None or episodes:
        return []
    try:
        request = _request(media, season, False, episodes)
    except ValueError:
        return []
    if not request or request.media_source != MediaSource.TMDB.value:
        return []
    source = next((s for s in registry.source_snapshot() if s.source_key == source_key), None)
    if source is None:
        return []
    types = _subscription_query_types(registry, source, media.type.value, group)
    if not types or (refresh and _refresh_minutes(registry, source, group) is None):
        return []
    items = await _search(registry, request, subscription=True, group=group, selected=source, outcomes=outcomes)
    return [item for item in items if item.can_download and item.type_id in types]


async def _search(
    registry: ResourceRegistry, request: SearchRequest, *, subscription: bool, outcomes: Optional[set[str]] = None,
    group: Optional[SubscriptionGroup] = None, selected: Optional[RegisteredSource] = None,
) -> list[Resource]:
    """
    手动与订阅共用并发上限、注册快照和候选校验，按版本和季集身份去重。
    """
    sources = (selected,) if selected else registry.source_snapshot()
    if subscription and selected is None:
        return []
    if not sources:
        return []
    limit = asyncio.Semaphore(_MAX_ACTIVE_SOURCES)
    batches = await asyncio.gather(
        *(_search_source(registry, source, request, limit, subscription=subscription, group=group) for source in sources),
        return_exceptions=True,
    )
    unique: dict[tuple[str, str, str, Optional[int], tuple[int, ...]], Resource] = {}
    for source, batch in zip(sources, batches, strict=True):
        # 快源返回后，其它来源可能仍在等待，此时也可能发生重载。
        if not registry.is_current(source):
            continue
        if isinstance(batch, BaseException):
            if outcomes is not None:
                outcomes.add("timeout" if isinstance(batch, TimeoutError) else "error")
            continue
        if outcomes is not None:
            outcomes.add("success")
        for item in batch:
            unique.setdefault((item.type_id, item.source_id, item.resource_id, item.season, item.episodes), item)
    return list(unique.values())


def _in_scope(entry: "SearchContext", anchor: "SearchGroupRequest") -> bool:
    """
    只使用同批注册、同资源类型、同剧同季的手动搜索快照，排除种子和非目标媒体。
    """
    from app.schemas.context import MediaInfo as SearchMedia

    item, media = entry.resource, entry.media_info
    return bool(
        item and not entry.torrent_info and entry.media_info_is_target and entry.resource_source == "search"
        and isinstance(media, SearchMedia) and not media.episode_group
        and item.registration_id == anchor.registration_id and item.source_id == anchor.source_id
        and item.type_id == anchor.type_id and item.season == anchor.season
        and item.media_source == media.media_source == anchor.media_source
        and item.media_id == media.media_id == anchor.media_id
        and item.media_type == media.type == anchor.media_type
    )


def _resolve_request(
    context: "SearchLastContextData", anchor: "SearchGroupRequest", row: Optional["SearchContext"],
    *, require_open: bool = True,
) -> Optional[SearchRequest]:
    """
    恢复本人最近一次详情搜索的剧季和单集要求，禁止关键词和指定站点搜索绕行。
    """
    params = context.params
    if (
        params.get("result_type") != "torrent" or params.get("sites") or params.get("keyword")
        or params.get("media_source") != anchor.media_source or params.get("media_id") != anchor.media_id
        or params.get("type") not in ("", anchor.media_type)
        or params.get("season") not in ("", None, str(anchor.season))
        or not row or not row.media_info or not row.resource or not (member := _member(row.resource, anchor))
        or not member.visible or (require_open and not member.expand_label)
    ):
        return None
    media = MediaInfo()
    media.from_dict(row.media_info.model_dump())
    episode = params.get("episode")
    request = _request(media, anchor.season, False, (int(str(episode)),) if episode else ())
    return request if request and _matches(request, row.resource) else None


async def subscription_anchor(
    owner: _SearchOwnerBase, user_id: int, anchor: "SearchGroupRequest", *, bind: bool,
) -> tuple[SubscriptionGroup, SearchRequest, str]:
    """
    从本人最近一次整季详情搜索恢复订阅目标及来源。查看和解除不依赖当前是否开启自动入库。

    :param owner: 用户搜索快照及当前注册表
    :param user_id: 已核验的网页用户
    :param anchor: 前端所选分组中的一条视频身份
    :param bind: 是否要授予自动补缺权
    :return: 已确认的来源分组、搜索条件及用户快照版本
    :raises ValueError: 来源失效、分组不匹配或试图从单集扩大范围
    """
    from app.schemas.context import Context as SearchContext

    context, revision = await owner._search_state().async_context_version(user_id)
    row = next((
        entry for entry in context.results if isinstance(entry, SearchContext) and entry.resource
        and entry.resource.resource_id == anchor.resource_id and _in_scope(entry, anchor)
    ), None)
    request = _resolve_request(context, anchor, row, require_open=False)
    if not revision or not request or request.episodes or not row or not row.resource:
        raise ValueError("订阅目标已失效")
    item = row.resource
    source = next((s for s in owner.pluginmanager.resource_registry.source_snapshot()
                   if s.source_id == anchor.source_id and s.registration_id == anchor.registration_id), None)
    if not source or anchor.type_id not in source.types:
        raise ValueError("订阅来源已失效")
    member = _member(item, anchor)
    if not member or not member.visible or not member.scope_id:
        raise ValueError("未提供可管理的订阅范围")
    if bind and not _subscribable(
        source, member, type_id=item.type_id,
        available=item.type_id in _downloadable_types(owner.pluginmanager.resource_registry, source, request, [item]),
    ):
        raise ValueError("来源不支持订阅")
    return SubscriptionGroup(
        plugin_id=source.plugin_id, source_id=item.source_id, type_id=item.type_id,
        scope_id=member.scope_id, title=member.title,
    ), request, revision


def _restricted(group: ResourceGroup, previous: Optional[ResourceGroup]) -> ResourceGroup:
    """
    已有同组成员可以隐藏，但不能重新显示、替换订阅范围或放宽操作。
    """
    if not previous or not group.visible:
        return group
    if not previous.visible:
        return previous
    return group.model_copy(update={
        "scope_id": previous.scope_id,
        "can_batch": group.can_batch and previous.can_batch,
        "can_subscribe": group.can_subscribe and previous.can_subscribe and group.scope_id == previous.scope_id,
        "expand_label": group.expand_label if previous.expand_label else None,
    })


def _group_limits(items: tuple[Resource, ...]) -> dict[str, ResourceGroup]:
    """
    对可见成员取操作交集，避免来源利用另一个成员或返回顺序扩大已知组的权限。
    """
    limits: dict[str, ResourceGroup] = {}
    for item in items:
        for group in item.groups:
            if group.visible:
                limits[group.id] = _restricted(group, limits.get(group.id))
    return limits


def _updated_groups(
    item: Resource, current: Optional[Resource], limits: dict[str, ResourceGroup], retired: set[str],
) -> tuple[ResourceGroup, ...]:
    """
    新分组接收来源的初始声明，已全数移除的旧组重新出现时仅展示。
    """
    previous = {group.id: group for group in current.groups} if current else {}
    result = []
    for group in item.groups:
        if group.id in retired:
            group = group.model_copy(update={
                "scope_id": None, "expand_label": None, "can_subscribe": False, "can_batch": False,
            })
        else:
            group = _restricted(_restricted(group, limits.get(group.id)), previous.get(group.id))
            if group.visible:
                limits[group.id] = group
        result.append(group)
    return tuple(result)


def _merge_expansion(
    context: "SearchLastContextData", page: _Expansion, known: dict[str, "SearchContext"], items: list[Resource],
) -> "SearchGroupResult":
    """
    来源提交完整分组，已有候选仅更新分组。对同一组只允许收窄权限，关闭的组不能经其他补查重开。
    """
    from app.schemas.context import Context as SearchContext
    from app.schemas.search import SearchGroupResult

    row = known[page.anchor.resource_id]
    limits = _group_limits(page.known)
    original = set(limits)
    anchor = page.anchor
    scope = (anchor.registration_id, anchor.source_id, anchor.type_id, anchor.season)
    retired = {entry[-1] for entry in context.retired_groups if entry[:-1] == scope}
    label = limits[anchor.group_id].expand_label if page.has_more else None
    next_order = 1 + max(
        entry.resource.source_order or 0 for entry in context.results
        if isinstance(entry, SearchContext) and entry.resource and entry.resource.source_id == page.anchor.source_id
    )
    changed: dict[str, "SearchContext"] = {}
    for item in sorted(items, key=lambda value: value.source_order or 0):
        entry = known.get(item.resource_id)
        current = entry.resource if entry else None
        groups = _updated_groups(item, current, limits, retired)
        if entry and current:
            if groups == current.groups:
                continue
            entry.resource = current.model_copy(update={"groups": groups})
        else:
            extra = item.model_copy(update={"source_order": next_order, "groups": groups})
            next_order += 1
            entry = row.model_copy(update={"resource": extra})
            known[item.resource_id] = entry
            context.results.append(entry)
        changed[item.resource_id] = entry
    for cached in known.values():
        if cached.resource and (member := _member(cached.resource, page.anchor)) and member.visible:
            groups = tuple(
                group.model_copy(update={"expand_label": label}) if group.id == member.id else group
                for group in cached.resource.groups
            )
            cached.resource = cached.resource.model_copy(update={"groups": groups})
    remaining = {group.id for entry in known.values() if entry.resource for group in entry.resource.groups if group.visible}
    context.retired_groups.extend((*scope, key) for key in sorted(original - remaining - retired))
    return SearchGroupResult(items=list(changed.values()), has_more=page.has_more)


async def expand_resources(
    owner: _SearchOwnerBase, user_id: int, anchor: "SearchGroupRequest",
) -> Optional["SearchGroupResult"]:
    """
    仅为本人最新的电视剧搜索补充来源声明的分组成员。来源失败或快照更新时保留已有记录。

    :param owner: 提供当前来源注册表和用户搜索缓存的搜索链
    :param user_id: 已通过搜索权限检查的真实账号
    :param anchor: 最近结果中一条可展开记录的身份
    :return: 新增或分组变化的候选及能否继续补查，失效或失败返回空值
    """
    from app.schemas.context import Context as SearchContext

    with _expansion_guard:
        if user_id <= 0 or user_id in _active_expansions or len(_active_expansions) >= _MAX_ACTIVE_SOURCES:
            return None
        _active_expansions.add(user_id)
    try:
        state = owner._search_state()
        context, revision = await state.async_context_version(user_id)
        known = {
            entry.resource.resource_id: entry for entry in context.results
            if isinstance(entry, SearchContext) and entry.resource and _in_scope(entry, anchor)
        }
        if not revision or not (request := _resolve_request(context, anchor, known.get(anchor.resource_id))):
            return None
        registry = owner.pluginmanager.resource_registry
        source = next((item for item in registry.source_snapshot()
                       if item.source_id == anchor.source_id and item.registration_id == anchor.registration_id), None)
        if not source or anchor.type_id not in source.types:
            return None
        page = _Expansion(anchor, tuple(entry.resource for entry in known.values() if entry.resource))
        items = await _search_source(
            registry, source, request, asyncio.Semaphore(1), subscription=False, page=page,
        )
        changed = _merge_expansion(context, page, known, items)
        saved = await state.async_save_context(
            user_id, context, expected=revision, current=lambda: registry.is_current(source),
        )
        return changed if saved else None
    except Exception as error:  # noqa: BLE001
        logger.debug(f"资源补查未完成：{type(error).__name__}")
        return None
    finally:
        with _expansion_guard:
            _active_expansions.discard(user_id)
