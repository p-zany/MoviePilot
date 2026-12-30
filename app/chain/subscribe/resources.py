"""
按订阅保存的来源顺序补齐缺失目标，并核对本人指定的长期分组。
"""

import asyncio
import threading
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, Any, Optional, cast

from app.application.configuration import get_configured_system_config
from app.application.download.pending import pending_targets_for_scan
from app.application.history import scoped_download_owner
from app.application.subscription.activity import current_activity_run
from app.application.subscription.contract import SUBSCRIPTION_CREATED, SubscriptionSnapshot
from app.application.subscription.execution import SubscriptionExecutionContext
from app.chain.download import DownloadChain
from app.chain.download.acquisition import acquire_subscription_resource
from app.chain.search.execution import MediaSearchPlan
from app.chain.search.facade import SearchChain
from app.chain.search.resources import (
    search_subscription_resources,
    subscription_refresh_minutes,
    validate_subscription_sources,
)
from app.chain.search.scan import SearchScan, search_targets
from app.chain.subscribe.contract import _SubscribeOwnerBase
from app.chain.subscribe.metadata import SubscriptionSearchTarget
from app.chain.subscribe.policy import supports_online_target
from app.domain.context import MediaInfo
from app.domain.resources import BUILTIN_BT_SOURCE_ID, Resource, SearchRequest, SubscriptionGroup, validate_source_keys
from app.runtime.execution import await_task_to_terminal
from app.runtime.extensions.plugin.resources import ResourceRegistry
from app.runtime.features import media_enabled
from app.runtime.log import logger
from app.runtime.loop import main_loop_registry
from app.runtime.stop import runtime_stop_state
from app.runtime.tasks import get_task_registry
from app.schemas.common import JsonData
from app.schemas.media import resolve_media_identity
from app.schemas.types import MediaSource, MediaType, SystemConfigKey

if TYPE_CHECKING:
    from app.schemas.search import ResourceGroupSubscription, ResourceSubscriptionStatus

_GROUP_KEY = SystemConfigKey.SubscribeResourceGroups
_group_guard = threading.Lock()
_changing: set[tuple[str, str, int]] = set()


def _supported(item: SubscriptionSnapshot) -> bool:
    """
    只有启用中的普通订阅允许扩展来源自动交付。
    """
    return item.state in {"N", "R"} and media_enabled(item.type) and supports_online_target(item)


def _admin(owner: _SubscribeOwnerBase, item: SubscriptionSnapshot) -> bool:
    """
    订阅自动交付与网页手动交付要求相同的本地管理权限，同名新账号不能继承旧订阅。
    """
    if not item.owner_identity or not item.username:
        return False
    account = owner.user_repository.get_auth_by_name(name=item.username)
    return bool(
        account and account.user.account_type == "local" and account.user.is_active
        and account.user.is_superuser and account.user.notification_identity == item.owner_identity
    )


async def _group_work[T](operation: Callable[[], T]) -> T:
    """
    通过宿主任务表管理同步账号读取和订阅事务，取消请求时等短事务结束再释放分组操作名额。
    """
    task = get_task_registry().create_sync(operation, owner="subscribe.resources")
    try:
        return cast(T, await asyncio.shield(task))
    except asyncio.CancelledError:
        await await_task_to_terminal(task)
        raise


def _group_stamp(item: SubscriptionSnapshot) -> dict[str, Any]:
    """
    除活动编号外，核对账号及剧季，避免主键重用、转移或改季继承授权。
    """
    return {
        "subscription_id": item.id, "owner_identity": item.owner_identity, "media_source": item.media_source,
        "media_id": item.media_id, "media_type": item.type, "season": item.season,
    }


