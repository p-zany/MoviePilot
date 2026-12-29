"""
在订阅原生分页搜索后，从允许自动交付的扩展来源补齐缺失目标。
"""

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any, Optional, cast

from app.application.configuration import get_configured_system_config
from app.application.download.pending import pending_targets_for_scan
from app.application.history import scoped_download_owner
from app.application.subscription.contract import SubscriptionSnapshot
from app.chain.download import DownloadChain
from app.chain.download.acquisition import acquire_subscription_resource
from app.chain.search.execution import MediaSearchPlan
from app.chain.search.resources import search_subscription_resources
from app.chain.search.scan import SearchScan, search_targets
from app.chain.subscribe.contract import _SubscribeOwnerBase
from app.chain.subscribe.metadata import SubscriptionSearchTarget
from app.domain.resources import Resource
from app.runtime.extensions.plugin.resources import ResourceRegistry
from app.runtime.features import media_enabled
from app.runtime.log import logger
from app.runtime.loop import main_loop_registry
from app.runtime.stop import runtime_stop_state
from app.runtime.tasks import get_task_registry
from app.schemas.common import JsonData
from app.schemas.media import resolve_media_identity
from app.schemas.types import MediaSource, MediaType, SystemConfigKey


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
    """

    owner: _SubscribeOwnerBase
    target: SubscriptionSearchTarget
    scan: SearchScan
    download: DownloadChain
    registry: ResourceRegistry

    def _same(self, current: SubscriptionSnapshot) -> bool:
        """
        搜索期间订阅换人、改范围、改站点或暂停时，即使保留原主键也不沿用旧结果。
        """
        initial = self.target.subscribe
        return (
            current.state in {"N", "R"} and initial.owner_identity == current.owner_identity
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
                acquire_subscription_resource, candidate, registry=self.registry,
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
            search_subscription_resources, media, season=subscribe.season,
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
        _ResourceSearch(owner, target, scan, download, registry).run()
    except Exception as error:  # noqa: BLE001
        logger.warning(f"订阅 {target.subscribe.id} 在线资源补缺未完成（{type(error).__name__}）")
