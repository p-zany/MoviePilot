"""
用受控的搜索快照和获取方检查电影交付调度。整理链的文件及历史写入另行验证。
"""

import asyncio
import re
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import app.chain.download.acquisition as acquisition
from app.application.history import get_download_owner, scoped_download_owner
from app.domain.resources import AcquisitionRequest, AcquisitionResult, Resource, ResourceCapabilities, ResourceType
from app.runtime.extensions.plugin.resources import ResourceRegistry
from app.runtime.tasks import TaskRegistry
from app.schemas.download import ResourceDownloadRequest
from app.schemas.search import SearchLastContextData

_SELECTION = ResourceDownloadRequest(
    media_id="123", media_type="电影", media_source="themoviedb",
    type_id="demo.video", source_id="demo", resource_id="version",
)
_COMPLETE = AcquisitionResult(status="completed", files=("movie.strm",))


@pytest.fixture
def movie(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """
    使用真实的注册表和 JSON 缓存往返，只有下载归属、用户搜索服务和整理端口由测试提供。
    """
    provider = SimpleNamespace(
        provider_id="demo.strm", type_ids=(_SELECTION.type_id,), library_root=str(tmp_path),
        acquire=AsyncMock(return_value=_COMPLETE), finalize=AsyncMock(return_value=None),
    )
    registry = ResourceRegistry()
    capabilities = ResourceCapabilities(
        types=(ResourceType(type_id=_SELECTION.type_id, name="示例"),), providers=(provider,),
        sources=(SimpleNamespace(source_id="demo", type_ids=provider.type_ids, search=AsyncMock()),),
    )
    registry.replace("Demo", capabilities)
    candidate = Resource(
        **_SELECTION.model_dump(), title="影片", registration_id=registry.source_snapshot()[0].registration_id,
    )
    snapshot = SearchLastContextData.model_validate({
        "params": {"media_source": "themoviedb", "media_id": "123", "type": "电影", "result_type": "torrent"},
        "results": [{
            "resource": candidate.model_dump(mode="json"), "resource_source": "search", "media_info_is_target": True,
            "media_info": {"type": "电影", "media_source": "themoviedb", "media_id": "123"},
        }],
    })
    load = AsyncMock(return_value=snapshot)
    search = SimpleNamespace(pluginmanager=SimpleNamespace(resource_registry=registry), async_last_search_context=load)
    monkeypatch.setattr(acquisition, "SearchChain", lambda: search)

    def deliver(request, result, *, library_root, is_current, commit):
        """
        只模拟落盘确认，回调须能通过工作线程返回原事件循环。
        """
        assert get_download_owner() == "owner"
        assert library_root == str(tmp_path) and is_current()
        assert Path(request.staging_dir).is_dir() and not Path(request.staging_dir).stat().st_mode & 0o077
        assert result == _COMPLETE and request.resource.title == "影片"
        commit()
        return True

    delivery = Mock(side_effect=deliver)
    monkeypatch.setattr(acquisition, "deliver_resource", delivery)
    with scoped_download_owner("owner"):
        yield SimpleNamespace(
            provider=provider, registry=registry, capabilities=capabilities, delivery=delivery,
            load=load, snapshot=snapshot, row=snapshot.results[0],
        )


async def _submit(selection: ResourceDownloadRequest = _SELECTION) -> str | None:
    """
    模拟 HTTP 依赖绑定的账号。
    """
    return await acquisition.acquire_resource(selection, user_id=7)


@pytest.mark.asyncio
async def test_only_live_snapshot_can_be_retried_with_same_history_key(movie) -> None:
    """
    重新注册同一实例也必须重新搜索，搜索后同一身份仍映射到持久历史编号。
    """
    first = await _submit()
    assert first and re.fullmatch("resource:[a-f0-9]{64}", first)
    movie.load.assert_awaited_once_with(7)
    request = movie.provider.acquire.await_args.args[0]
    movie.provider.finalize.assert_awaited_once_with(request, committed=True)
    assert first == f"resource:{request.request_id}" and not Path(request.staging_dir).exists()
    movie.registry.replace("Demo", movie.capabilities)
    assert await _submit() is None
    movie.provider.acquire.assert_awaited_once()
    batch = movie.registry.source_snapshot()[0].registration_id
    movie.row.resource = movie.row.resource.model_copy(update={"registration_id": batch})
    assert await _submit() == first
    retry = movie.provider.acquire.await_args.args[0]
    assert retry.staging_dir != request.staging_dir and not Path(retry.staging_dir).exists()


@pytest.mark.asyncio
async def test_reject_mismatched_media_owner_and_untrusted_candidate(movie) -> None:
    """
    严格比对用户、搜索目标、来源、类型和版本，不读取无归属请求的搜索记录。
    """
    with scoped_download_owner(None):
        assert await _submit() is None
    movie.load.assert_not_awaited()
    for key in ("type_id", "source_id", "resource_id", "media_id"):
        assert await _submit(_SELECTION.model_copy(update={key: "999"})) is None
    movie.snapshot.params["media_id"] = "456"
    assert await _submit() is None
    movie.snapshot.params["media_id"] = "123"
    movie.snapshot.results.append(movie.row)
    assert await _submit() is None
    movie.snapshot.results.pop()
    original = movie.row.resource
    for invalid in ({"attributes": {"unknown": "value"}}, {"season": 1}, {"registration_id": None}):
        movie.row.resource = original.model_copy(update=invalid)
        assert await _submit() is None
    movie.row.resource = original
    movie.row.media_info.media_id = "456"
    assert await _submit() is None
    movie.provider.acquire.assert_not_awaited()
    movie.delivery.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", [
    None, {"status": "completed", "files": ["movie.strm"]},
    AcquisitionResult(status="accepted", task_id="external"),
    AcquisitionResult(status="failed", error="敏感信息"),
    AcquisitionResult(status="completed", files=("a.strm", "b.strm")),
    AcquisitionResult(status="completed", files=("a.mkv",)),
    _COMPLETE.model_copy(update={"files": ("../a.strm",)}),
])
async def test_unconfirmed_receipts_release_provider_and_stage(movie, receipt) -> None:
    """
    空、伪造、失败、已受理和不符合单个 STRM 契约的回执均拒绝交付。
    """
    movie.provider.acquire.return_value = receipt
    assert await _submit() is None
    request = movie.provider.acquire.await_args.args[0]
    movie.provider.finalize.assert_awaited_once_with(request, committed=False)
    movie.delivery.assert_not_called()
    assert not Path(request.staging_dir).exists()


