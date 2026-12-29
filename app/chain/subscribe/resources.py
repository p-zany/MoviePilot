"""
在订阅原生分页搜索后，从允许自动交付的扩展来源补齐缺失目标。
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
from app.application.subscription.contract import SUBSCRIPTION_CREATED, SubscriptionSnapshot
from app.chain.download import DownloadChain
from app.chain.download.acquisition import acquire_subscription_resource
from app.chain.search.execution import MediaSearchPlan
from app.chain.search.facade import SearchChain
from app.chain.search.resources import search_subscription_resources
from app.chain.search.scan import SearchScan, search_targets
from app.chain.subscribe.contract import _SubscribeOwnerBase
from app.chain.subscribe.metadata import SubscriptionSearchTarget
from app.domain.resources import Resource, SearchRequest, SubscriptionGroup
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


def _supported(owner: _SubscribeOwnerBase, item: SubscriptionSnapshot) -> bool:
    """
    当前扩展契约只表达来源、媒体身份和集号。有无法传递的筛选或指定目标时保留原站点策略。
    """
    if item.state not in {"N", "R"} or item.media_source != MediaSource.TMDB or not media_enabled(item.type):
        return False
    if any((
        item.best_version, item.filter, item.filter_groups, item.sites, item.custom_words,
        item.episode_group, item.keyword, item.search_imdbid, item.downloader, item.save_path,
        item.media_category_id, item.media_category,
    )):
        return False
    return not (
        owner.get_sub_sites(item) or any(owner.get_params(item).values())
        or get_configured_system_config().get(SystemConfigKey.SubscribeFilterRuleGroups)
    )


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


def _bindings(raw: object) -> dict[str, Any]:
    """
    未配置时使用普通订阅。无法识别的已有状态不能按未配置处理。
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("分组状态不可用")
    return dict(raw)


def _group_stamp(item: SubscriptionSnapshot) -> dict[str, Any]:
    """
    除活动编号外，核对账号及剧季，避免主键重用、转移或改季继承授权。
    """
    return {
        "subscription_id": item.id, "owner_identity": item.owner_identity, "media_source": item.media_source,
        "media_id": item.media_id, "media_type": item.type, "season": item.season,
    }


