"""
原生搜索源的身份、隔离与重载边界。所有来源只返回内存中的模拟数据。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import Field, JsonValue

from app.chain.search import resources
from app.domain.context import Context, MediaInfo, TorrentInfo
from app.domain.resources import (
    Resource,
    ResourceCapabilities,
    ResourceGroup,
    ResourceSchema,
    ResourceType,
    SearchRequest,
)
from app.runtime.extensions.plugin.resources import ResourceRegistry
from app.schemas.types import MediaSource, MediaType


class _Metadata(ResourceSchema):
    """
    来源必须提供频道，省略认证状态时按未认证处理。
    """

    channel: str = Field(..., description="频道名")
    verified: bool = Field(default=False, description="频道是否通过认证")
    labels: list[JsonValue] = Field(default_factory=list, description="来源附加的展示标签")


_VIDEO = ResourceType(
    type_id="demo.video", name="视频", attributes=_Metadata, subscription_media_types=("电影", "电视剧"),
)
_OTHER = ResourceType(type_id="demo.other", name="同一插件的其它类型")


def _source(name: str, *items: Resource) -> SimpleNamespace:
    """
    构造仅提供视频的异步来源，保留调用参数供断言。
    """
    return SimpleNamespace(source_id=name, type_ids=(_VIDEO.type_id,), search=AsyncMock(return_value=items))


def _provider(name: str = "demo.strm") -> SimpleNamespace:
    """
    声明同步交付协议，检索时不允许调用获取或确认方法。
    """
    return SimpleNamespace(
        provider_id=name, type_ids=(_VIDEO.type_id,), library_root="/movies",
        acquire=AsyncMock(), finalize=AsyncMock(),
    )


def _registry(*sources: SimpleNamespace) -> ResourceRegistry:
    """
    注册同一个插件发布的多个检索源，它们无权返回仅声明但不支持的其它类型。
    """
    registry = ResourceRegistry()
    registry.replace("Demo", ResourceCapabilities(types=(_VIDEO, _OTHER), sources=sources))
    return registry


def _movie() -> MediaInfo:
    """
    模拟元数据已补全的详情搜索。
    """
    return MediaInfo(media_source=MediaSource.TMDB, media_id="123", type=MediaType.MOVIE, title="镜子", year="1975")


def _video() -> Resource:
    """
    生成有完整身份的候选，扩展属性中的默认值应由宿主校验时补齐。
    """
    return Resource(
        type_id="demo.video", source_id="first", resource_id="one", title="镜子",
        media_source=MediaSource.TMDB.value, media_type=MediaType.MOVIE.value, media_id="123",
        attributes={"channel": "资料馆"},
    )


@pytest.mark.asyncio
async def test_scope_and_schema_reject_only_invalid_candidates() -> None:
    """
    来源不能越过注册时的能力范围或伪造身份，去重保留同一作品的各个版本和不同来源。
    """
    video = _video()
    bad = [
        {"source_id": "second", "resource_id": "forged"},
        {"type_id": _OTHER.type_id, "attributes": {}, "resource_id": "other"},
        {"media_id": "124"}, {"media_source": "douban"}, {"media_type": "电视剧"},
        {"media_source": None, "media_type": None, "media_id": None}, {"season": 1},
        {"attributes": {"channel": "资料馆", "verified": 1}},
        {"attributes": {"channel": "资料馆", "labels": [{"site_cookie": "private"}]}},
        {"attributes": {"channel": "资料馆", "labels": [{"link": "https://example.invalid/video"}]}},
        {"attributes": {"channel": "资料馆", "labels": ["token=private"]}},
        {"attributes": {"channel": "资料馆", "labels": [{"page_url": "https://video.example.org"}]}},
        {"title": "https://video.example.org/watch"},
        {"resource_id": "magnet:?sample"}, {"title": "untrusted\nheader"},
    ]
    first = _source(
        "first",
        *(video.model_copy(update={"resource_id": f"invalid-{i}", **data}) for i, data in enumerate(bad)),
        video.model_copy(update={"registration_id": "forged", "can_download": True}),
        video.model_copy(update={"title": "重复"}), video.model_copy(update={"resource_id": "two"}),
    )
    second = _source("second", video.model_copy(update={"source_id": "second"}))
    registry = _registry(first, second)
    first.type_ids = (_VIDEO.type_id, _OTHER.type_id)
    first.source_id = "second"
    items = await resources.search_resources(_movie(), registry=registry)
    assert [(item.source_id, item.resource_id) for item in items] == [
        ("first", "one"), ("first", "two"), ("second", "one"),
    ]
    assert items[0].registration_id == registry.source_snapshot()[0].registration_id
    assert all(not item.can_download and "can_download" not in item.model_dump() for item in items)
    assert all(item.title == video.title and item.media_id == "123" for item in items)
    assert all(item.attributes == {"channel": "资料馆", "verified": False, "labels": []} for item in items)


@pytest.mark.asyncio
async def test_source_display_uses_registration_without_changing_selection_or_deduplication() -> None:
    """
    展示名称由注册快照覆盖。页面不同的重复版本只保留首条，来源同名时仍分别返回。
    """
    video = _video()
    page = "https://video.example.org/watch?v=one"
    displayed = video.model_copy(update={"page_url": page, "source_name": "伪造名称"})
    first = _source("first", displayed, video.model_copy(update={"page_url": "https://video.example.org/another"}))
    second = _source("second", displayed.model_copy(update={"source_id": "second", "page_url": "file:///private"}))
    legacy = _source("legacy", displayed.model_copy(update={"source_id": "legacy"}))
    first.source_name = second.source_name = "资料馆"
    registry = _registry(first, second, legacy)
    first.source_name = "未注册"
    results = await resources.search_resources(_movie(), registry=registry)
    assert [(item.source_id, item.source_name, item.page_url) for item in results] == [
        ("first", "资料馆", page), ("second", "资料馆", None), ("legacy", "legacy", page),
    ]
    assert resources.resource_selection(results[0]) == resources.resource_selection(video)
    assert displayed.source_name == "伪造名称"


@pytest.mark.asyncio
async def test_download_hint_tracks_current_provider_without_acquiring() -> None:
    """
    当前注册提供唯一同步获取方时才提示可下载。重载前的声明和超长编号不能开启下载。
    """
    video = _video()
    source = _source("first", video, video.model_copy(update={"resource_id": "x" * 257}))
    provider = _provider()
    registry = ResourceRegistry()
    registry.replace("Demo", ResourceCapabilities(types=(_VIDEO,), sources=(source,), providers=(provider,)))
    first, long_id = await resources.search_resources(_movie(), registry=registry)
    assert first.model_dump(mode="json")["can_download"] is True
    assert Resource.model_validate_json(first.model_dump_json()).can_download
    assert not video.can_download and not long_id.can_download
    for providers in ((provider, _provider("alternate")), ()):
        registry.replace("Demo", ResourceCapabilities(types=(_VIDEO,), sources=(source,), providers=providers))
        updated, _ = await resources.search_resources(_movie(), registry=registry)
        assert updated.registration_id != first.registration_id
        assert not updated.can_download
    provider.acquire.assert_not_awaited()
    provider.finalize.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["title", "douban", "series", "invalid_id"])
async def test_download_hint_requires_explicit_tmdb_details(query: str) -> None:
    """
    关键词、其它资料来源和缺少季集的剧集都只显示结果，不能靠候选自报的电影身份获得下载入口。
    """
    media = _movie()
    if query == "douban":
        media.media_source = MediaSource.Douban
    elif query == "series":
        media.type = MediaType.TV
    elif query == "invalid_id":
        media.media_id = "1234567890"
    item = _video().model_copy(update={
        "media_source": media.media_source.value, "media_type": media.type.value,
        "media_id": media.media_id, "can_download": True,
    })
    source = _source("first", item)
    registry = ResourceRegistry()
    registry.replace("Demo", ResourceCapabilities(types=(_VIDEO,), sources=(source,), providers=(_provider(),)))
    result, = await resources.search_resources(media, raw_title=query == "title", registry=registry)
    assert not result.can_download


@pytest.mark.asyncio
async def test_broken_download_capability_keeps_other_types(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    获取方属性异常时保留展示信息，不影响同一来源的其它类型，不记录插件异常正文。
    """
    other = _video().model_copy(update={"type_id": _OTHER.type_id, "attributes": {}})
    source = _source("first", other, _video())
    source.type_ids = (_OTHER.type_id, _VIDEO.type_id)
    registry = ResourceRegistry()
    registry.replace("Demo", ResourceCapabilities(types=(_VIDEO, _OTHER), sources=(source,), providers=(_provider(),)))
    lookup = registry.staged_provider

    def broken(registered, type_id):
        """
        模拟某个类型的获取方在读取声明时出错。
        """
        if type_id == _OTHER.type_id:
            raise ValueError("private")
        return lookup(registered, type_id)

    log = Mock()
    monkeypatch.setattr(resources, "logger", log)
    monkeypatch.setattr(registry, "staged_provider", broken)
    readonly, available = await resources.search_resources(_movie(), registry=registry)
    assert not readonly.can_download and available.can_download
    assert "private" not in str(log.mock_calls)