def _saved_group(item: SubscriptionSnapshot) -> Optional[SubscriptionGroup]:
    """
    顺序和范围同属一条订阅。只有尚未写入范围字段的旧订阅才读取历史绑定。
    """
    record = item.resource_binding
    if record is None:
        if not item.activity_key:
            return None
        entries = get_configured_system_config().get(_GROUP_KEY)
        if entries is None:
            return None
        if not isinstance(entries, dict):
            raise ValueError("分组状态不可用")
        if item.activity_key not in entries:
            return None
        record = entries[item.activity_key]
    elif record == {}:
        # 用户已经解除，不能再次继承只读的旧配置。
        return None
    elif not isinstance(record, dict) or not item.activity_key or record.get("activity_key") != item.activity_key:
        raise ValueError("原分组和当前订阅不一致")
    if not isinstance(record, dict) or record.get("target") != _group_stamp(item):
        raise ValueError("原分组和当前订阅不一致")
    return SubscriptionGroup.model_validate(record.get("group"))


def bound_group(item: SubscriptionSnapshot) -> Optional[SubscriptionGroup]:
    """
    读取同账号、同一活动剧季的有效范围。切换期间或绑定损坏时禁止放宽为普通搜索。

    :param item: 本轮订阅快照
    :return: 本人已经确认的分组，未绑定时返回 None
    :raises ValueError: 已保存的范围与当前剧季不符，或正在修改范围
    """
    if item.owner_identity and item.media_id and item.season is not None:
        with _group_guard:
            if (item.owner_identity, item.media_id, item.season) in _changing:
                raise ValueError("正在调整订阅分组")
    return _saved_group(item)


def source_order(item: SubscriptionSnapshot, group: Optional[SubscriptionGroup]) -> list[str]:
    """
    解析本次授权顺序。旧订阅只保留内置站点和此前已明确绑定的范围。

    :param item: 当前订阅快照
    :param group: 已核实的既有绑定
    :return: 按优先级排列的稳定来源键
    :raises ValueError: 已保存的顺序无效
    """
    if item.resource_sources is not None:
        return validate_source_keys(item.resource_sources)
    return validate_source_keys([BUILTIN_BT_SOURCE_ID, group.source_key]) if group else [BUILTIN_BT_SOURCE_ID]


def subscription_refresh_intervals(owner: _SubscribeOwnerBase, item: SubscriptionSnapshot) -> dict[str, int]:
    """
    只读取本人已授权在线来源的独立刷新周期，保留保存顺序，不发起资源搜索。

    :param owner: 当前订阅链，提供账号与插件注册表
    :param item: 首次执行或已生效的订阅快照
    :return: 来源键到刷新分钟数的映射，授权失效或仅选站点时为空
    """
    if (
        not item.activity_key or not _supported(item) or not resolve_media_identity(media=item)[1]
        or item.type not in (MediaType.MOVIE.value, MediaType.TV.value)
        or (item.type == MediaType.MOVIE.value) != (item.season is None)
        or (item.season is not None and item.season < 0)
    ):
        return {}
    try:
        group = bound_group(item)
        order = source_order(item, group)
    except ValueError:
        return {}
    if order == [BUILTIN_BT_SOURCE_ID] or (group and group.source_key not in order) or not _admin(owner, item):
        return {}
    registry: ResourceRegistry = owner.pluginmanager.resource_registry
    sources = {source.source_key: source for source in registry.source_snapshot()}
    result: dict[str, int] = {}
    for key in order:
        source = sources.get(key)
        if source is None:
            continue
        scope = group if group and group.source_key == key else None
        minutes = subscription_refresh_minutes(registry, source, item.type, scope)
        if minutes is not None:
            result[key] = minutes
    return result


def _same_group(left: SubscriptionGroup, right: SubscriptionGroup) -> bool:
    """
    名称变化不影响同一来源的稳定分组身份。
    """
    return left.model_dump(exclude={"title"}) == right.model_dump(exclude={"title"})