def _bound_group(item: SubscriptionSnapshot) -> Optional[SubscriptionGroup]:
    """
    未指定分组时保留来源自己的自动规则。变更期间暂停补缺，失效绑定禁止回退。
    """
    if item.owner_identity and item.media_id and item.season is not None:
        with _group_guard:
            if (item.owner_identity, item.media_id, item.season) in _changing:
                raise ValueError("正在调整订阅分组")
    if not item.activity_key:
        return None
    entries = _bindings(get_configured_system_config().get(_GROUP_KEY))
    if item.activity_key not in entries:
        return None
    record = entries[item.activity_key]
    if not isinstance(record, dict) or record.get("target") != _group_stamp(item):
        raise ValueError("原分组和当前订阅不一致")
    return SubscriptionGroup.model_validate(record.get("group"))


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
        新增前按普通剧季订阅核对系统级站点、筛选规则和账号。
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
        if not _supported(self.owner, self._target()):
            raise ValueError("现有订阅规则不支持指定分组")
        sid, message = await create(
            title=self.request.query, year=str(self.request.year or ""), mtype=MediaType.TV,
            season=self.anchor.season, media_source=MediaSource.TMDB, media_id=self.anchor.media_id,
            username=self.username, owner_identity=self.identity, exist_ok=True,
            owner_scope=True, state="S", _authorize=self._recheck,
        )
        item: Optional[SubscriptionSnapshot] = await repository.async_get(sid) if sid else None
        if not item or not self._owns(item):
            raise ValueError("未能确定本人剧季订阅")
        # 原生创建发生并发查重时返回既有编号；不得因此启用此前已暂停的订阅。
        return item, message == SUBSCRIPTION_CREATED and item.state == "S"

    def _activate(self, item: SubscriptionSnapshot) -> None:
        """
        仅启用本次刚创建且成功绑定的记录。事务锁下复核活动身份，不能误启用已替换的订阅。
        """
        def activate(current: SubscriptionSnapshot) -> dict[str, JsonData]:
            """
            暂停到新增的状态转换只适用于原活动的同一账号和剧季。
            """
            if current.activity_key != item.activity_key or current.state != "S" or not self._owns(current):
                return {}
            return {"state": "N"}

        updated = self.owner._SubscribeChain__apply_subscribe_update(
            item, {"state": "N"}, scene="status", rebase=activate,
        )
        if updated.state != "N":
            raise ValueError("未能启用已绑定的剧季订阅")

    async def _save(self, item: SubscriptionSnapshot, staged: bool) -> Optional[SubscriptionGroup]:
        """
        事务内只改本活动的绑定，清除已离开活动表且未被并发更新的旧记录。
        """
        key = item.activity_key
        if not key:
            raise ValueError("活动订阅身份不完整")
        config = get_configured_system_config()
        before = _bindings(config.get(_GROUP_KEY))
        repository = self.owner.subscription_repository
        active = {row.activity_key for row in await repository.async_list()} if before else set()
        await self._recheck()
        current = await repository.async_get(item.id)
        if not current or current.activity_key != key or not self._owns(current):
            raise ValueError("活动订阅已变化")
        bind = self.anchor.action == "bind"
        if staged and current.state != "S":
            raise ValueError("本次新增的订阅状态已变化")
        if bind and not _supported(self.owner, replace(current, state="N") if staged else current):
            raise ValueError("现有订阅规则不支持指定分组")
        stamp = _group_stamp(current)

        def commit(raw: Any) -> tuple[None, dict[str, Any]]:
            """
            只接受相同版本。解除时还须与本次确认的分组完全对应。
            """
            entries = _bindings(raw)
            if entries.get(key) != before.get(key):
                raise ValueError("订阅分组已变化")
            if bind:
                entries[key] = {"target": stamp, "group": self.group.model_dump(mode="json")}
            else:
                old = entries.get(key)
                if not isinstance(old, dict) or old.get("target") != stamp or not _same_group(
                    self.group, SubscriptionGroup.model_validate(old.get("group")),
                ):
                    raise ValueError("原订阅分组不匹配")
                del entries[key]
            for stale in before.keys() - active - {key}:
                if entries.get(stale) == before[stale]:
                    entries.pop(stale, None)
            return None, entries

        await config.async_update_atomically(_GROUP_KEY, commit)
        if staged:
            await _group_work(partial(self._activate, current))
        return self.group if bind else None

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
                return ResourceSubscriptionStatus()
            group = await self._save(item, staged) if writing else _bound_group(item)
            if not group:
                return ResourceSubscriptionStatus(subscription_id=item.id)
            # 不同来源可独立使用相同的范围编号。跨来源切换只返回当前绑定标题用于确认。
            same_source = (group.plugin_id, group.source_id, group.type_id) == (
                self.group.plugin_id, self.group.source_id, self.group.type_id,
            )
            return ResourceSubscriptionStatus(
                subscription_id=item.id, scope_id=group.scope_id if same_source else None, title=group.title,
            )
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
    核对来源后检查、绑定或解除本人的剧季订阅分组。解除保留普通订阅和既有来源规则。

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


