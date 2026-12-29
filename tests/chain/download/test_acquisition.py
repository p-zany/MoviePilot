"""
用受控的搜索快照和获取方检查手动与订阅交付调度。整理链的文件及历史写入另行验证。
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
        **_SELECTION.model_dump(), title="影片", can_download=True, registration_id=registry.source_snapshot()[0].registration_id,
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
        commit(tmp_path / "target.strm")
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
async def test_batch_expiry_is_distinct_from_an_individual_failure(movie):
    """
    预览后的旧视频身份和重载均须停止队列。某一集交付失败可继续下一集。
    """
    registration = movie.row.resource.registration_id

    async def submit():
        """
        测试同一批次的身份约束不会改变下载历史编号。
        """
        return await acquisition.acquire_resource(_SELECTION, user_id=7, registration_id=registration)

    with pytest.raises(acquisition.ResourceSelectionExpired):
        await acquisition.acquire_resource(_SELECTION, user_id=7, registration_id="stale")
    movie.row.media_info_is_target = False
    with pytest.raises(acquisition.ResourceSelectionExpired):
        await submit()
    movie.row.media_info_is_target = True
    movie.provider.acquire.assert_not_awaited()
    movie.provider.acquire.side_effect = ValueError("单项失败")
    assert await submit() is None
    movie.provider.acquire.side_effect = None
    assert await submit() == await _submit()
    movie.registry.replace("Demo", movie.capabilities)
    with pytest.raises(acquisition.ResourceSelectionExpired):
        await submit()


@pytest.mark.asyncio
async def test_only_live_snapshot_can_be_retried_with_same_history_key(movie) -> None:
    """
    重新注册同一实例也必须重新搜索，搜索后同一身份仍映射到持久历史编号。
    """
    first = await _submit()
    assert first and re.fullmatch("resource:[a-f0-9]{64}", first)
    # 新增季集身份不能改变旧电影的请求编号。
    assert first == "resource:4d6c956b158537a8c82620cc11022fbe6174659fc4a416794be96423e7daf782"
    movie.load.assert_awaited_once_with(7)
    request = movie.provider.acquire.await_args.args[0]
    movie.provider.finalize.assert_awaited_once_with(request, committed=True)
    assert first == f"resource:{request.request_id}" and not Path(request.staging_dir).exists()
    movie.registry.replace("Demo", movie.capabilities)
    assert await _submit() is None
    movie.provider.acquire.assert_awaited_once()
    batch = movie.registry.source_snapshot()[0].registration_id
    movie.row.resource = movie.row.resource.model_copy(update={
        "registration_id": batch, "source_name": "新名称", "page_url": "https://video.example.org/123",
        "thumbnail_url": "https://img.example.org/123.jpg",
    })
    assert await _submit() == first
    retry = movie.provider.acquire.await_args.args[0]
    assert retry.staging_dir != request.staging_dir and not Path(retry.staging_dir).exists()
    assert {"source_name", "page_url", "thumbnail_url"}.isdisjoint(retry.resource.model_dump())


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


@pytest.mark.asyncio
async def test_manual_and_subscription_share_episode_identity_and_verified_destination(movie, tmp_path) -> None:
    """
    单集绑定要求与详情搜索同季同集。自动重试复用交付键，不读取网页用户缓存。
    """
    selection = ResourceDownloadRequest.model_validate({
        **_SELECTION.model_dump(), "media_type": "电视剧", "season": 0, "episodes": [2],
    })
    movie.snapshot.params.update(type="电视剧", season="0")
    movie.row.media_info.type = "电视剧"
    movie.row.resource = movie.row.resource.model_copy(update={**selection.model_dump(), "can_download": True})
    movie.load.return_value = SearchLastContextData.model_validate_json(movie.snapshot.model_dump_json())
    for invalid in ({"season": 1}, {"episodes": (1,)}):
        assert await _submit(selection.model_copy(update=invalid)) is None
    movie.load.return_value.params["season"] = "1"
    assert await _submit(selection) is None
    movie.load.return_value.params.update(season="0", episode="1")
    assert await _submit(selection) is None
    movie.provider.acquire.assert_not_awaited()
    movie.load.return_value.params["episode"] = "2"
    delivered = await _submit(selection)
    assert delivered
    movie.provider.finalize.assert_awaited_once_with(
        movie.provider.acquire.await_args.args[0], committed=True, destination=str(tmp_path / "target.strm"),
    )
    movie.load.reset_mock()
    movie.capabilities.sources[0].search_subscription = AsyncMock()
    automatic = await acquisition.acquire_subscription_resource(
        movie.row.resource, registry=movie.registry, is_current=lambda: True,
    )
    assert automatic == delivered
    movie.load.assert_not_awaited()
    other = movie.row.resource.model_copy(update={"episodes": (1,)})
    different = await acquisition.acquire_subscription_resource(other, registry=movie.registry, is_current=lambda: True)
    assert different and different != delivered


@pytest.mark.asyncio
async def test_scoped_delivery_requires_registration_and_scope_but_no_generic_subscription(movie):
    """
    只支持指定范围的来源可以交付，但不得被普通订阅或不同的实例和范围调用。
    """
    from app.domain.resources import ResourceGroup, SubscriptionGroup

    scope = SubscriptionGroup(
        plugin_id="Demo", source_id="demo", type_id="demo.video", scope_id="voice-en", title="原声",
    )
    proof = ResourceGroup(id="temporary", label="配音", title="原声", scope_id="voice-en")
    candidate = movie.row.resource.model_copy(update={
        "can_download": True, "media_type": "电视剧", "season": 1, "episodes": (1,), "groups": (proof,),
    })
    movie.capabilities.sources[0].search_group_subscription = AsyncMock()
    for group in (None, scope.model_copy(update={"scope_id": "other"}), scope.model_copy(update={"plugin_id": "other"})):
        assert not await acquisition.acquire_subscription_resource(
            candidate, registry=movie.registry, is_current=lambda: True, group=group,
        )
    movie.provider.acquire.assert_not_awaited()
    assert await acquisition.acquire_subscription_resource(
        candidate, registry=movie.registry, is_current=lambda: True, group=scope,
    )
    assert not movie.provider.acquire.await_args.args[0].resource.groups


@pytest.mark.asyncio
async def test_subscription_requires_permission_and_stops_before_revoked_delivery(movie) -> None:
    """
    未授权、未明确启用和暂停的订阅均不发起交付，获取期间撤销授权不能提交播放绑定。
    """
    candidate = movie.row.resource.model_copy(update={"can_download": True})

    async def submit():
        """
        订阅链的同步权限检查只能在线程中调用。
        """
        return await acquisition.acquire_subscription_resource(
            candidate, registry=movie.registry, is_current=authorized,
        )

    current = True
    main = threading.get_ident()

    def authorized():
        """
        模拟读取账号和订阅最新状态。
        """
        assert threading.get_ident() != main
        return current

    assert not await submit()
    movie.capabilities.sources[0].search_subscription = AsyncMock()
    with scoped_download_owner(None):
        assert not await submit()
    current = False
    assert not await submit()
    movie.provider.acquire.assert_not_awaited()
    current = True

    async def revoke(_request):
        """
        模拟获取期间暂停。
        """
        nonlocal current
        current = False
        return _COMPLETE

    movie.provider.acquire.side_effect = revoke
    assert not await submit()
    movie.provider.finalize.assert_awaited_once_with(movie.provider.acquire.await_args.args[0], committed=False)
    movie.load.assert_not_awaited()


@pytest.mark.asyncio
async def test_subscription_reload_during_owner_check_discards_candidate(movie) -> None:
    """
    查询账号时发生重载，即使账号权限仍有效也不能再调用旧来源。
    """
    movie.capabilities.sources[0].search_subscription = AsyncMock()
    candidate = movie.row.resource.model_copy(update={"can_download": True})

    def reload_during_check():
        """
        模拟账号核实期间插件重载，注册批次发生变化。
        """
        movie.registry.replace("Demo", movie.capabilities)
        return True

    assert not await acquisition.acquire_subscription_resource(
        candidate, registry=movie.registry, is_current=reload_during_check,
    )
    movie.provider.acquire.assert_not_awaited()
    movie.provider.finalize.assert_not_awaited()


@pytest.mark.asyncio
async def test_uncertain_episode_requires_current_confirmation_and_keeps_identity(movie):
    """
    核对标记仅对当前快照中的可交付单集有效，不得替用户指定集号或影响请求编号。
    """
    selection = ResourceDownloadRequest.model_validate({
        **_SELECTION.model_dump(), "media_type": "电视剧", "season": 0, "episodes": [2],
    })
    confirmed = ResourceDownloadRequest(**selection.model_dump(), confirm_match=True)
    movie.snapshot.params.update(type="电视剧", season="0", episode="2")
    movie.row.media_info.type = "电视剧"
    candidate = movie.row.resource.model_copy(update={
        **selection.model_dump(), "can_download": True, "match_warning": "季号待核对",
    })
    movie.capabilities.sources[0].search_subscription = AsyncMock()
    assert await acquisition.acquire_subscription_resource(
        candidate, registry=movie.registry, is_current=lambda: True,
    ) is None
    for update in ({"episodes": ()}, {"episodes": (1,)}, {"can_download": False}, {"match_warning": None}):
        movie.row.resource = candidate.model_copy(update=update)
        assert await _submit(confirmed) is None
    movie.row.resource = candidate
    assert await _submit(selection) is None
    assert await _submit(confirmed.model_copy(update={"episodes": (1,)})) is None
    movie.provider.acquire.assert_not_awaited()
    delivered = await _submit(confirmed)
    assert delivered and confirmed.model_dump_json() == selection.model_dump_json()
    request = movie.provider.acquire.await_args.args[0]
    assert "match_warning" not in request.resource.model_dump()
    movie.row.resource = candidate.model_copy(update={"match_warning": None})
    assert await _submit(confirmed) is None
    assert await _submit(selection) == delivered


@pytest.mark.asyncio
async def test_manual_movie_requires_exact_confirmation_and_remains_private(movie):
    """
    核对状态取自最近一次搜索。只读和不可下载优先，确认不能让疑似结果进入订阅。
    """
    candidate = movie.row.resource.model_copy(update={
        "match_warning": "年份不同", "match_level": "possible", "source_order": 0, "byline": "creator",
    })
    movie.capabilities.sources[0].search_subscription = AsyncMock()
    confirmed = ResourceDownloadRequest(**_SELECTION.model_dump(), confirm_match=True)
    assert await _submit(confirmed) is None
    for update in ({"view_only": True}, {"can_download": False}, {"match_warning": None},
                   {"can_download": False, "match_warning": None, "match_level": "high"}):
        movie.row.resource = candidate.model_copy(update=update)
        assert await _submit() is None and await _submit(confirmed) is None
        assert await acquisition.acquire_subscription_resource(
            movie.row.resource, registry=movie.registry, is_current=lambda: True,
        ) is None
    movie.row.resource = candidate
    assert await _submit() is None
    movie.provider.acquire.assert_not_awaited()
    delivered = await _submit(confirmed)
    request = movie.provider.acquire.await_args.args[0]
    assert delivered and delivered == f"resource:{request.request_id}"
    assert {"byline", "source_order", "match_warning", "match_level"}.isdisjoint(request.resource.model_dump())


@pytest.mark.asyncio
async def test_only_explicit_permitted_choice_reaches_provider(movie):
    """
    用户的人工选集必须命中已核实的本季范围。已知集号、过期或只读候选不能重新绑定。
    """
    from app.domain.resources import ResourceGroup

    selection = ResourceDownloadRequest(
        **{**_SELECTION.model_dump(), "media_type": "电视剧"}, season=0, episodes=(2,), confirm_match=True,
    )
    movie.snapshot.params.update(type="电视剧", season="0")
    movie.row.media_info.type = "电视剧"
    candidate = movie.row.resource.model_copy(update={
        "media_type": "电视剧", "season": 0, "episode_choices": (2, 5), "match_warning": "集号未知",
        "season_episode_numbers": (2, 5), "library_episodes": (5,), "byline": "工作室", "byline_verified": True,
        "season_episode_count": 32, "groups": (ResourceGroup(id="en", title="英配", label="语言", expand_label="更多"),),
    })
    movie.row.resource = candidate
    assert await _submit(selection.model_copy(update={"episodes": (3,)})) is None
    assert await _submit(selection.model_copy(update={"confirm_match": False})) is None
    for update in ({"view_only": True}, {"episodes": (1,)}, {"episode_choices": (5,)}, {"match_warning": None}):
        movie.row.resource = candidate.model_copy(update=update)
        assert await _submit(selection) is None
    movie.row.resource = candidate
    movie.snapshot.params["episode"] = "5"
    assert await _submit(selection) is None
    movie.provider.acquire.assert_not_awaited()
    movie.snapshot.params["episode"] = "2"
    delivered = await _submit(selection)
    request = movie.provider.acquire.await_args.args[0]
    assert delivered and request.resource.episodes == (2,) and not request.resource.episode_choices
    fields = {"season_episode_count", "season_episode_numbers", "library_episodes", "byline", "byline_verified"}
    assert not fields.intersection(request.resource.model_dump())
    assert not request.resource.groups and movie.row.resource.groups[0].expand_label
    assert movie.row.resource.season_episode_count == 32
    assert movie.row.resource.episodes == () and movie.row.resource.episode_choices == (2, 5)
    movie.row.resource = candidate.model_copy(update={"episode_choices": (), "episodes": (2,)})
    assert await _submit(selection) == delivered