@dataclass(frozen=True, slots=True)
class _GroupChange:
    """
    由本人网页请求和宿主搜索状态共同确定的剧季操作。

    :param owner: 宿主订阅链
    :param user_id: 本人网页账号编号
    :param username: 订阅用户名
    :param identity: 不可变账号归属
    :param anchor: 本人选中的视频及操作
    :param group: 从视频恢复的分组
    :param request: 从检索状态恢复的媒体信息
    :param revision: 检索状态版本
    """

    owner: _SubscribeOwnerBase
    user_id: int
    username: str
    identity: str
    anchor: "ResourceGroupSubscription"
    group: SubscriptionGroup
    request: SearchRequest
    revision: str

    async def _recheck(self) -> None:
        """
        媒体识别、订阅查询期间可能发生用户切换搜索、插件重载或管理员权限变化。
        """
        current = await SearchChain().resource_subscription_anchor(
            self.user_id, self.anchor, bind=self.anchor.action == "bind",
        )
        if current != (self.group, self.request, self.revision):
            raise ValueError("检索状态已变化")
        if not await _group_work(partial(_admin, self.owner, self._target())):
            raise ValueError("订阅权限已变化")

    def _target(self) -> SubscriptionSnapshot:
        """
        新增前按普通剧季订阅核对媒体身份和账号。
        """
        return SubscriptionSnapshot(
            id=0, name=self.request.query, owner_identity=self.identity, username=self.username,
            media_source=MediaSource.TMDB, media_id=self.anchor.media_id, type=MediaType.TV.value,
            season=self.anchor.season, state="N",
        )

    def _owns(self, item: SubscriptionSnapshot) -> bool:
        """
        只允许对同一不可变账号、同一剧季的活动记录操作，管理员也不能跨账号复用。
        """
        return (
            item.owner_identity == self.identity and item.username == self.username
            and item.media_source == MediaSource.TMDB and item.media_id == self.anchor.media_id
            and item.type == MediaType.TV.value and item.season == self.anchor.season
        )

    async def _resolve(
        self, create: Callable[..., Awaitable[tuple[Optional[int], str]]],
    ) -> tuple[Optional[SubscriptionSnapshot], bool]:
        """
        返回本人剧季订阅及是否由本次操作新建。新建时先暂停，确保绑定失败或重启不会扩大来源。
        """
        repository = self.owner.subscription_repository
        items = await repository.async_list_by_media_identity(MediaSource.TMDB, self.anchor.media_id)
        matches = [row for row in items if self._owns(row)]
        if len(matches) > 1:
            raise ValueError("本剧季存在多条订阅")
        if matches:
            return matches[0], False
        if self.anchor.action != "bind":
            return None, False
        if not _supported(self._target()) or self.owner._SubscribeChain__get_default_subscribe_config(
            MediaType.TV, "best_version",
        ):
            raise ValueError("现有订阅规则不支持指定分组")
        self._selection(self._target())
        sid, message = await create(
            title=self.request.query, year=str(self.request.year or ""), mtype=MediaType.TV,
            season=self.anchor.season, media_source=MediaSource.TMDB, media_id=self.anchor.media_id,
            username=self.username, owner_identity=self.identity, exist_ok=True,
            owner_scope=True, state="S", resource_sources=[BUILTIN_BT_SOURCE_ID], _authorize=self._recheck,
        )
        item: Optional[SubscriptionSnapshot] = await repository.async_get(sid) if sid else None
        if not item or not self._owns(item):
            raise ValueError("未能确定本人剧季订阅")
        # 原生创建发生并发查重时返回既有编号；不得因此启用此前已暂停的订阅。
        return item, message == SUBSCRIPTION_CREATED and item.state == "S"

    def _selection(self, item: SubscriptionSnapshot) -> list[str]:
        """
        用户确认的顺序只对本次范围生效。旧客户端解除时去掉绑定来源，不擅自加入新来源。
        """
        previous = _saved_group(item)
        order = source_order(item, previous)
        binding = self.anchor.action == "bind"
        if not binding and (not previous or not _same_group(self.group, previous)):
            raise ValueError("原订阅分组不匹配")
        requested = self.anchor.resource_sources
        if requested is None:
            requested = [BUILTIN_BT_SOURCE_ID, self.group.source_key] if binding else [
                key for key in order if key != self.group.source_key
            ]
        selected = validate_source_keys(requested)
        if BUILTIN_BT_SOURCE_ID not in selected and not supports_online_target(item):
            raise ValueError("当前目标无法使用在线来源，请选择 PT 站点或调整订阅规则")
        if binding and self.group.source_key not in selected:
            raise ValueError("必须选择当前指定的来源")
        # 只有已通过本次快照核验的来源才能使用限定分组能力。解绑后要重新核验普通搜索能力。
        validate_subscription_sources(
            SearchChain().pluginmanager.resource_registry, MediaType.TV.value, selected,
            bound_key=self.group.source_key if binding else None,
            existing=[key for key in order if not previous or key != previous.source_key],
        )
        return selected

    def _save(self, item: SubscriptionSnapshot, staged: bool) -> SubscriptionSnapshot:
        """
        在同一订阅行事务内同时提交顺序、范围和新建状态。并发改源或改季时拒绝覆盖。
        """
        if not item.activity_key or not self._owns(item):
            raise ValueError("活动订阅身份不完整")
        bind = self.anchor.action == "bind"
        if bind and not _supported(replace(item, state="N") if staged else item):
            raise ValueError("现有订阅规则不支持指定分组")
        sources = self._selection(item)
        record: dict[str, JsonData] = {
            "activity_key": item.activity_key, "target": _group_stamp(item), "group": self.group.model_dump(mode="json"),
        } if bind else {}
        fields: dict[str, JsonData] = {
            "resource_sources": list[JsonData](sources), "resource_binding": record,
        }
        if staged:
            fields["state"] = "N"

        def checked(current: SubscriptionSnapshot) -> dict[str, JsonData]:
            """
            锁内核对变更前的授权与状态，避免恢复已暂停的订阅或覆盖其他管理员的新选择。
            """
            if (
                current.activity_key != item.activity_key or not self._owns(current)
                or current.state != item.state or supports_online_target(current) != supports_online_target(item)
                or self.owner._SubscribeChain__candidate_contract_changed(item, current)
            ):
                raise ValueError("活动订阅已变化，请刷新后重试")
            return fields

        updated: SubscriptionSnapshot = self.owner._SubscribeChain__apply_subscribe_update(
            item, fields, scene="resource", rebase=checked,
        )
        if updated.resource_sources != sources or updated.resource_binding != record or (staged and updated.state != "N"):
            raise ValueError("未能保存剧季订阅来源")
        return updated

    async def apply(
        self, create: Callable[..., Awaitable[tuple[Optional[int], str]]],
    ) -> "ResourceSubscriptionStatus":
        """
        新建与绑定期间禁止同账号剧季并发切换，以及尚未应用绑定时的自动来源扫描。
        """
        from app.schemas.search import ResourceSubscriptionStatus

        key = (self.identity, self.anchor.media_id, self.anchor.season)
        writing = self.anchor.action != "inspect"
        with _group_guard:
            if key in _changing:
                raise ValueError("请等待本次操作完成")
            if writing:
                _changing.add(key)
        try:
            item, staged = await self._resolve(create)
            if not item:
                if writing:
                    raise ValueError("订阅不存在")
                defaults = self.owner._SubscribeChain__get_default_subscribe_config(MediaType.TV, "resource_sources")
                return ResourceSubscriptionStatus(
                    target_source_key=self.group.source_key,
                    resource_sources=validate_source_keys(defaults) if defaults is not None else [BUILTIN_BT_SOURCE_ID],
                )
            if writing:
                await self._recheck()
                item = await _group_work(partial(self._save, item, staged))
            group = _saved_group(item)
            status = ResourceSubscriptionStatus(
                subscription_id=item.id, target_source_key=self.group.source_key, resource_sources=source_order(item, group),
            )
            if not group:
                return status
            # 不同来源可独立使用相同的范围编号。跨来源切换只返回当前绑定标题用于确认。
            same_source = (group.plugin_id, group.source_id, group.type_id) == (
                self.group.plugin_id, self.group.source_id, self.group.type_id,
            )
            return status.model_copy(update={
                "scope_id": group.scope_id if same_source else None, "title": group.title, "source_key": group.source_key,
            })
        finally:
            if writing:
                with _group_guard:
                    _changing.discard(key)