@dataclass(frozen=True, slots=True)
class _ResourceSearch:
    """
    一轮站点搜索结束后的剩余目标，只保存本轮快照，不跨调度缓存。

    :param owner: 当前订阅链与持久化端口
    :param target: 本轮识别时的订阅身份和原始缺集
    :param scan: 已完成的站点扫描，含已提交、暂缓和取消状态
    :param download: 读取下载器待确认记录的下载链
    :param registry: 本轮宿主插件能力表
    :param group: 本轮开始时已核验的来源限定，未指定时延续来源原规则
    """

    owner: _SubscribeOwnerBase
    target: SubscriptionSearchTarget
    scan: SearchScan
    download: DownloadChain
    registry: ResourceRegistry
    group: Optional[SubscriptionGroup]

    def _same(self, current: SubscriptionSnapshot) -> bool:
        """
        搜索期间订阅换人、改范围、改站点或暂停时，即使保留原主键也不沿用旧结果。
        """
        initial = self.target.subscribe
        return (
            current.state in {"N", "R"} and initial.owner_identity == current.owner_identity
            and initial.activity_key == current.activity_key and self.group == _bound_group(current)
            and initial.start_episode == current.start_episode and initial.total_episode == current.total_episode
            and not self.owner._SubscribeChain__candidate_contract_changed(initial, current)
        )

    def _current(self) -> Optional[SubscriptionSnapshot]:
        """
        每次产生副作用前都读取最新账号权限、订阅配置与取消状态。
        """
        if runtime_stop_state.is_system_stopped or (self.scan.execution and self.scan.execution.should_stop()):
            return None
        current: Optional[SubscriptionSnapshot] = self.owner.subscription_repository.get(self.target.subscribe.id)
        if current and self._same(current) and _supported(self.owner, current) and _admin(self.owner, current):
            return current
        return None

    def _missing(self, *, refresh: bool = False) -> set[int]:
        """
        将扫描未提交的目标与缺集取交集。整季只展开为明确的集号，电影用订阅既有的 1 表示。
        """
        current = self._current()
        if not current:
            return set()
        media = self.scan.media
        key = self.download._build_pending_target_key(media)
        if not key:
            return set()
        pending = pending_targets_for_scan(
            self.download.list_pending_downloads(target_keys=[key]), key, media.type,
            self.target.missing.get(str(self.target.media_key)),
        )
        targets = self.scan.collection.remaining - self.scan.collection.deferred - pending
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
            if not self._same(item) or episode in (item.note or []):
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
        if self.scan.execution:
            self.scan.execution.report_phase("preparing")
            self.scan.execution.mark_download_started()
        with scoped_download_owner(self.target.subscribe.owner_identity):
            receipt = _dispatch(partial(
                acquire_subscription_resource, candidate, registry=self.registry, group=self.group,
                is_current=lambda: episode in self._missing(),
            ))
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
        media = self.scan.media
        if (
            media.type not in (MediaType.TV, MediaType.MOVIE) or media.type.value != subscribe.type
            or resolve_media_identity(media=media) != resolve_media_identity(media=subscribe)
            or (media.type == MediaType.MOVIE) != (subscribe.season is None)
        ):
            return
        missing = self._missing()
        if not missing:
            return
        candidates = _dispatch(partial(
            search_subscription_resources, media, season=subscribe.season, group=self.group,
            episodes=tuple(sorted(missing)) if subscribe.season is not None else (), registry=self.registry,
        ))
        if not candidates:
            return
        for candidate in _unique(candidates, subscribe, missing & self._missing(refresh=True)):
            self._acquire(candidate)


def supplement_resources(
    owner: _SubscribeOwnerBase, target: SubscriptionSearchTarget, scan: SearchScan, download: DownloadChain,
) -> None:
    """
    主动搜索结束后用扩展来源补缺。未注册来源、分页待恢复及未绑定账号时不进入扩展流程。
    """
    if not getattr(target.subscribe, "owner_identity", None) or target.subscribe.state not in {"N", "R"}:
        return
    registry = getattr(getattr(scan.owner, "pluginmanager", None), "resource_registry", None)
    if not registry or not registry.has_sources() or not scan.ended:
        return
    try:
        _ResourceSearch(owner, target, scan, download, registry, _bound_group(target.subscribe)).run()
    except Exception as error:  # noqa: BLE001
        logger.warning(f"订阅 {target.subscribe.id} 在线资源补缺未完成（{type(error).__name__}）")
