"""
从用户详情搜索或已授权订阅中取得电影或单集版本，调度同一注册批次的同步交付。
"""

import asyncio
import hashlib
import inspect
import os
import shutil
import tempfile
import threading
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Optional

import anyio

import app.chain.download.strm as delivery_format
from app.application.history import get_download_owner
from app.chain.download.delivery import deliver_resource
from app.chain.search import SearchChain
from app.chain.search.resources import automatic_resource, in_subscription_scope, resource_selection, select_episode
from app.domain.resources import (
    AcquisitionRequest,
    AcquisitionResult,
    AcquisitionStatus,
    Resource,
    StagedAcquisitionProvider,
    SubscriptionGroup,
)
from app.runtime.execution import await_task_to_terminal
from app.runtime.extensions.plugin.resources import RegisteredSource, ResourceRegistry
from app.runtime.log import bind_plugin_instance, logger
from app.runtime.priority import background_thread_limiter, interactive_thread_limiter, is_interactive
from app.runtime.tasks import get_task_registry
from app.schemas.context import Context, MediaInfo
from app.schemas.download import ResourceDownloadRequest
from app.schemas.search import SearchLastContextData

_ACQUIRE_TIMEOUT_SECONDS = 30.0
_FINALIZE_TIMEOUT_SECONDS = 15.0
# 同一部作品的不同版本或单集可能写入相同文件或剧集资料，须串行整理。
_inflight: set[tuple[str, str]] = set()
_guard = threading.Lock()


def _candidate(selection: ResourceDownloadRequest, snapshot: SearchLastContextData) -> Optional[Resource]:
    """
    要求请求参数、宿主目标资料与唯一候选三者一致。拒绝标题搜索、种子和超出查询范围的季集。
    """
    params = snapshot.params
    if (
        params.get("result_type") != "torrent" or params.get("media_source") != selection.media_source
        or params.get("media_id") != selection.media_id or params.get("type") not in ("", selection.media_type)
        or (params.get("season") not in ("", None) and str(params["season"]) != str(selection.season))
        or (params.get("episode") not in ("", None) and tuple(map(str, selection.episodes)) != (str(params["episode"]),))
    ):
        return None
    # 先按身份核对唯一性，再绑定这次请求的确认状态，不能靠确认标记挑选重复候选。
    identity = selection.model_copy(update={"confirm_match": False})
    matches = [
        (row, target) for row in snapshot.results
        if isinstance(row, Context) and row.resource is not None
        and (target := select_episode(row.resource, selection.episodes)) is not None
        and resource_selection(target) == identity
    ]
    if len(matches) != 1:
        return None
    row, resource = matches[0]
    media = row.media_info
    if (
        row.torrent_info
        or bool(resource.match_warning) != selection.confirm_match
        or not resource.can_download
        or row.resource_source != "search" or not row.media_info_is_target or not isinstance(media, MediaInfo)
        or media.media_source != selection.media_source or media.media_id != selection.media_id
        or media.type != selection.media_type or media.episode_group
    ):
        return None
    return resource


async def _worker[T](operation: Callable[[], T]) -> T:
    """
    在已登记的交付任务内使用宿主线程配额。整理线程需由 AnyIO 托管才能回调原事件循环。
    """
    limiter = interactive_thread_limiter() if is_interactive() else background_thread_limiter()
    result: T = await anyio.to_thread.run_sync(operation, limiter=limiter)
    return result


class _Stage:
    """
    暂存期间持有原目录的文件描述符，防止目录被换掉后按原路径使用或删除其他文件。
    """

    def __init__(
        self, authorized: Optional[Callable[[], bool]], group: Optional[SubscriptionGroup] = None,
    ) -> None:
        """
        目录在线程中创建；即使创建期间取消，调用方也能在收尾时取得原目录。
        """
        self.authorized = authorized
        self.group = group
        self.acquiring = False
        self.cancelled = threading.Event()
        self.path: Optional[Path] = None
        self._fd: Optional[int] = None

    def create(self) -> None:
        """
        只给当前宿主账号读写权限，不使用插件传入的路径。
        """
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        self.path = Path(tempfile.mkdtemp(prefix="mp-resource-"))
        created = self.path.lstat()
        try:
            fd = os.open(self.path, flags)
            try:
                if not os.path.samestat(created, os.fstat(fd)):
                    raise OSError("暂存目录已被替换")
                self._fd = fd
            finally:
                if self._fd is None:
                    os.close(fd)
        except OSError:
            # 未取得原目录的有效句柄，最多移除原位置仍然为空的本次目录，不递归清理。
            if os.path.samestat(created, self.path.lstat()):
                self.path.rmdir()
            raise

    def intact(self) -> bool:
        """
        检查原目录仍然留在宿主分配的位置，且未被替换为链接。
        """
        return self.path is not None and self._fd is not None and os.path.samestat(
            os.fstat(self._fd), self.path.lstat(),
        )

    def close(self) -> None:
        """
        只清理本次暂存目录，目录被替换或移走时仍关闭原句柄。
        """
        if self._fd is not None:
            try:
                if self.path is not None and self.intact():
                    shutil.rmtree(self.path)
            finally:
                os.close(self._fd)