@pytest.mark.asyncio
async def test_dispatch_requires_commit_and_current_provider(movie, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    仅收到整理成功或确认回调报错都不能返回成功。日志不含提供方的原始异常。
    """
    warnings = Mock()
    monkeypatch.setattr(acquisition, "logger", SimpleNamespace(warning=warnings))
    movie.provider.finalize.side_effect = RuntimeError("private")
    assert await _submit() is None
    assert "private" not in str(warnings.call_args_list)
    assert movie.provider.finalize.await_count == 1 and movie.provider.finalize.await_args.kwargs["committed"]
    movie.provider.finalize.side_effect = None
    movie.delivery.side_effect = lambda *_args, **_kwargs: True
    assert await _submit() is None
    assert not movie.provider.finalize.await_args.kwargs["committed"]

    async def reload_plugin(_request):
        """
        旧获取方即使返回成功，其本次交付也不再有效。
        """
        movie.registry.replace("Demo", movie.capabilities)
        return _COMPLETE

    movie.provider.acquire.side_effect = reload_plugin
    movie.delivery.reset_mock()
    assert await _submit() is None
    movie.delivery.assert_not_called()
    assert not movie.provider.finalize.await_args.kwargs["committed"]


@pytest.mark.asyncio
async def test_timeout_cannot_be_suppressed_by_provider(movie, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    获取方吞掉取消并返回完成也不能绕过宿主等待期限。
    """
    async def slow(_request):
        """
        模拟被取消后错误返回成功的实现。
        """
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return _COMPLETE

    monkeypatch.setattr(acquisition, "_ACQUIRE_TIMEOUT_SECONDS", 0.01)
    movie.provider.acquire.side_effect = slow
    assert await _submit() is None
    movie.delivery.assert_not_called()
    assert not movie.provider.finalize.await_args.kwargs["committed"]


@pytest.mark.asyncio
async def test_concurrent_version_rejected_and_cancelled_request_releases_slot(movie) -> None:
    """
    取消后释放电影并发槽、通知未确认并清理暂存目录，允许再次提交。
    """
    entered = asyncio.Event()

    async def wait(_request):
        """
        等待调用方主动取消。
        """
        entered.set()
        await asyncio.Event().wait()

    movie.provider.acquire.side_effect = wait
    task = asyncio.create_task(_submit())
    await asyncio.wait_for(entered.wait(), timeout=5)
    assert await _submit(_SELECTION.model_copy(update={"resource_id": "other"})) is None
    movie.load.assert_awaited_once()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    request = movie.provider.acquire.await_args.args[0]
    movie.provider.finalize.assert_awaited_once_with(request, committed=False)
    assert not Path(request.staging_dir).exists()
    movie.provider.acquire.side_effect = None
    assert await _submit()


@pytest.mark.asyncio
async def test_replaced_staging_directory_is_never_used_or_deleted(movie, tmp_path, monkeypatch) -> None:
    """
    替换目录后不能把其他文件当成本次交付，清理阶段也不得删除替换目录。
    """
    folder = tmp_path / "stage"
    folder.mkdir(mode=0o700)
    monkeypatch.setattr(acquisition.tempfile, "mkdtemp", lambda **kwargs: str(folder))

    async def replace(request: AcquisitionRequest):
        """
        用同名真实目录替换宿主授权的空目录。
        """
        assert str(folder) == request.staging_dir
        folder.rmdir()
        folder.mkdir(mode=0o700)
        (folder / "keep").touch()
        return _COMPLETE

    movie.provider.acquire.side_effect = replace
    assert await _submit() is None
    movie.delivery.assert_not_called()
    assert (folder / "keep").exists()


@pytest.mark.asyncio
async def test_cancellation_waits_for_worker_before_releasing_stage(movie) -> None:
    """
    整理线程在取消时仍能安全收尾，随后才清理暂存目录并回收电影并发槽。
    """
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()

    def deliver(request, _result, *, is_current, **_kwargs):
        """
        暂停在整理线程中直到调用方已请求取消。
        """
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        assert Path(request.staging_dir).is_dir() and not is_current()
        return False

    movie.delivery.side_effect = deliver
    task = asyncio.create_task(_submit())
    await asyncio.wait_for(entered.wait(), timeout=5)
    request = movie.provider.acquire.await_args.args[0]
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done() and Path(request.staging_dir).is_dir()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    movie.provider.finalize.assert_awaited_once_with(request, committed=False)
    assert not Path(request.staging_dir).exists()


@pytest.mark.asyncio
async def test_closed_task_registry_refuses_new_work_and_releases_slot(movie, monkeypatch) -> None:
    """
    宿主关机拒收任务时不触发获取，也不占用下一次提交的电影并发槽。
    """
    registry = TaskRegistry()
    assert await registry.shutdown()
    with monkeypatch.context() as patch:
        patch.setattr(acquisition, "get_task_registry", lambda: registry)
        assert await _submit() is None
    movie.load.assert_not_awaited()
    assert await _submit()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["empty", "occupied", "replaced", "opened_replacement"])
