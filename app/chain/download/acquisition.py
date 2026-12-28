"""
从账号最近一次搜索快照恢复单部电影版本，调度同一注册批次的同步交付。
"""

import asyncio
import hashlib
import os
import shutil
import tempfile
import threading
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Optional

import anyio

from app.application.history import get_download_owner
from app.chain.download.delivery import deliver_resource
from app.chain.search import SearchChain
from app.domain.resources import (
    AcquisitionRequest,
    AcquisitionResult,
    AcquisitionStatus,
    Resource,
    StagedAcquisitionProvider,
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
# 同一部电影的多个版本可能解析到同一目标，不能并行整理。持久幂等由交付历史核验。
_inflight: set[str] = set()
_guard = threading.Lock()


def _candidate(selection: ResourceDownloadRequest, snapshot: SearchLastContextData) -> Optional[Resource]:
    """
    要求请求参数、宿主目标资料与唯一候选三者一致。拒绝标题搜索、种子和带季集的资源。
    """
    params = snapshot.params
    if (
        params.get("result_type") != "torrent" or params.get("media_source") != selection.media_source
        or params.get("media_id") != selection.media_id or params.get("type") not in ("", selection.media_type)
        or params.get("season") or params.get("episode")
    ):
        return None
    identity = selection.model_dump()
    matches = [
        row for row in snapshot.results
        if isinstance(row, Context) and row.resource is not None
        and all(getattr(row.resource, key) == value for key, value in identity.items())
    ]
    if len(matches) != 1:
        return None
    row = matches[0]
    media, resource = row.media_info, row.resource
    if (
        not resource or resource.season is not None or resource.episodes or row.torrent_info
        or row.resource_source != "search" or not row.media_info_is_target or not isinstance(media, MediaInfo)
        or media.media_source != selection.media_source or media.media_id != selection.media_id
        or media.type != selection.media_type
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

    def __init__(self) -> None:
        """
        目录在线程中创建；即使创建期间取消，调用方也能在收尾时取得原目录。
        """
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
        or Path(result.files[0]).suffix.lower() != ".strm"
    ):
        raise ValueError("未完成单个 STRM 的交付")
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

    async def finalize(success: bool) -> None:
        """
        只通知一次终态。确认出错时禁止发布下载成功，允许重试相同的请求编号。
        """
        nonlocal finished, committed
        if finished or (success and not current()):
            raise ValueError("资源确认已失效")
        finished = True
        with bind_plugin_instance(source.plugin_id):
            async with asyncio.timeout(_FINALIZE_TIMEOUT_SECONDS) as deadline:
                await provider.finalize(request.model_copy(deep=True), committed=success)
        if deadline.expired():
            raise TimeoutError
        committed = success

    def commit() -> None:
        """
        整理线程通过 AnyIO 回到原事件循环确认，等待确认完成后才能写入下载历史。
        """
        anyio.from_thread.run(finalize, True)
        if not current():
            raise ValueError("确认期间资源已失效")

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
            deliver_resource, request, result, library_root=library_root, is_current=current, commit=commit,
        ))
        return delivered is True and committed and current()
    finally:
        if not finished:
            await finalize(False)


async def _acquire(
    registry: ResourceRegistry, selection: ResourceDownloadRequest, candidate: Resource, stage: _Stage,
) -> Optional[str]:
    """
    仅使用搜索时注册的来源和类型。请求编号只取六项稳定身份，重载后重新搜索仍可复用历史。
    """
    source = next((
        item for item in registry.source_snapshot()
        if item.source_id == candidate.source_id and item.registration_id == candidate.registration_id
    ), None)
    if not source:
        return None
    provider = registry.staged_provider(source, candidate.type_id)
    if provider is None:
        return None
    resource = source.types[candidate.type_id].validate_resource(candidate)
    request_id = hashlib.sha256(selection.model_dump_json().encode()).hexdigest()
    try:
        await _worker(stage.create)
        request = AcquisitionRequest(request_id=request_id, resource=resource, staging_dir=str(stage.path))
        if await _dispatch(registry, source, provider, request, stage):
            return f"resource:{request_id}"
    finally:
        await _worker(stage.close)
    return None


async def acquire_resource(selection: ResourceDownloadRequest, *, user_id: int) -> Optional[str]:
    """
    获取当前管理员本人搜索过的电影资源。同一电影并发请求直接拒绝，失败后可重新提交。

    :param selection: API 严格校验的资源和电影身份
    :param user_id: 宿主认证的真实账号主键，不接受客户端指定
    :return: 已落盘且核实历史的下载编号，失败或快照失效时返回空
    """
    if not get_download_owner() or user_id <= 0:
        return None
    with _guard:
        if selection.media_id in _inflight:
            return None
        _inflight.add(selection.media_id)
    stage = _Stage()

    async def execute() -> Optional[str]:
        """
        整个暂存生命周期由一个宿主任务持有，避免关机时拒收清理任务或报告携带敏感信息的异常。
        """
        try:
            search = SearchChain()
            candidate = _candidate(selection, await search.async_last_search_context(user_id))
            if candidate is None or stage.cancelled.is_set():
                return None
            return await _acquire(search.pluginmanager.resource_registry, selection, candidate, stage)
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
            _inflight.discard(selection.media_id)