def _completed(result: AcquisitionResult) -> AcquisitionResult:
    """
    重新校验回执，不接收插件伪造的模型实例、异步受理或多文件结果。
    """
    if not isinstance(result, AcquisitionResult):
        raise ValueError("获取方没有提供回执")
    result = AcquisitionResult.model_validate(result)
    if (
        result.status is not AcquisitionStatus.COMPLETED or len(result.files) != 1
        or not delivery_format.accepts(Path(result.files[0]))
    ):
        raise ValueError("未完成单个文件的交付")
    return result


async def _dispatch(
    registry: ResourceRegistry, source: RegisteredSource, provider: StagedAcquisitionProvider,
    request: AcquisitionRequest, stage: _Stage,
) -> bool:
    """
    获取与确认在原事件循环执行，整理在线程中执行。取消时先等工作线程退出再释放目录。
    """
    library_root = provider.library_root
    finished = committed = False

    def current() -> bool:
        """
        在写文件、确认凭据及回写历史前检查取消、重载、配置变化和暂存目录替换。
        """
        return (
            not stage.cancelled.is_set() and registry.is_current(source)
            and provider.library_root == library_root and stage.intact()
        )

    def can_deliver() -> bool:
        """
        订阅有效性检查可能读取数据库，只在整理线程调用。
        """
        return (stage.authorized is None or stage.authorized()) and current()

    async def finalize(success: bool, target: Optional[Path] = None) -> None:
        """
        只通知一次终态。确认出错时禁止发布下载成功，允许重试相同的请求编号。
        """
        nonlocal finished, committed
        if finished or (success and not current()):
            raise ValueError("资源确认已失效")
        finished = True
        with bind_plugin_instance(source.plugin_id):
            async with asyncio.timeout(_FINALIZE_TIMEOUT_SECONDS) as deadline:
                if success and request.resource.episodes:
                    if target is None:
                        raise ValueError("剧集缺少已核实的目标")
                    await provider.finalize(request.model_copy(deep=True), committed=True, destination=str(target))
                else:
                    await provider.finalize(request.model_copy(deep=True), committed=success)
        if deadline.expired():
            raise TimeoutError
        committed = success

    def commit(target: Path) -> None:
        """
        整理线程通过 AnyIO 回到原事件循环确认，等待确认完成后才能写入下载历史。
        """
        if not can_deliver():
            raise ValueError("资源交付已失效")
        anyio.from_thread.run(finalize, True, target)
        if not can_deliver():
            raise ValueError("确认期间资源已失效")

    if stage.authorized is not None and not await _worker(stage.authorized):
        return False
    # 查询账号期间可能发生停用或重载，实际调用前再次核实同一批次。
    if not isinstance(library_root, str) or not Path(library_root).is_absolute() or not current():
        return False
    try:
        stage.acquiring = True
        try:
            with bind_plugin_instance(source.plugin_id):
                async with asyncio.timeout(_ACQUIRE_TIMEOUT_SECONDS) as deadline:
                    result = _completed(await provider.acquire(request.model_copy(deep=True)))
        finally:
            stage.acquiring = False
        if deadline.expired() or not current():
            return False
        delivered = await _worker(partial(
            deliver_resource, request, result, library_root=library_root, is_current=can_deliver, commit=commit,
        ))
        return delivered is True and committed and current()
    finally:
        if not finished:
            await finalize(False)


async def _acquire(
    registry: ResourceRegistry, selection: ResourceDownloadRequest, candidate: Resource, stage: _Stage,
) -> Optional[str]:
    """
    同一版本、媒体和季集共用稳定身份。电影仍按原六项计算，重载后重新搜索可复用历史。
    """
    source = next((
        item for item in registry.source_snapshot()
        if item.source_id == candidate.source_id and item.registration_id == candidate.registration_id
    ), None)
    if not source:
        return None
    if stage.authorized is not None:
        method = "search_group_subscription" if stage.group else "search_subscription"
        if not inspect.iscoroutinefunction(getattr(source.source, method, None)):
            return None
        if stage.group and (
            source.plugin_id != stage.group.plugin_id or not in_subscription_scope(candidate, stage.group)
        ):
            return None
    provider = registry.staged_provider(source, candidate.type_id)
    if provider is None:
        return None
    # 手动和订阅共用同一交付边界，来源展示信息不能作为获取参数。
    resource = source.types[candidate.type_id].validate_resource(candidate).model_copy(
        update={
            "source_name": None, "page_url": None, "thumbnail_url": None, "match_warning": None,
            "match_level": None, "byline": None, "byline_verified": False, "source_order": None, "groups": (),
            "season_episode_count": None, "season_episode_numbers": (), "library_episodes": (),
        },
    )
    request_id = hashlib.sha256(selection.model_dump_json().encode()).hexdigest()
    try:
        await _worker(stage.create)
        request = AcquisitionRequest(request_id=request_id, resource=resource, staging_dir=str(stage.path))
        if await _dispatch(registry, source, provider, request, stage):
            return f"resource:{request_id}"
    finally:
        await _worker(stage.close)
    return None