async def test_failed_stage_open_only_removes_original_empty_directory(movie, tmp_path, monkeypatch, state) -> None:
    """
    打开失败只撤销本次空目录，保留新增文件或替换目录，随后可重新提交。
    """
    mkdtemp = acquisition.tempfile.mkdtemp
    open_directory = acquisition.os.open
    close = Mock(wraps=acquisition.os.close)

    def open_stage(path, flags):
        """
        模拟目录创建后句柄耗尽，或打开时原路径已经指向新目录。
        """
        if state == "occupied":
            (path / "keep").touch()
        elif state in ("replaced", "opened_replacement"):
            path.rename(tmp_path / "original")
            path.mkdir()
            if state == "opened_replacement":
                return open_directory(path, flags)
        raise OSError("无法打开目录")

    attempted = Mock(side_effect=open_stage)
    with monkeypatch.context() as patch:
        patch.setattr(acquisition.tempfile, "mkdtemp", lambda **kwargs: mkdtemp(dir=tmp_path, **kwargs))
        patch.setattr(acquisition, "os", SimpleNamespace(**{**vars(acquisition.os), "open": attempted, "close": close}))
        assert await _submit() is None
    attempted.assert_called_once()
    if state == "opened_replacement":
        close.assert_called_once()
    folder = attempted.call_args.args[0]
    assert folder.exists() == (state != "empty")
    if state == "occupied":
        assert (folder / "keep").exists()
    movie.provider.acquire.assert_not_awaited()
    assert await _submit()


@pytest.mark.asyncio
async def test_missing_directory_flags_reject_before_stage_creation(movie, monkeypatch) -> None:
    """
    缺少安全打开目录所需的标志时，不分配暂存目录。
    """
    create = Mock()
    monkeypatch.setattr(acquisition, "os", SimpleNamespace(O_RDONLY=0))
    monkeypatch.setattr(acquisition.tempfile, "mkdtemp", create)
    assert await _submit() is None
    create.assert_not_called()
    movie.provider.acquire.assert_not_awaited()