@pytest.mark.asyncio
async def test_query_projects_public_metadata_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    详情保留媒体身份，普通关键词不附带资料，订阅与无身份的详情不检索。
    """
    source = _source("first")
    registry = _registry(source)
    media = _movie()
    media.en_title, media.original_title, media.runtime = "Mirror", "Зеркало", 106
    media.directors = [
        {"name": "剪辑", "job": "Editor"}, {"name": "未注明职务"},
        {"name": "导演", "original_name": "Director", "job": "Director"},
    ]
    await resources.search_resources(media, registry=registry)
    source.search.assert_awaited_once_with(SearchRequest(
        query="镜子", year=1975, original_title="Зеркало", en_title="Mirror", runtime_minutes=106,
        director="导演", original_director="Director", media_source="themoviedb", media_id="123", media_type="电影",
    ))
    source.search.reset_mock()
    await resources.search_resources(media, raw_title=True, registry=registry)
    source.search.assert_awaited_once_with(SearchRequest(query="镜子"))
    source.search.reset_mock()
    assert not await resources.search_resources(MediaInfo(title="镜子"), registry=registry)
    assert not await resources.search_resources(MediaInfo(), raw_title=True, registry=registry)
    assert not await resources.search_resources(media, registry=registry, season=-1)
    monkeypatch.setattr(resources, "current_activity_run", lambda: object())
    assert not await resources.search_resources(media, registry=registry)
    source.search.assert_not_awaited()


@pytest.mark.asyncio
async def test_season_zero_is_not_an_unspecified_season() -> None:
    """
    搜索特别篇时丢弃普通季与未注明季号的结果。
    """
    media = _movie()
    media.type = MediaType.TV
    source = _source("first", *(
        _video().model_copy(update={"media_type": "电视剧", "season": season}) for season in (1, None, 0)
    ))
    item, = await resources.search_resources(media, registry=_registry(source), season=0)
    assert item.season == 0


@pytest.mark.asyncio
async def test_partial_failure_timeout_and_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    单个来源失败、取消或超时不影响其它结果，拒绝记录插件异常正文。
    """
    waiting = asyncio.Event()
    stopped = asyncio.Event()

    async def blocked(_request: SearchRequest) -> None:
        """
        模拟永不主动完成的来源。
        """
        try:
            await waiting.wait()
        finally:
            stopped.set()

    broken, slow, cancelled = _source("broken"), _source("slow"), _source("cancelled")
    broken.search.side_effect = ValueError("private")
    slow.search.side_effect = blocked
    cancelled.search.side_effect = asyncio.CancelledError()
    registry = _registry(broken, slow, cancelled, _source("first", _video()))
    log = Mock()
    monkeypatch.setattr(resources, "logger", log)
    monkeypatch.setattr(resources, "_SOURCE_TIMEOUT_SECONDS", 0.05)
    async with asyncio.timeout(2):
        item, = await resources.search_resources(_movie(), registry=registry)
    assert item.source_id == "first" and stopped.is_set()
    assert log.warning.call_count == 2 and "private" not in str(log.mock_calls)