class ResourceSelectionExpired(ValueError):
    """
    已确认的候选或注册批次失效，批量队列应停止，不再提交后续选集。
    """


async def acquire_resource(
    selection: ResourceDownloadRequest, *, user_id: int, registration_id: Optional[str] = None,
) -> Optional[str]:
    """
    获取当前管理员本人搜索过的电影或单集。同一作品并发请求直接拒绝，失败后可重新提交。

    :param selection: API 严格校验的资源、媒体和季集身份
    :param user_id: 宿主认证的真实账号主键，不接受客户端指定
    :param registration_id: 批量提交时额外限定用户预览时的来源批次，不能用于替代快照
    :return: 已落盘且核实历史的下载编号，单项失败时返回空
    :raises ResourceSelectionExpired: 批量选集引用的候选或注册已失效
    """
    if not get_download_owner() or user_id <= 0:
        return None

    def valid() -> bool:
        """
        未开始解析时可能是同一媒体正在交付，仍属于单项失败。
        """
        return True

    async def resolve() -> tuple[ResourceRegistry, Optional[Resource]]:
        """
        仅从当前管理员的最近搜索快照恢复版本，不能由请求传入候选。
        """
        nonlocal valid
        search = SearchChain()
        registry = search.pluginmanager.resource_registry
        candidate = _candidate(selection, await search.async_last_search_context(user_id))
        if registration_id is not None:
            source = next((
                row for row in registry.source_snapshot()
                if row.source_id == selection.source_id and row.registration_id == registration_id
            ), None)

            def registered() -> bool:
                """
                交付过程中可能重载来源，失败后须按最初登记的对象再次核对。
                """
                return bool(
                    candidate and candidate.registration_id == registration_id and source
                    and registry.staged_provider(source, selection.type_id) is not None
                )

            valid = registered
            if not valid():
                return registry, None
        return registry, candidate

    result = await _run(selection, resolve)
    if not result and not valid():
        raise ResourceSelectionExpired
    return result


async def acquire_subscription_resource(
    candidate: Resource, *, registry: ResourceRegistry, is_current: Callable[[], bool],
    group: Optional[SubscriptionGroup] = None,
) -> Optional[str]:
    """
    提交本轮已匹配且经授权的订阅资源，复用手动交付的串行保护与历史。

    :param candidate: 订阅链从专用来源选出的唯一候选
    :param registry: 订阅检索所用的当前注册表
    :param is_current: 在线程中核实订阅状态、归属和权限是否仍有效
    :param group: 当前订阅的独立范围，要求同一组的成员证明和专用异步能力
    :return: 核实落盘和历史后的下载编号，拒绝、失败或失效时返回空
    """
    selection = resource_selection(candidate)
    if not selection or not automatic_resource(candidate) or not candidate.can_download or not get_download_owner():
        return None

    async def resolve() -> tuple[ResourceRegistry, Optional[Resource]]:
        """
        复用本轮订阅候选，不读取用户的手动搜索记录。
        """
        return registry, candidate

    return await _run(selection, resolve, is_current, group)


async def _run(
    selection: ResourceDownloadRequest,
    resolve: Callable[[], Awaitable[tuple[ResourceRegistry, Optional[Resource]]]],
    authorized: Optional[Callable[[], bool]] = None,
    group: Optional[SubscriptionGroup] = None,
) -> Optional[str]:
    """
    串行化同一作品的手动与订阅请求，并将暂存生命周期托管给宿主。
    """
    key = (selection.media_type, selection.media_id)
    with _guard:
        if key in _inflight:
            return None
        _inflight.add(key)
    stage = _Stage(authorized, group)

    async def execute() -> Optional[str]:
        """
        整个暂存生命周期由一个宿主任务持有，避免关机时拒收清理任务或报告携带敏感信息的异常。
        """
        try:
            registry, candidate = await resolve()
            if candidate is None or stage.cancelled.is_set():
                return None
            return await _acquire(registry, selection, candidate, stage)
        except Exception as error:  # noqa: BLE001
            logger.warning(f"资源获取未完成（{type(error).__name__}）")
            return None

    try:
        try:
            task = get_task_registry().create(execute(), owner="download.acquisition", cancel_on_shutdown=False)
        except RuntimeError:
            # 宿主已开始关机，不再接收新的交付。
            return None
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # 只中断异步获取，不提前释放工作线程和确认回调仍在使用的目录。
            stage.cancelled.set()
            if stage.acquiring:
                task.cancel()
            await await_task_to_terminal(task)
            raise
    finally:
        with _guard:
            _inflight.discard(key)