async def manage_resource_group(
    owner: _SubscribeOwnerBase, create: Callable[..., Awaitable[tuple[Optional[int], str]]],
    anchor: "ResourceGroupSubscription", *,
    user_id: int, username: str, identity: str,
) -> "ResourceSubscriptionStatus":
    """
    核对来源后检查、绑定或解除本人的剧季订阅分组。解除后按用户确认的来源顺序继续普通订阅。

    :param owner: 当前宿主的订阅链
    :param create: 同一订阅链的原生创建命令
    :param anchor: 最近整季搜索中的视频身份、目标分组及操作
    :param user_id: 登录用户主键
    :param username: 当前本地管理员账号名
    :param identity: 当前账号不可变归属
    :return: 本人活动订阅的分组信息
    """
    group, request, revision = await SearchChain().resource_subscription_anchor(
        user_id, anchor, bind=anchor.action == "bind",
    )
    return await _GroupChange(owner, user_id, username, identity, anchor, group, request, revision).apply(create)


def _dispatch[T](operation: Callable[[], Coroutine[Any, Any, T]]) -> T:
    """
    同步订阅线程把检索或交付交给宿主登记的主循环，等待任务真实结束才释放订阅租约。
    """
    loop = main_loop_registry.require()
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        raise RuntimeError("订阅搜索必须在同步工作线程执行")
    future = get_task_registry().submit_threadsafe(
        operation(), loop=loop, owner="subscribe.resources", cancel_on_shutdown=False,
    )
    return cast(T, future.result())


