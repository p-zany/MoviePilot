"""
把宿主已过滤的种子和插件的独立搜索候选投影为资源，不提交获取任务。
"""

import asyncio
import inspect
import re
from collections.abc import Sequence
from typing import Optional, TypedDict

from app.application.subscription.activity import current_activity_run
from app.domain.context import Context, MediaInfo
from app.domain.resources import (
    BUILTIN_BT_SOURCE_ID,
    BUILTIN_BT_TYPE_ID,
    Resource,
    SearchRequest,
)
from app.domain.search import search_page_signature, search_resource_id
from app.runtime.extensions.plugin.resources import RegisteredSource, ResourceRegistry
from app.runtime.log import bind_plugin_instance, logger
from app.schemas.download import ResourceDownloadRequest
from app.schemas.media import resolve_media_identity
from app.schemas.types import MediaSource, MediaType

# 含排队在内的单轮等待上限，避免慢源让整页结果一直不能交付。
_SOURCE_TIMEOUT_SECONDS = 20.0
_MAX_ACTIVE_SOURCES = 4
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
    if candidate.match_warning:
        if request.media_type != MediaType.TV.value or len(candidate.episodes) > 1:
            return False
        if not candidate.episodes:
            # 来源没有提议单集身份时，只能查看，不根据本次请求补齐集号。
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
        # 只有两个经过资源契约校验的顶层地址可含网址。仍须递归检查扩展属性和其他展示值。
        public = candidate.model_dump(mode="json", exclude={"page_url", "thumbnail_url", "source_name"})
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


async def _search_source(
    registry: ResourceRegistry, source: RegisteredSource, request: SearchRequest, limit: asyncio.Semaphore,
    *, subscription: bool,
) -> list[Resource]:
    """
    在请求的并发与时间限制内调用一个来源；等待名额期间被停用的实例不能再调用。
    """
    try:
        async with asyncio.timeout(_SOURCE_TIMEOUT_SECONDS) as deadline, limit:
            if not registry.is_current(source):
                return []
            with bind_plugin_instance(source.plugin_id):
                if subscription:
                    method = getattr(source.source, "search_subscription", None)
                    if not inspect.iscoroutinefunction(method):
                        return []
                    items = await method(request)
                else:
                    items = await source.source.search(request)
                # 插件可能捕获取消后自行返回；逾期或已卸载的实例不再执行其属性校验器。
                if deadline.expired():
                    raise TimeoutError
                if not registry.is_current(source):
                    return []
                if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
                    raise ValueError("来源未返回候选序列")
                candidates = [candidate for item in items if (candidate := _validate(source, request, item))]
                available = _downloadable_types(registry, source, request, candidates)
                # 始终覆盖插件自报的注册批次和下载能力。最终合并前还要复查注册是否仍有效。
                return [
                    item.model_copy(update={
                        "source_name": source.source_name,
                        "registration_id": source.registration_id,
                        "can_download": (
                            item.type_id in available and resource_selection(item) is not None
                        ),
                    })
                    for item in candidates
                ]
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
) -> list[Resource]:
    """
    仅向显式支持自动匹配的来源申请订阅需要的电影或缺集，绝不回退到普通手动搜索。

    :param media: 宿主确认的订阅目标
    :param season: 电视剧季号，电影留空
    :param episodes: 本次允许补齐的具体集号，电影为空
    :param registry: 当前订阅链注入的资源注册表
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
    items = await _search(registry, request, subscription=True)
    return [item for item in items if item.can_download and not item.match_warning]


async def _search(
    registry: ResourceRegistry, request: SearchRequest, *, subscription: bool, outcomes: Optional[set[str]] = None,
) -> list[Resource]:
    """
    手动与订阅共用并发上限、注册快照和候选校验，按版本和季集身份去重。
    """
    sources = registry.source_snapshot()
    if not sources:
        return []
    limit = asyncio.Semaphore(_MAX_ACTIVE_SOURCES)
    batches = await asyncio.gather(
        *(_search_source(registry, source, request, limit, subscription=subscription) for source in sources),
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