@pytest.mark.asyncio
async def test_reinitialization_discards_finished_and_pending_results() -> None:
    """
    同批快源先完成，慢源返回前插件重载，整批旧结果必须作废。
    """
    done = asyncio.Event()
    first, second = _source("first"), _source("second")
    declarations = ResourceCapabilities(types=(_VIDEO,), sources=(first, second))
    registry = ResourceRegistry()
    registry.replace("Demo", declarations)

    async def fast(_request: SearchRequest) -> list[Resource]:
        """
        先返回有效候选。
        """
        done.set()
        return [_video()]

    async def slow(_request: SearchRequest) -> list[Resource]:
        """
        快源完成后模拟同一实例重载。
        """
        await done.wait()
        registry.replace("Demo", declarations)
        return [_video().model_copy(update={"source_id": "second"})]

    first.search.side_effect, second.search.side_effect = fast, slow
    async with asyncio.timeout(2):
        assert not await resources.search_resources(_movie(), registry=registry)
    second.search.assert_awaited_once()


@pytest.mark.asyncio
async def test_caller_cancellation_reaches_active_sources() -> None:
    """
    上层取消后，所有在途来源都必须收尾。
    """
    entered, stopped = asyncio.Event(), asyncio.Event()

    async def blocked(_request: SearchRequest) -> None:
        """
        等待调用方取消。
        """
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    source = _source("first")
    source.search.side_effect = blocked
    task = asyncio.create_task(resources.search_resources(_movie(), registry=_registry(source)))
    async with asyncio.timeout(2):
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert stopped.is_set()