def _unique(items: list[Resource], subscribe: SubscriptionSnapshot, missing: set[int]) -> list[Resource]:
    """
    各目标最多自动采用一个已校验的版本。多个来源或版本均匹配时留待手动选择。
    """
    choices: dict[int, list[Resource]] = {}
    for item in items:
        if (
            not item.can_download or item.media_source != subscribe.media_source
            or item.media_id != subscribe.media_id or item.media_type != subscribe.type
            or item.season != subscribe.season
        ):
            continue
        if item.season is None and not item.episodes:
            index = 1
        elif item.season is not None and len(item.episodes) == 1:
            index = item.episodes[0]
        else:
            continue
        if index in missing:
            choices.setdefault(index, []).append(item)
    return [versions[0] for _, versions in sorted(choices.items()) if len(versions) == 1]


def _same_authorization(
    owner: _SubscribeOwnerBase, initial: SubscriptionSnapshot, current: SubscriptionSnapshot,
    group: Optional[SubscriptionGroup],
) -> bool:
    """
    前序来源执行期间若有换人、改范围、改站点或暂停，后续来源不得按旧选择检索或提交。
    """
    try:
        if group != bound_group(current):
            return False
    except ValueError:
        return False
    return (
        current.state == initial.state and initial.owner_identity == current.owner_identity
        and initial.activity_key == current.activity_key
        and initial.start_episode == current.start_episode and initial.total_episode == current.total_episode
        and not owner._SubscribeChain__candidate_contract_changed(initial, current)
    )


