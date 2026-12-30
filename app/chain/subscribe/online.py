"""
在宿主订阅搜索队列中安排在线来源刷新，和完整搜索共享执行权及取消边界。
"""

import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from time import time
from typing import Optional

from app.application.subscription.contract import SubscriptionSnapshot
from app.application.subscription.execution import SubscriptionExecutionContext, SubscriptionSearchRepository
from app.application.subscription.refresh import OnlineRefreshSchedule
from app.chain.subscribe.contract import _SubscribeOwnerBase
from app.runtime.log import logger

_SCHEDULE_CACHE = "__subscribe_online_refresh__"
_BATCH_LIMIT = 8


def _key(item: SubscriptionSnapshot) -> str:
    """
    目标、账号、来源顺序或分组范围变化时重新检查，缓存中不保存原始授权资料。
    """
    identity = (
        item.id, item.activity_key, item.owner_identity, item.media_source, item.media_id,
        item.type, item.season, item.resource_sources, item.resource_binding,
    )
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def _intervals(owner: _SubscribeOwnerBase, item: SubscriptionSnapshot) -> dict[str, int]:
    """
    只允许活动订阅自动检查。首次搜索由新建任务负责，异常来源不能阻塞其他订阅。
    """
    if item.state != "R":
        return {}
    # 已有搜索任务及订阅链启动不需要加载在线资源交付模块。
    from app.chain.subscribe.resources import subscription_refresh_intervals

    try:
        return subscription_refresh_intervals(owner, item)
    except Exception as err:
        logger.warning(f"订阅 {item.id} 的在线来源暂不可用（{type(err).__name__}）")
        return {}


def enqueue_online_refresh(owner: _SubscribeOwnerBase, queue: SubscriptionSearchRepository) -> None:
    """
    每次唤醒限量错峰入队；持久队列以订阅为单位和其他搜索入口合并。

    :param owner: 当前消费锁的持有者，提供订阅读取、来源能力及缓存
    :param queue: 同一宿主的持久搜索队列
    """
    now = int(time())
    schedule = OnlineRefreshSchedule(owner.load_cache(_SCHEDULE_CACHE))
    current = {
        _key(item): item for item in owner.subscription_repository.list("R")
        if item.state == "R" and item.owner_identity
    }
    stale = schedule.snapshot.keys() - current.keys()
    for key in stale:
        del schedule.snapshot[key]
    pending = {}
    for key, item in current.items():
        if schedule.queued(key, now) or not schedule.due(key, _intervals(owner, item), now):
            continue
        pending[item.id] = key
        if len(pending) == _BATCH_LIMIT:
            break
    if pending:
        start = datetime.now(timezone.utc)
        queue.enqueue(
            subscription_ids=tuple(pending), source="online", priority=5,
            available_at_by_subscription={
                sid: (start + timedelta(seconds=index * 5)).isoformat(timespec="seconds")
                for index, sid in enumerate(pending)
            },
        )
        for key in pending.values():
            schedule.mark_queued(key, now)
        logger.info(f"已安排 {len(pending)} 个订阅刷新在线来源")
    if pending or stale:
        owner.save_cache(schedule.snapshot, _SCHEDULE_CACHE)


def _record(owner: _SubscribeOwnerBase, item: SubscriptionSnapshot, execution: SubscriptionExecutionContext) -> None:
    """
    完整搜索和在线轮询共用真实检索进度。执行在请求前中断时短暂退避，避免每分钟重试。
    """
    if not execution.refresh_attempts and not execution.refresh_sources:
        return
    try:
        attempts = execution.refresh_attempts
        if execution.refresh_sources and not attempts:
            if execution.is_cancel_requested():
                # 停机重排应恢复未执行的请求，用户取消不记为来源故障。
                return
            attempts = dict.fromkeys(execution.refresh_sources, False)
        schedule = OnlineRefreshSchedule(owner.load_cache(_SCHEDULE_CACHE))
        schedule.record(_key(item), attempts, int(time()))
        owner.save_cache(schedule.snapshot, _SCHEDULE_CACHE)
    except Exception as err:
        logger.warning(f"在线来源排程缓存暂不可用（{type(err).__name__}）")


@contextmanager
def track_online_refresh(
    owner: _SubscribeOwnerBase, item: SubscriptionSnapshot, execution: Optional[SubscriptionExecutionContext],
) -> Iterator[bool]:
    """
    认领后按当前配置复核在线范围；普通入口仍搜索完整订阅。

    :param owner: 当前搜索消费者
    :param item: 已重新读取的订阅
    :param execution: 持有本次搜索租约的上下文
    :return: 是否仍有需要执行的搜索
    """
    if execution is None:
        yield True
        return
    if execution.source == "online":
        schedule = OnlineRefreshSchedule(owner.load_cache(_SCHEDULE_CACHE))
        execution.refresh_sources = schedule.due(_key(item), _intervals(owner, item), int(time()))
        if not execution.refresh_sources:
            yield False
            return
    try:
        yield True
    finally:
        _record(owner, item, execution)