def test_builtin_bt_preserves_ids_across_url_changes_and_distinguishes_sites() -> None:
    """
    内置种子标识只依赖站点和原去重键，不携带站点 Cookie、下载地址、详情或副标题。
    """
    torrent = TorrentInfo(site=1, site_name="PT", title="镜子", description="副标题", site_cookie="private")
    context = Context(torrent_info=torrent, media_info=_movie())
    first = resources.torrent_resource(context)
    assert first and (first.type_id, first.source_id) == ("bt.torrent", "builtin.bt")
    assert first.media_id == "123" and first.title == "镜子"
    assert {"can_download", "source_name", "page_url", "thumbnail_url"}.isdisjoint(first.model_dump())
    torrent.enclosure = "https://example.invalid/changed"
    assert first == resources.torrent_resource(context)
    assert not any(value in first.model_dump_json() for value in ["private", "副标题", "example.invalid"])
    torrent.site = 2
    second = resources.torrent_resource(context)
    assert second and second.resource_id != first.resource_id
    assert torrent.site_cookie == "private" and context.torrent_info is torrent
    assert resources.torrent_resource(Context()) is None


@pytest.mark.asyncio
async def test_unregister_while_queued_skips_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    第一项占用唯一名额时停用插件，排队的下一项不应再调用已停用对象。
    """
    first, queued = _source("first"), _source("queued")
    registry = _registry(first, queued)
    monkeypatch.setattr(resources, "_MAX_ACTIVE_SOURCES", 1)

    async def disable(_request: SearchRequest) -> list[Resource]:
        """
        等另一项进入排队后再模拟停用。
        """
        await asyncio.sleep(0)
        registry.remove("Demo")
        return [_video()]

    first.search.side_effect = disable
    assert not await resources.search_resources(_movie(), registry=registry)
    first.search.assert_awaited_once()
    queued.search.assert_not_awaited()


@pytest.mark.asyncio
async def test_late_result_and_invalid_source_return_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    来源吞掉超时取消也不能追加逾期结果，返回错误容器的来源同样隔离。
    """
    first, invalid = _source("first"), _source("invalid")
    invalid.search.return_value = {"items": [_video()]}

    async def late(_request: SearchRequest) -> list[Resource]:
        """
        模拟取消时回传部分结果的插件。
        """
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return [_video()]
        return []

    monkeypatch.setattr(resources, "_SOURCE_TIMEOUT_SECONDS", 0.05)
    first.search.side_effect = late
    async with asyncio.timeout(2):
        assert not await resources.search_resources(_movie(), registry=_registry(first, invalid))
    first.search.assert_awaited_once()
    invalid.search.assert_awaited_once()


@pytest.mark.asyncio
async def test_episode_details_preserve_scope_and_separate_manual_and_subscription_queries() -> None:
    """
    相同版本号的不同季集分别保留。手动搜索可展示多集包，订阅只能使用专门返回的单集。
    """
    media = _movie()
    media.type = MediaType.TV
    items = [
        _video().model_copy(update={"media_type": "电视剧", "season": season, "episodes": episodes})
        for season, episodes in ((0, (1,)), (0, (2,)), (1, (2,)), (0, (2, 3)))
    ]
    source = _source("first", *items)
    other = _source("manual")
    registry = ResourceRegistry()
    registry.replace("Demo", ResourceCapabilities(types=(_VIDEO,), sources=(source, other), providers=(_provider(),)))
    manual = await resources.search_resources(media, registry=registry)
    assert [item.can_download for item in manual] == [True, True, True, False]
    assert [item.episodes for item in manual] == [item.episodes for item in items]
    source.search_subscription = AsyncMock(return_value=items)
    result, = await resources.search_subscription_resources(
        media, source_key="Demo/first", season=0, episodes=(2, 3), registry=registry,
    )
    assert result == manual[1]
    request = source.search_subscription.await_args.args[0]
    assert request.season == 0 and request.episodes == (2, 3)
    source.search.assert_awaited_once()
    other.search.assert_awaited_once()
    for season, episodes in ((None, (2,)), (0, ()), (0, (2, 2))):
        assert not await resources.search_subscription_resources(
            media, source_key="Demo/first", season=season, episodes=episodes, registry=registry,
        )
    media.episode_group = "other"
    assert not await resources.search_resources(media, registry=registry, season=0)
    assert not await resources.search_subscription_resources(
        media, source_key="Demo/first", season=0, episodes=(2,), registry=registry,
    )
    source.search_subscription.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("generic", [False, True])