@dataclass(frozen=True, slots=True)
class _ResourceSearch:
    """
    只查询本轮指定的一个来源，和其他来源共享尚可尝试的目标。

    :param owner: 当前订阅链与持久化端口
    :param target: 本轮识别时的订阅身份和原始缺集
    :param execution: 当前执行的取消和进度上下文
    :param source_key: 当前获准检索的唯一来源键
    :param remaining: 本轮尚可尝试的目标，交付后及时移除
    :param download: 读取下载器待确认记录的下载链
    :param registry: 本轮宿主插件能力表
    :param group: 本轮开始时已核验的来源限定，未指定时延续来源原规则
    """

    owner: _SubscribeOwnerBase
    target: SubscriptionSearchTarget
    execution: Optional[SubscriptionExecutionContext]
    source_key: str
    remaining: set[str]
    download: DownloadChain
    registry: ResourceRegistry
    group: Optional[SubscriptionGroup]

    @property
    def scope(self) -> Optional[SubscriptionGroup]:
        """
        已确认的范围只约束它所属的来源，不向其他来源泄露分组身份。
        """
        return self.group if self.group and self.group.source_key == self.source_key else None

    def _current(self) -> Optional[SubscriptionSnapshot]:
        """
        每次产生副作用前都读取最新账号权限、订阅配置与取消状态。
        """
        if runtime_stop_state.is_system_stopped or (self.execution and self.execution.should_stop()):
            return None
        current: Optional[SubscriptionSnapshot] = self.owner.subscription_repository.get(self.target.subscribe.id)
        if (
            current and _supported(current) and _admin(self.owner, current)
            and _same_authorization(self.owner, self.target.subscribe, current, self.group)
        ):
            return current
        return None

    def _missing(self, *, refresh: bool = False) -> set[int]:
        """
        将扫描未提交的目标与缺集取交集。整季只展开为明确的集号，电影用订阅既有的 1 表示。
        """
        current = self._current()
        if not current:
            return set()
        media = self.target.media
        if not isinstance(media, MediaInfo):
            return set()
        key = self.download._build_pending_target_key(media)
        if not key:
            return set()
        pending = pending_targets_for_scan(
            self.download.list_pending_downloads(target_keys=[key]), key, media.type,
            self.target.missing.get(str(self.target.media_key)),
        )
        targets = self.remaining - pending
        if refresh:
            exists, missing = self.owner.resolve_subscribe_missing(
                subscribe=current, meta=self.target.meta, mediainfo=media, mediakey=self.target.media_key,
            )
            if exists:
                return set()
            targets &= search_targets(MediaSearchPlan(mediainfo=media, no_exists=missing))
        if media.type == MediaType.MOVIE:
            return {1} if "movie" in targets and not current.note else set()
        season = current.season
        if season is None or season < 0 or not current.total_episode:
            return set()
        return {
            episode for episode in (media.seasons or {}).get(season, [])
            if (current.start_episode or 1) <= episode <= current.total_episode
            and f"{season}:{episode}" in targets and episode not in (current.note or [])
        }

    def _record(self, episode: int) -> None:
        """
        只合并已通过文件、播放凭据和历史核验的集号，最终缺集与完成状态仍由原订阅流程对账。
        """
        current = self._current()
        if not current:
            return
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        def facts(item: SubscriptionSnapshot) -> dict[str, JsonData]:
            """
            在原有事务内合并最新进度，避免重试或并发的入库事件覆盖已交付集号。
            """
            if episode in (item.note or []) or not _same_authorization(self.owner, self.target.subscribe, item, self.group):
                return {}
            return {"note": list[JsonData](sorted(set(item.note or []) | {episode})), "last_update": stamp}

        self.owner._SubscribeChain__apply_subscribe_update(current, facts(current), scene="download", rebase=facts)

    def _acquire(self, candidate: Resource) -> None:
        """
        逐项提交，在暂存及确认期间复核授权、缺集和待确认范围。单项失败不影响下一集。
        """
        episode = candidate.episodes[0] if candidate.episodes else 1
        if episode not in self._missing():
            return
        if self.execution:
            self.execution.report_phase("preparing")
            self.execution.mark_download_started()
        activity = current_activity_run()
        if activity:
            activity.resource(candidate, "qualified")
        receipt = None
        try:
            with scoped_download_owner(self.target.subscribe.owner_identity):
                receipt = _dispatch(partial(
                    acquire_subscription_resource, candidate, registry=self.registry, group=self.scope,
                    is_current=lambda: episode in self._missing(),
                ))
        finally:
            # 交付可能已经暂存文件。即使没有收到终态回执也不能在同一轮用另一来源重复覆盖。
            self.remaining.discard("movie" if candidate.season is None else f"{candidate.season}:{episode}")
            if activity:
                activity.resource(candidate, "submitted" if receipt else "failed", None if receipt else "未确认交付")
        if receipt:
            self._record(episode)
            logger.scoped_info(f"订阅 {self.target.subscribe.id} 的在线资源已交付")
        else:
            logger.scoped_info(f"订阅 {self.target.subscribe.id} 的在线资源尚未交付，保留缺失目标")

    def run(self) -> None:
        """
        只对原生搜索未满足的目标检索一次。候选返回后重查媒体库，消除检索期间已入库的目标。
        """
        subscribe = self.target.subscribe
        media = self.target.media
        if (
            not isinstance(media, MediaInfo) or media.type not in (MediaType.TV, MediaType.MOVIE)
            or media.type.value != subscribe.type
            or resolve_media_identity(media=media) != resolve_media_identity(media=subscribe)
            or (media.type == MediaType.MOVIE) != (subscribe.season is None)
        ):
            return
        missing = self._missing()
        if not missing:
            return
        outcomes: set[str] = set()
        candidates = _dispatch(partial(
            search_subscription_resources, media, season=subscribe.season, group=self.scope, source_key=self.source_key,
            episodes=tuple(sorted(missing)) if subscribe.season is not None else (), registry=self.registry,
            outcomes=outcomes, refresh=getattr(self.execution, "refresh_sources", None) is not None,
        ))
        attempts = getattr(self.execution, "refresh_attempts", None)
        if attempts is not None and outcomes:
            attempts[self.source_key] = "success" in outcomes
        if not candidates:
            return
        activity = current_activity_run()
        if activity:
            activity.discover(len(candidates))
        for candidate in _unique(candidates, subscribe, missing & self._missing(refresh=True)):
            self._acquire(candidate)