async def test_group_subscription_checks_plugin_and_membership_without_fallback(generic):
    """
    指定订阅只调用对应实例的分组能力，二次核对真实成员，禁止回退普通订阅或手动检索。
    """
    from app.domain.resources import SubscriptionGroup

    media = _movie()
    media.type = MediaType.TV
    voice = ResourceGroup(id="en", title="英语", label="配音", scope_id="original", can_subscribe=True, can_batch=True)
    item = _video().model_copy(update={
        "media_type": "电视剧", "season": 0, "episodes": (2,), "groups": (voice,),
        "library_episodes": (1,), "season_episode_numbers": (1, 2),
    })
    source, other = _source("first", item), _source("other")
    if generic:
        source.search_subscription = AsyncMock(return_value=[item])
    other.search_group_subscription = AsyncMock(return_value=[])
    source.search_group_subscription = AsyncMock(return_value=[
        item.model_copy(update={"groups": (voice.model_copy(update={"id": "new-name"}),)}),
        item.model_copy(update={"resource_id": "wrong", "groups": (voice.model_copy(update={"scope_id": "dub"}),)}),
        item.model_copy(update={"resource_id": "hidden", "groups": (voice.model_copy(update={"visible": False}),)}),
        item.model_copy(update={"resource_id": "low", "match_level": "low"}),
    ])
    registry = ResourceRegistry()
    registry.replace("Demo", ResourceCapabilities(types=(_VIDEO,), sources=(source, other), providers=(_provider(),)))
    manual, = await resources.search_resources(media, registry=registry)
    assert manual.groups == (voice,) and manual.library_episodes == (1,) and manual.season_episode_numbers == (1, 2)
    single, = await resources.search_resources(media, registry=registry, season=0, episodes=(2,))
    assert not single.groups[0].can_subscribe and not single.groups[0].can_batch and not single.groups[0].scope_id
    group = SubscriptionGroup(
        plugin_id="Demo", source_id="first", type_id="demo.video", scope_id="original", title="节目",
    )
    query = {"season": 0, "episodes": (2,), "registry": registry}
    result, = await resources.search_subscription_resources(media, source_key="Demo/first", group=group, **query)
    assert result.resource_id == "one" and result.can_download
    assert result.groups[0].id == "new-name" and not result.library_episodes and not result.season_episode_numbers
    assert source.search_group_subscription.await_args.args[1:] == (group.scope_id,)
    stale = group.model_copy(update={"plugin_id": "Different"})
    assert not await resources.search_subscription_resources(media, source_key="Demo/first", group=stale, **query)
    source.search_group_subscription.assert_awaited_once()
    del source.search_group_subscription
    assert not await resources.search_subscription_resources(media, source_key="Demo/first", group=group, **query)
    if generic:
        source.search_subscription.assert_not_awaited()
    other.search_group_subscription.assert_not_awaited()
    assert source.search.await_count == 2


def test_subscription_catalog_preserves_media_and_scope_boundaries() -> None:
    """
    目录只列出当前可交付且明确支持该媒体的来源，指定范围能力不能充当普通检索授权。
    """
    source = _source("first")
    source.search_group_subscription = AsyncMock()
    other = _source("second")
    other.search_subscription = AsyncMock()
    registry = ResourceRegistry()
    tv = _VIDEO.model_copy(update={"subscription_media_types": ("电视剧",)})
    registry.replace("Demo", ResourceCapabilities(types=(tv,), sources=(source, other), providers=(_provider(),)))
    sites = {"id": "builtin.bt", "name": "PT 站点", "can_search": True, "can_bind": False}
    assert resources.subscription_source_options(registry, "音乐") == []
    assert resources.subscription_source_options(registry, "电影") == [sites]
    assert resources.subscription_source_options(registry, "电视剧") == [
        sites,
        {"id": "Demo/first", "name": "first", "can_search": False, "can_bind": True},
        {"id": "Demo/second", "name": "second", "can_search": True, "can_bind": False},
    ]
    order = ["Demo/first", "builtin.bt", "Demo/second"]
    resources.validate_subscription_sources(registry, "电视剧", order, bound_key="Demo/first")
    with pytest.raises(ValueError):
        resources.validate_subscription_sources(registry, "电视剧", order)
    with pytest.raises(ValueError):
        resources.validate_subscription_sources(registry, "电视剧", order[1:], bound_key="Demo/first")
    registry.remove("Demo")
    resources.validate_subscription_sources(registry, "电视剧", order, bound_key="Demo/first", existing=order)
    with pytest.raises(ValueError):
        resources.validate_subscription_sources(registry, "电视剧", order[1:])