def run_subscription_sources(
    owner: _SubscribeOwnerBase, target: SubscriptionSearchTarget, search: SearchChain, download: DownloadChain,
    execution: Optional[SubscriptionExecutionContext], run_sites: Callable[[set[str], bool], SearchScan],
) -> Optional[SearchScan]:
    """
    按当前订阅的来源顺序搜索。站点分页未结束时保留原检查点，低优先级来源不能提前交付。

    :param owner: 当前订阅链
    :param target: 本轮识别后的影视目标
    :param search: 搜索链，提供同一宿主的来源注册表
    :param download: 下载链，复核跨来源的待确认目标
    :param execution: 当前任务的取消和进度上下文
    :param run_sites: 原生站点分页，接收本轮不应重复尝试的目标及是否还有后续来源
    :return: 本轮实际运行的站点扫描，纯扩展来源不创建站点扫描
    """
    item = target.subscribe
    if not isinstance(target.media, MediaInfo):
        raise ValueError("订阅来源仅适用于影视订阅")
    try:
        group = bound_group(item)
        order = source_order(item, group)
    except ValueError:
        logger.warning(f"订阅 {item.id} 的来源配置已变化，本轮不再提交")
        return None
    # 独立周期只允许已到期的在线来源。即使任务上下文丢失范围，也不能扩大为所有来源或触发站点搜索。
    due = getattr(execution, "refresh_sources", None)
    if due is not None or getattr(execution, "source", None) == "online":
        order = [key for key in order if key != BUILTIN_BT_SOURCE_ID and due and key in due]
    initial = search_targets(MediaSearchPlan(mediainfo=target.media, no_exists=target.missing))
    remaining = initial.copy()
    scan = None
    for index, key in enumerate(order):
        if not remaining or runtime_stop_state.is_system_stopped or (execution and execution.should_stop()):
            break
        if key == BUILTIN_BT_SOURCE_ID:
            if index:
                current = owner.subscription_repository.get(item.id)
                if not current or not _same_authorization(owner, item, current, group):
                    break
            last = index == len(order) - 1
            scan = run_sites(initial - remaining, not last)
            if last or not scan.ended:
                break
            remaining.intersection_update(scan.collection.remaining - scan.collection.deferred)
            continue
        if not item.owner_identity or not _supported(item):
            continue
        try:
            registry = search.pluginmanager.resource_registry
            if registry.has_sources():
                _ResourceSearch(owner, target, execution, key, remaining, download, registry, group).run()
        except Exception as error:  # noqa: BLE001
            logger.warning(f"订阅 {item.id} 在线资源补缺未完成（{type(error).__name__}）")
    return scan