@pytest.mark.asyncio
async def test_subscription_dispatch_belongs_to_one_owner_and_one_media_type() -> None:
    """
    同名来源的插件更替、媒体类型不符或获取能力丢失时，宿主不得发送订阅内容。
    """
    source = _source("first")
    source.search_subscription = AsyncMock(return_value=[])
    registry = ResourceRegistry()
    tv = _VIDEO.model_copy(update={"subscription_media_types": ("电视剧",)})
    for owner, kind in (("Another", _VIDEO), ("Demo", tv)):
        registry.replace(owner, ResourceCapabilities(types=(kind,), sources=(source,), providers=(_provider(),)))
        assert not await resources.search_subscription_resources(
            _movie(), source_key="Demo/first", registry=registry, season=None, episodes=(),
        )
        registry.remove(owner)
    source.search_subscription.assert_not_awaited()


@pytest.mark.parametrize(("declared", "expected"), [
    (15, 15), (10080, 10080), (14, None), (10081, None), (True, None), (30.0, None), ("30", None), (None, None),
])
def test_subscription_refresh_uses_only_valid_integer_minutes(declared, expected) -> None:
    """
    仅在允许的分钟范围内接纳同步整数声明，不转换、不截断，也不触发资源查询。
    """
    source = _source("first")
    source.search_subscription = AsyncMock()
    source.subscription_refresh_minutes = Mock(return_value=declared)
    registry = ResourceRegistry()
    registry.replace("Demo", ResourceCapabilities(types=(_VIDEO,), sources=(source,), providers=(_provider(),)))
    entry, = registry.source_snapshot()
    assert resources.subscription_refresh_minutes(registry, entry, MediaType.MOVIE.value, None) == expected
    source.subscription_refresh_minutes.assert_called_once_with(None)
    source.search_subscription.assert_not_awaited()


def test_subscription_refresh_rechecks_source_and_delivery() -> None:
    """
    不能单独交付、异步声明、未启用或重载期间的来源均不参与独立刷新。
    """
    source = _source("first")
    source.search_subscription = AsyncMock()
    source.subscription_refresh_minutes = Mock(return_value=30)
    registry = _registry(source)
    entry, = registry.source_snapshot()
    assert resources.subscription_refresh_minutes(registry, entry, MediaType.TV.value, None) is None
    source.subscription_refresh_minutes.assert_not_called()
    registry.replace("Demo", ResourceCapabilities(types=(_VIDEO,), sources=(source,), providers=(_provider(),)))
    entry, = registry.source_snapshot()
    source.subscription_refresh_minutes = AsyncMock(return_value=30)
    assert resources.subscription_refresh_minutes(registry, entry, MediaType.TV.value, None) is None
    source.subscription_refresh_minutes.assert_not_called()
    source.subscription_refresh_minutes = lambda _scope: registry.remove("Demo") or 30
    assert resources.subscription_refresh_minutes(registry, entry, MediaType.TV.value, None) is None
    assert not registry.has_sources()


@pytest.mark.asyncio
async def test_subscription_refresh_distinguishes_skipped_empty_and_failed_queries() -> None:
    """
    仅独立周期要求周期声明。检索失败用于退避，正常空结果照常计时，能力缺失不构成查询。
    """
    source = _source("first")
    registry = ResourceRegistry()
    registry.replace("Demo", ResourceCapabilities(types=(_VIDEO,), sources=(source,), providers=(_provider(),)))
    query = {"source_key": "Demo/first", "registry": registry, "season": None, "episodes": ()}
    outcomes = set()
    assert not await resources.search_subscription_resources(_movie(), **query, outcomes=outcomes)
    assert not outcomes
    source.search_subscription = AsyncMock(return_value=[])
    assert not await resources.search_subscription_resources(_movie(), **query, outcomes=outcomes, refresh=True)
    assert not outcomes
    source.search_subscription.assert_not_awaited()
    assert not await resources.search_subscription_resources(_movie(), **query, outcomes=outcomes)
    assert outcomes == {"success"}
    source.subscription_refresh_minutes = lambda _scope: 30
    for error, category in ((TimeoutError(), "timeout"), (ValueError(), "error")):
        outcomes.clear()
        source.search_subscription.side_effect = error
        assert not await resources.search_subscription_resources(_movie(), **query, outcomes=outcomes, refresh=True)
        assert outcomes == {category}


@pytest.mark.asyncio
async def test_subscription_only_uses_opted_in_source_and_known_provider() -> None:
    """
    普通搜索来源不参与自动下载。失去获取方后，即使搜索来源报告可下载也不会提交。
    """
    source = _source("first", _video())
    registry = ResourceRegistry()
    registry.replace("Demo", ResourceCapabilities(types=(_VIDEO,), sources=(source,), providers=(_provider(),)))
    assert not await resources.search_subscription_resources(
        _movie(), source_key="Demo/first", registry=registry, season=None, episodes=(),
    )
    source.search.assert_not_awaited()
    source.search_subscription = AsyncMock(return_value=[_video().model_copy(update={"can_download": True})])
    item, = await resources.search_subscription_resources(
        _movie(), source_key="Demo/first", registry=registry, season=None, episodes=(),
    )
    assert item.can_download and item.registration_id
    registry.replace("Demo", ResourceCapabilities(types=(_VIDEO,), sources=(source,)))
    assert not await resources.search_subscription_resources(
        _movie(), source_key="Demo/first", registry=registry, season=None, episodes=(),
    )
    assert not await resources.search_subscription_resources(
        _movie(), source_key="Demo/first", registry=registry, season=1, episodes=(1,),
    )
    assert source.search_subscription.await_count == 1


@pytest.mark.asyncio
async def test_single_episode_search_keeps_only_target_or_readonly_warning() -> None:
    """
    人工确认和明确单集共用目标约束，缺失集号的疑点只能查看，订阅跳过所有疑点。
    """
    media = _movie()
    media.type = MediaType.TV
    episode = _video().model_copy(update={"media_type": "电视剧", "season": 0, "episodes": (2,)})
    uncertain = episode.model_copy(update={"resource_id": "uncertain", "match_warning": "季号待核对"})
    items = [
        episode, uncertain, uncertain.model_copy(update={"episodes": ()}),
        uncertain.model_copy(update={"episodes": (1,)}), uncertain.model_copy(update={"episodes": (1, 2)}),
        uncertain.model_copy(update={"season": 1}),
        uncertain.model_copy(update={"resource_id": "unsafe", "match_warning": "token=private"}),
    ]
    source = _source("first", *items)
    registry = ResourceRegistry()
    registry.replace("Demo", ResourceCapabilities(types=(_VIDEO,), sources=(source,), providers=(_provider(),)))
    exact, review, readonly = await resources.search_resources(media, season=0, episodes=(2,), registry=registry)
    assert exact.can_download and not exact.match_warning
    assert review.can_download and review.match_warning and review.episodes == (2,)
    assert not readonly.can_download and not readonly.episodes and readonly.match_warning
    source.search_subscription = AsyncMock(return_value=items)
    assert await resources.search_subscription_resources(
        media, source_key="Demo/first", season=0, episodes=(2,), registry=registry,
    ) == [exact]


@pytest.mark.asyncio
async def test_group_capability_is_independent_and_only_projected_for_manual_tv() -> None:
    """
    只有异步分组能力和精确剧集搜索可补查，隐藏成员不能授权操作。
    """
    media = _movie()
    media.type = MediaType.TV
    group = ResourceGroup(
        id="en", title="原声", label="配音", expand_label="更多", scope_id="audio", can_batch=True, can_subscribe=True,
    )
    item = _video().model_copy(update={
        "media_type": "电视剧", "season": 0, "episodes": (2,),
        "groups": (group, group.model_copy(update={"id": "proof", "visible": False})),
    })
    source = _source("first", item)
    source.expand_group = Mock()
    source.search_subscription = AsyncMock(return_value=[item])
    registry = ResourceRegistry()
    registry.replace("Demo", ResourceCapabilities(types=(_VIDEO,), sources=(source,), providers=(_provider(),)))
    readonly, = await resources.search_resources(media, registry=registry)
    assert not readonly.groups[0].expand_label and not readonly.groups[0].can_subscribe
    assert readonly.groups[0].scope_id == "audio" and group.expand_label
    source.expand_group = AsyncMock()
    source.search_group_subscription = AsyncMock()
    manual, = await resources.search_resources(media, registry=registry)
    visible, proof = manual.groups
    assert visible == group
    assert not proof.visible and not proof.scope_id and not proof.expand_label
    assert not proof.can_batch and not proof.can_subscribe
    keyword, = await resources.search_resources(media, raw_title=True, registry=registry)
    auto, = await resources.search_subscription_resources(
        media, source_key="Demo/first", season=0, episodes=(2,), registry=registry,
    )
    assert not keyword.groups and not auto.groups
    source.expand_group.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_episodes_require_real_numbers_and_remain_separate_from_subscription(monkeypatch):
    """
    来源不能构造不存在的分集，也不能在选择一集时增加范围。TMDb 失败时仍可浏览，订阅保持严选。
    """
    media = _movie()
    media.type = MediaType.TV
    unknown = _video().model_copy(update={
        "media_type": "电视剧", "season": 0, "season_episode_count": 2, "episode_choices": (1, 2, 3, 5),
        "match_warning": "未知集号", "match_level": "possible",
        "groups": (ResourceGroup(id="a", title="原声", label="配音", expand_label="更多"),),
    })
    conflict = unknown.model_copy(update={"resource_id": "conflict", "view_only": True, "episodes": (4,)})
    source = _source("first", unknown, conflict)
    source.search_subscription = AsyncMock(return_value=[unknown, conflict])
    registry = ResourceRegistry()
    registry.replace("Demo", ResourceCapabilities(types=(_VIDEO,), sources=(source,), providers=(_provider(),)))
    fetch = AsyncMock(return_value=[SimpleNamespace(episode_number=n, season_number=0) for n in (2, 5)])
    monkeypatch.setattr(resources, "TmdbChain", lambda: SimpleNamespace(async_tmdb_episodes=fetch))
    assert not await resources.search_subscription_resources(
        media, source_key="Demo/first", season=0, episodes=(2,), registry=registry,
    )
    fetch.assert_not_awaited()
    selected, read = await resources.search_resources(media, season=0, episodes=(2,), registry=registry)
    assert selected.season_episode_count == 2
    assert selected.episode_choices == (2,) and selected.can_download and not selected.groups[0].expand_label
    assert read.view_only and not read.can_download and not read.episode_choices
    fetch.assert_awaited_once_with(tmdbid=123, season=0)
    source.expand_group = AsyncMock()
    selected, _ = await resources.search_resources(media, registry=registry)
    # 两集的编号可以是 2 和 5，不能用总数推断合法集号。
    assert selected.episode_choices == (2, 5) and selected.groups[0].expand_label
    fetch.return_value *= 2
    selected, _ = await resources.search_resources(media, season=0, registry=registry)
    assert selected.view_only and not selected.can_download and not selected.episode_choices
    fetch.side_effect = TimeoutError()
    selected, _ = await resources.search_resources(media, season=0, registry=registry)
    assert selected.view_only and not selected.can_download and not selected.episode_choices


@pytest.mark.asyncio
@pytest.mark.parametrize(("source_timeout", "choice_timeout"), [(2.0, 0.1), (0.3, 2.0)])
async def test_manual_choices_share_source_budget_and_only_downgrade_unverified_seasons(
    monkeypatch, source_timeout, choice_timeout,
):
    """
    分集核验受总预算和来源剩余时间共同限制。超时后不再查下一季，已核实和明确的候选继续可用。
    """
    media = _movie()
    media.type = MediaType.TV
    explicit = _video().model_copy(update={"media_type": "电视剧", "season": 0, "episodes": (2,)})
    unknown = [
        explicit.model_copy(update={
            "season": season, "resource_id": f"season-{season}", "episodes": (),
            "episode_choices": (2,), "match_warning": "未知集号",
        }) for season in range(3)
    ]
    source = _source("first", *unknown, explicit)
    registry = ResourceRegistry()
    registry.replace("Demo", ResourceCapabilities(types=(_VIDEO,), sources=(source,), providers=(_provider(),)))

    async def episodes(*, tmdbid, season):
        """
        特别篇资料及时返回，下一季耗尽预算。
        """
        assert tmdbid == 123
        if season:
            await asyncio.sleep(5)
        return [SimpleNamespace(season_number=season, episode_number=2)]

    fetch = AsyncMock(side_effect=episodes)
    monkeypatch.setattr(resources, "TmdbChain", lambda: SimpleNamespace(async_tmdb_episodes=fetch))
    monkeypatch.setattr(resources, "_SOURCE_TIMEOUT_SECONDS", source_timeout)
    monkeypatch.setattr(resources, "_CHOICE_TIMEOUT_SECONDS", choice_timeout)
    first, slow, skipped, known = await resources.search_resources(media, registry=registry)
    assert fetch.await_count == 2
    assert first.can_download and first.episode_choices == (2,)
    assert known.can_download and known.episodes == (2,)
    assert all(item.view_only and not item.can_download and not item.episode_choices for item in (slow, skipped))


@pytest.mark.asyncio
async def test_manual_choices_recheck_registration_before_projection(monkeypatch):
    """
    等待分集资料时来源被撤销，不能再读取旧实例的作者能力或向用户返回其候选。
    """
    media = _movie()
    media.type = MediaType.TV
    unknown = _video().model_copy(update={
        "media_type": "电视剧", "season": 0, "episode_choices": (2,), "match_warning": "未知集号",
    })
    registry = _registry(_source("first", unknown))

    async def revoke(**_kwargs):
        """
        在异步核验边界模拟来源停用。
        """
        registry.remove("Demo")
        return [SimpleNamespace(season_number=0, episode_number=2)]

    project = Mock(wraps=resources._project)
    monkeypatch.setattr(resources, "TmdbChain", lambda: SimpleNamespace(async_tmdb_episodes=revoke))
    monkeypatch.setattr(resources, "_project", project)
    assert not await resources.search_resources(media, registry=registry)
    project.assert_not_called()
