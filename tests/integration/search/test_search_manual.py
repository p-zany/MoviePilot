"""
Web 手动分页：后端缓存页摘要并恢复过期比较依据，页号与重试由客户端持有。
"""

import asyncio
import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from app.application.site.observation import report_site_search_outcome, report_site_search_page
from app.chain.search import manual as manual_module
from app.chain.search.facade import SearchChain
from app.chain.search.manual import SearchManualOwner, decode_source, encode_source
from app.domain.context import Context, MediaInfo, TorrentInfo
from app.schemas.types import MediaSource, MediaType


@pytest.fixture
def page_clock(monkeypatch):
    """
    使用可控时钟隔离页摘要缓存，验证失效后的上一页补取。
    """
    from app.runtime import cache as cache_module

    clock = [0.0]
    original = cache_module.MemoryTLRUCache.__init__
    def initialize(cache, *args, **kwargs):
        """
        让测试缓存的过期判断统一使用可控时钟。
        """
        original(cache, *args, **kwargs, timer=lambda: clock[0])
    monkeypatch.setattr(cache_module.MemoryTLRUCache, "__init__", initialize)
    monkeypatch.setattr(cache_module.MemoryBackend, "_region_caches", {})
    monkeypatch.setattr(manual_module, "Cache", cache_module.MemoryBackend)
    return clock


@pytest.fixture
def manual_owner(monkeypatch, page_clock):
    """
    构造离线搜索来源和保存边界，记录页请求并模拟失败。
    """
    owner = SearchChain()
    sites = [{"id": 1, "name": "A"}, {"id": 2, "name": "B"}]
    monkeypatch.setattr(owner, "_sync_indexers", lambda ids, *, media_type: [site for site in sites if not ids or site["id"] in ids])
    monkeypatch.setattr(owner, "search_plugin_torrents", lambda **_params: [])
    monkeypatch.setattr(owner, "get_search_page_size", lambda **_params: 100)
    saved = []
    monkeypatch.setattr(owner, "save_last_search_params", lambda **params: saved.append(params))
    async def save_results(contexts):
        """
        记录首次搜索的保存行为，避免写入真实缓存。
        """
        saved.append(len(contexts))
    monkeypatch.setattr(owner, "_async_save_results", save_results)
    calls = []
    failures = set()
    def request(**params):
        """
        按来源和页号构造结果，同时报告真实搜索观察字段。
        """
        site, page = params["site"]["id"], params["page"]
        calls.append((site, params["keyword"], page))
        failed = (site, page) in failures
        report_site_search_outcome(attempted=True, outcome="error" if failed else "success", error="timeout" if failed else None)
        report_site_search_page(raw_count=1, has_more=page < 2)
        return [] if failed else [TorrentInfo(site=site, description=f"{site}-{page}", title=f"Show S01E{page+1:02d}",
                                              enclosure=f"https://site.example/download?id={page}")]
    monkeypatch.setattr(owner, "search_site_torrents", request)
    return owner, calls, (failures, saved)


async def events(iterator):
    """
    消费完整事件流，供最终页结果和来源状态断言使用。
    """
    return [item async for item in iterator]


def site_facts(result):
    """
    从最终状态中提取支持独立翻页的站点来源。
    """
    return [item for item in result[-1]["sources"] if decode_source(item["source"])[0] != "plugin"]


@pytest.fixture
def blocked_site(manual_owner, monkeypatch):
    """
    阻塞首个站点，其他站点即时完成，用同步信号验证并发和取消收口。
    """
    from app.runtime import tasks as tasks_module

    owner, _, _ = manual_owner
    monkeypatch.setattr(owner, "_runtime_config", replace(owner.runtime_config, search_threadpool_size=2))
    monkeypatch.setattr(owner, "_runtime_config_provider", None)
    registry = tasks_module.TaskRegistry()
    monkeypatch.setattr(tasks_module, "_runtime_registry", registry)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = owner.search_site_torrents

    def request(**params):
        """
        让排序靠前的站点等待释放，证明快站点不受它阻塞。
        """
        if params["site"]["id"] != 1:
            return original(**params)
        started.set()
        try:
            assert release.wait(5), "测试未释放慢站点"
            return original(**params)
        finally:
            finished.set()

    monkeypatch.setattr(owner, "search_site_torrents", request)
    yield started, release, finished, registry
    release.set()


@pytest.mark.asyncio
async def test_media_search_mock_overrides_cached_instance_method(manual_owner, monkeypatch):
    """
    单例缓存了实例级原方法时，mock 仍覆盖该方法并隔离真实网络请求。
    """
    recognizer = manual_module.MediaChain()
    monkeypatch.setattr(recognizer, "async_recognize_media", recognizer.async_recognize_media)
    media = MediaInfo(media_source=MediaSource.TMDB, media_id="1", tmdb_id=1, type=MediaType.TV,
                      title="Show", original_title="Show", names=["Show"])
    recognize = AsyncMock(return_value=media)
    monkeypatch.setattr(recognizer, "async_recognize_media", recognize)
    monkeypatch.setattr(recognizer, "async_supplement_media_info", AsyncMock(return_value=media))
    owner, _, _ = manual_owner
    result = await events(SearchManualOwner.events(
        owner, params={"media_source": MediaSource.TMDB, "media_id": "1", "mtype": MediaType.TV},
    ))
    recognize.assert_awaited_once()
    assert result[-1]["type"] == "done"
    assert result[-2]["items"]


@pytest.mark.asyncio
@pytest.mark.parametrize("media_search", [False, True])
@pytest.mark.parametrize("transport", [False, True])
async def test_fast_site_preview_arrives_before_slow_site_and_final_page(
    manual_owner, blocked_site, monkeypatch, media_search, transport,
):
    """
    标题和精确搜索均先展示快站点，最终过滤前不提交来源页号。
    """
    owner, calls, (_, saved) = manual_owner
    started, release, finished, registry = blocked_site
    params = {"keyword": "Show"}
    if media_search:
        media = MediaInfo(media_source=MediaSource.TMDB, media_id="1", tmdb_id=1, type=MediaType.TV,
                          title="Show", original_title="Show", names=["Show"])
        # 单例可能保留实例级方法，必须在实际实例上 mock，不能只覆盖类方法。
        recognizer = manual_module.MediaChain()
        monkeypatch.setattr(recognizer, "async_recognize_media", AsyncMock(return_value=media))
        monkeypatch.setattr(recognizer, "async_supplement_media_info", AsyncMock(return_value=media))
        params = {"media_source": MediaSource.TMDB, "media_id": "1", "mtype": MediaType.TV}
    stream = SearchManualOwner.events(owner, params=params)
    if transport:
        from app.api.endpoints import search as search_endpoint

        monkeypatch.setattr(search_endpoint, "_SSE_APPEND_FLUSH_INTERVAL", 0.01)
        stream = search_endpoint._iter_batched_search_events(stream)
    received = []
    try:
        async with asyncio.timeout(3):
            while True:
                event = await anext(stream)
                received.append(event)
                if event.get("items"):
                    break
        assert started.is_set() and not finished.is_set()
        assert event["type"] == "append" and event["stage"] == "searching"
        assert [item["torrent_info"]["site"] for item in event["items"]] == [2]
        assert "sources" not in event
        assert not any(item["type"] in {"replace", "done"} for item in received)
        assert saved == []
        if media_search:
            assert event["items"][0]["match_status"] == "candidate"
            assert event["items"][0]["media_info_is_target"] is False
        release.set()
        received.extend(await events(stream))
    finally:
        release.set()
        await stream.aclose()
    assert sorted(calls) == [(1, "Show", 0), (2, "Show", 0)]
    assert [item["type"] for item in received[-2:]] == ["replace", "done"]
    assert len(received[-2]["items"]) == 2
    assert [item["site_name"] for item in site_facts(received)] == ["A", "B"]
    assert saved and not registry.records


@pytest.mark.asyncio
async def test_closing_preview_waits_for_inflight_workers_without_committing_page(manual_owner, blocked_site):
    """
    离开搜索流时等待在途同步请求收尾，不写最终结果和翻页状态。
    """
    owner, _, (_, saved) = manual_owner
    started, release, finished, registry = blocked_site
    stream = SearchManualOwner.events(owner, params={"keyword": "Show"})
    try:
        async with asyncio.timeout(3):
            while not (await anext(stream)).get("items"):
                pass
        assert started.is_set() and not finished.is_set()
        closing = asyncio.create_task(stream.aclose())
        await asyncio.sleep(0)
        assert not closing.done()
        release.set()
        await asyncio.wait_for(closing, timeout=3)
        assert finished.is_set() and not registry.records
        assert saved == []
    finally:
        release.set()
        await stream.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("requested,expected", [(None, None), (MediaType.UNKNOWN, None),
                                               (MediaType.TV, MediaType.TV), (MediaType.MOVIE, MediaType.MOVIE)])
async def test_title_search_keeps_unrestricted_mteam_categories_and_explicit_type(manual_owner, monkeypatch, requested, expected):
    """
    标题搜索保留馒头站点的不限分类请求，并按显式媒体类型筛选结果。
    """
    from app.modules.indexer import IndexerModule
    from app.modules.indexer.spider import mtorrent as mtorrent_module
    from app.modules.indexer.spider.mtorrent import MTorrentSpider

    owner, _, _ = manual_owner
    monkeypatch.setattr(mtorrent_module, "get_configured_system_config", lambda: None)
    spider = MTorrentSpider({"id": 1, "name": "M-Team", "domain": "https://mteam.example/", "apikey": "fake"})
    requests = []
    plugin_types = []

    class FakeRequest:
        """
        回放 M-Team 的分类与分页响应，不访问真实站点。
        """

        def __init__(self, **_params):
            """
            接受原传输层参数以保持索引器调用协议。
            """
            pass

        def post_res(self, _url=None, json=None, **_params):
            """
            用分类和页号生成可重复的离线搜索响应。
            """
            requests.append(json)
            count = 1 if json["categories"] == MTorrentSpider._movie_category else 3
            offset = (json["pageNumber"] - 1) * count
            return SimpleNamespace(status_code=200, json=lambda: {"code": 0, "data": {
                "data": [{"id": str(index), "name": f"Show S01E{index:02d}", "category": "403",
                          "size": "1024", "status": {}} for index in range(offset + 1, offset + count + 1)],
                "pageNumber": json["pageNumber"], "pageSize": 100, "totalPages": 2,
                "total": count * 2}})

    monkeypatch.setattr(mtorrent_module, "RequestUtils", FakeRequest)
    monkeypatch.setattr(owner, "_sync_indexers", lambda _ids, *, media_type: [{"id": 1, "name": "M-Team"}])
    def request(**params):
        assert params["mtype"] == expected
        error, torrents = spider.search(keyword=params["keyword"], mtype=params["mtype"], page=params["page"])
        assert not error
        report_site_search_outcome(attempted=True, outcome="success")
        return IndexerModule._IndexerModule__parse_result(params["site"], torrents, 0)
    monkeypatch.setattr(owner, "search_site_torrents", request)
    monkeypatch.setattr(owner, "search_plugin_torrents", lambda **params: plugin_types.append(params["mtype"]) or [])
    params = {"keyword": "Show"}
    if requested is not None:
        params["mtype"] = requested
    result = await events(SearchManualOwner.events(owner, params=params))
    expected_categories = ([] if expected is None else MTorrentSpider._tv_category
                           if expected == MediaType.TV else MTorrentSpider._movie_category)
    assert requests[0]["categories"] == expected_categories
    assert len(result[-2]["items"]) == (1 if expected == MediaType.MOVIE else 3)
    assert not any(source["error"] for source in result[-1]["sources"])
    assert plugin_types == [expected]
    source = result[-1]["sources"][0]
    next_page = await events(SearchManualOwner.events(owner, params={
        **params, "page": source["page"] + 1, "source": source["source"]}))
    assert [request["pageNumber"] for request in requests] == [1, 2]
    assert all(request["categories"] == expected_categories for request in requests)
    assert len(next_page[-2]["items"]) == (1 if expected == MediaType.MOVIE else 3)
    assert not any(source["error"] for source in next_page[-1]["sources"])
    assert plugin_types == [expected]


@pytest.mark.asyncio
async def test_first_request_loads_page_zero_of_every_source_and_saves_last_search(manual_owner):
    """
    首页并发请求各来源，但完成页事实仍保持来源顺序。
    """
    owner, calls, (_, saved) = manual_owner
    result = await events(SearchManualOwner.events(owner, params={"keyword": "Show"}))
    assert sorted(calls) == [(1, "Show", 0), (2, "Show", 0)]
    sources = site_facts(result)
    assert [(item["site_name"], item["page"], item["can_continue"], item["error"]) for item in sources] == [
        ("A", 0, True, None), ("B", 0, True, None)]
    assert decode_source(sources[0]["source"])[:2] == ("1", "Show")
    assert set(sources[0]) == {"source", "site_name", "page", "can_continue", "error"}
    plugin = next(item for item in result[-1]["sources"] if decode_source(item["source"])[0] == "plugin")
    assert not plugin["can_continue"]
    assert len(result[-2]["items"]) == 2
    assert saved


@pytest.mark.asyncio
async def test_continuation_restores_previous_page_and_keeps_last_search(manual_owner):
    """
    继续搜索恢复前页状态，保持上次实际搜索条件。
    """
    owner, calls, (_, saved) = manual_owner
    result = await events(SearchManualOwner.events(owner, params={
        "keyword": "Show", "page": 1, "source": encode_source("2", "Show")}))
    assert calls == [(2, "Show", 0), (2, "Show", 1)]
    assert [item["torrent_info"]["description"] for item in result[-2]["items"]] == ["2-1"]
    assert [(item["page"], item["can_continue"]) for item in result[-1]["sources"]] == [(1, True)]
    # 续页不能把上次搜索缓存覆盖为单站单页。
    assert saved == []


@pytest.mark.asyncio
@pytest.mark.parametrize("pageable", [True, False])
async def test_failed_source_keeps_its_page_for_retry_without_hiding_other_sources(manual_owner, monkeypatch, pageable):
    """
    来源失败不影响其他来源，重试只请求原失败页。
    """
    owner, calls, (failures, _) = manual_owner
    monkeypatch.setattr(owner, "get_search_page_size", lambda **_params: 100 if pageable else None)
    failures.add((1, 0))
    result = await events(SearchManualOwner.events(owner, params={"keyword": "Show"}))
    first, second = site_facts(result)
    assert (first["error"], first["page"], first["can_continue"]) == ("timeout", 0, True)
    assert (second["error"], second["page"], second["can_continue"]) == (None, 0, pageable)
    assert sorted(calls) == [(1, "Show", 0), (2, "Show", 0)]
    failures.clear()
    retried = await events(SearchManualOwner.events(owner, params={
        "keyword": "Show", "page": first["page"], "source": first["source"]}))
    assert sorted(calls) == [(1, "Show", 0), (1, "Show", 0), (2, "Show", 0)]
    assert (site_facts(retried)[0]["error"], site_facts(retried)[0]["can_continue"]) == (None, pageable)


@pytest.mark.asyncio
async def test_alias_fallback_only_on_first_page_and_source_keeps_actual_keyword(manual_owner, monkeypatch):
    """
    别名回退仅发生在首页，后续分页使用最终命中的关键词。
    """
    owner, calls, (failures, _) = manual_owner
    monkeypatch.setattr(owner, "_prepare_params", lambda **_params: (None, ["AliasA", "AliasB"]))
    failures.update({(1, 0), (2, 0)})
    await events(SearchManualOwner.events(owner, params={"keyword": "Show"}))
    assert [call[1] for call in calls] == ["AliasA", "AliasA", "AliasB", "AliasB"]
    calls.clear()
    await events(SearchManualOwner.events(owner, params={
        "keyword": "Show", "page": 3, "source": encode_source("1", "AliasB")}))
    assert calls == [(1, "AliasB", 2), (1, "AliasB", 3)]


@pytest.mark.asyncio
async def test_zero_display_rows_still_have_more(manual_owner, monkeypatch):
    """
    标题预览和最终结果都为空时，原始页事实仍允许继续加载。
    """
    from app.chain.search.manual import _ManualPage

    owner, _, _ = manual_owner
    # 过滤规则把本页结果全部过滤掉：显示为空，但站点仍有后续页。
    monkeypatch.setattr(_ManualPage, "results", lambda _self, _torrents=None: [])
    result = await events(SearchManualOwner.events(owner, params={"keyword": "Show", "sites": [1]}))
    assert result[-2]["items"] == []
    assert all(not item["items"] for item in result if item["type"] == "append")
    assert all(item["can_continue"] for item in site_facts(result))


@pytest.mark.asyncio
async def test_empty_raw_page_has_no_more(manual_owner, monkeypatch):
    """
    原始页面为空时标记该来源不能继续分页。
    """
    owner, _, _ = manual_owner
    def request(**_params):
        report_site_search_outcome(attempted=True, outcome="success")
        report_site_search_page(raw_count=0)
        return []
    monkeypatch.setattr(owner, "search_site_torrents", request)
    result = await events(SearchManualOwner.events(owner, params={
        "keyword": "Show", "page": 4, "source": encode_source("1", "Show")}))
    assert [(item["page"], item["can_continue"]) for item in result[-1]["sources"]] == [(4, False)]


@pytest.mark.asyncio
async def test_unidentifiable_resource_does_not_fail_the_page(manual_owner, monkeypatch):
    """
    单个资源无法识别不应使整页被标记为失败。
    """
    owner, _, _ = manual_owner
    def request(**params):
        report_site_search_outcome(attempted=True, outcome="success")
        report_site_search_page(raw_count=2, has_more=True)
        return [TorrentInfo(site=params["site"]["id"], description="x", title=""),
                TorrentInfo(site=params["site"]["id"], description="y", title="Show S01E01")]
    monkeypatch.setattr(owner, "search_site_torrents", request)
    result = await events(SearchManualOwner.events(owner, params={"keyword": "Show", "sites": [1]}))
    assert result[-1]["sources"][0]["error"] is None


@pytest.mark.asyncio
async def test_site_without_pagination_has_only_the_first_page(manual_owner, monkeypatch):
    """
    不支持分页的站点只请求首页，后续继续请求不访问站点。
    """
    owner, calls, _ = manual_owner
    monkeypatch.setattr(owner, "get_search_page_size", lambda **_params: None)
    first = await events(SearchManualOwner.events(owner, params={"keyword": "Show", "sites": [1]}))
    assert not site_facts(first)[0]["can_continue"]
    calls.clear()
    later = await events(SearchManualOwner.events(owner, params={
        "keyword": "Show", "page": 1, "source": encode_source("1", "Show")}))
    assert calls == []
    assert not later[-1]["sources"][0]["can_continue"]


@pytest.mark.asyncio
@pytest.mark.parametrize("filter_all", [False, True])
async def test_raw_page_signature_stops_only_the_identical_adjacent_page(manual_owner, monkeypatch, filter_all):
    """
    原始页摘要独立于展示过滤，仅相邻页完全重复时结束来源。
    """
    from app.chain.search.manual import _ManualPage

    owner, calls, _ = manual_owner
    def request(**params):
        page = params["page"]
        calls.append(page)
        numbers = [1, 2] if page == 0 else [1, 3]
        report_site_search_outcome(attempted=True, outcome="success")
        # 站点不给总页数：不能为了确定还有没有结果而预取后页。
        report_site_search_page(raw_count=len(numbers))
        return [TorrentInfo(site=1, site_name="A", title=f"Show S01E{number:02d}", description=str(number))
                for number in numbers]
    monkeypatch.setattr(owner, "search_site_torrents", request)
    if filter_all:
        monkeypatch.setattr(_ManualPage, "results", lambda _self, _torrents=None: [])
    first = await events(SearchManualOwner.events(owner, params={"keyword": "Show", "sites": [1]}))
    first_source = site_facts(first)[0]
    assert calls == [0]
    assert first_source["can_continue"]
    second = await events(SearchManualOwner.events(owner, params={
        "keyword": "Show", "page": 1, "source": first_source["source"]}))
    second_source = site_facts(second)[0]
    assert calls == [0, 1]
    assert second_source["can_continue"]
    assert len(second[-2]["items"]) == (0 if filter_all else 2)
    repeated = await events(SearchManualOwner.events(owner, params={
        "keyword": "Show", "page": 2, "source": second_source["source"]}))
    assert calls == [0, 1, 2]
    assert repeated[-2]["items"] == []
    assert not site_facts(repeated)[0]["can_continue"]


@pytest.mark.asyncio
async def test_pages_beyond_the_cap_are_not_requested(manual_owner):
    """
    手动分页只能请求第 0–19 页，到第 20 页不发请求，第 19 页后不可继续。
    """
    owner, calls, _ = manual_owner
    result = await events(SearchManualOwner.events(owner, params={
        "keyword": "Show", "page": 20, "source": encode_source("1", "Show")}))
    assert calls == []
    assert not result[-1]["sources"][0]["can_continue"]
    last = await events(SearchManualOwner.events(owner, params={
        "keyword": "Show", "page": 19, "source": encode_source("1", "Show")}))
    assert calls == [(1, "Show", 18), (1, "Show", 19)]
    assert not last[-1]["sources"][0]["can_continue"]


@pytest.mark.asyncio
async def test_invalid_source_is_rejected(manual_owner):
    """
    来源标识无效时返回明确错误，不发起搜索请求。
    """
    owner, calls, _ = manual_owner
    result = await events(SearchManualOwner.events(owner, params={"keyword": "Show", "page": 1, "source": "bad!"}))
    assert result == [{"type": "error", "message": "搜索来源无效，请重新搜索"}]
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("season,episode,expected", [
    (None, None, [0, 1, 2]), (0, None, [0]), (1, None, [1]), (2, None, [2]), (0, 1, [0]), (1, 2, []),
])
async def test_media_page_keeps_original_season_filter(manual_owner, monkeypatch, season, episode, expected):
    """
    手动精确搜索复用原季集范围，过滤后的条数不改变原始页事实。
    """
    from unittest.mock import AsyncMock

    from app.domain.context import MediaInfo
    from app.schemas.types import MediaSource

    owner, _, _ = manual_owner
    media = MediaInfo(media_source=MediaSource.TMDB, media_id="1", tmdb_id=1, type=MediaType.TV,
                      title="Example Show", original_title="Example Show", names=["Example Show"])
    # 与预览测试使用同一实例边界，确保精确搜索不会访问真实 TMDB。
    recognizer = manual_module.MediaChain()
    monkeypatch.setattr(recognizer, "async_recognize_media", AsyncMock(return_value=media))
    monkeypatch.setattr(recognizer, "async_supplement_media_info", AsyncMock(return_value=media))
    def request(**_params):
        report_site_search_outcome(attempted=True, outcome="success")
        report_site_search_page(raw_count=3, has_more=True)
        return [TorrentInfo(site=1, site_name="A", title=f"Example Show S0{number}E01",
                            description=f"season {number}", enclosure=f"https://site.example/download?id={number}")
                for number in range(3)]
    monkeypatch.setattr(owner, "search_site_torrents", request)
    params = {"media_source": MediaSource.TMDB, "media_id": "1", "mtype": MediaType.TV, "sites": [1],
              "season": season, "episode": episode}
    result = await events(SearchManualOwner.events(owner, params=params))
    assert sorted(item["meta_info"]["begin_season"] for item in result[-2]["items"]) == expected
    assert site_facts(result)[0]["can_continue"]


@pytest.mark.asyncio
@pytest.mark.parametrize("elapsed,expected", [(36 * 3600 - 1, [3]), (36 * 3600 + 1, [2, 3])])
async def test_previous_page_cache_expires_after_thirty_six_hours(manual_owner, page_clock, elapsed, expected):
    """
    前页缓存超过三十六小时后，继续搜索前需恢复前页状态。
    """
    owner, calls, (_, saved) = manual_owner
    source = encode_source("1", "Show")
    await events(SearchManualOwner.events(owner, params={"keyword": "Show", "page": 2, "source": source}))
    calls.clear()
    page_clock[0] += elapsed
    result = await events(SearchManualOwner.events(owner, params={"keyword": "Show", "page": 3, "source": source}))
    assert [page for _site, _keyword, page in calls] == expected
    assert [item["torrent_info"]["description"] for item in result[-2]["items"]] == ["1-3"]
    assert result[-1]["sources"][0]["page"] == 3
    assert "signature" not in result[-1]["sources"][0]
    assert saved == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_page,retried_pages", [(2, [2, 3]), (3, [3])])
async def test_expired_page_recovery_keeps_target_on_timeout(manual_owner, failed_page, retried_pages):
    """
    过期前页恢复超时时保留目标页，允许后续重试。
    """
    owner, calls, (failures, _) = manual_owner
    source = encode_source("1", "Show")
    failures.add((1, failed_page))
    failed = await events(SearchManualOwner.events(owner, params={"keyword": "Show", "page": 3, "source": source}))
    assert [page for _site, _keyword, page in calls] == ([2] if failed_page == 2 else [2, 3])
    assert failed[-2]["items"] == []
    assert failed[-1]["sources"][0] == {
        "source": source, "site_name": "A", "page": 3, "can_continue": True, "error": "timeout"}
    failures.clear()
    calls.clear()
    retried = await events(SearchManualOwner.events(owner, params={"keyword": "Show", "page": 3, "source": source}))
    assert [page for _site, _keyword, page in calls] == retried_pages
    assert [item["torrent_info"]["description"] for item in retried[-2]["items"]] == ["1-3"]


@pytest.mark.asyncio
async def test_refreshed_previous_page_drives_duplicate_detection(manual_owner, monkeypatch, page_clock):
    """
    继续搜索以刷新后的前页内容判定重复页面。
    """
    owner, calls, _ = manual_owner
    source = encode_source("1", "Show")
    await events(SearchManualOwner.events(owner, params={"keyword": "Show", "page": 2, "source": source}))
    page_clock[0] += 36 * 3600 + 1
    calls.clear()
    def request(**params):
        calls.append(params["page"])
        report_site_search_outcome(attempted=True, outcome="success")
        report_site_search_page(raw_count=1)
        return [TorrentInfo(site=1, site_name="A", title="Show S01E09", description="fresh-last-page")]
    monkeypatch.setattr(owner, "search_site_torrents", request)
    result = await events(SearchManualOwner.events(owner, params={"keyword": "Show", "page": 3, "source": source}))
    assert calls == [2, 3]
    assert result[-2]["items"] == []
    assert not result[-1]["sources"][0]["can_continue"]


@pytest.mark.asyncio
async def test_same_page_retry_compares_with_previous_page_not_itself(manual_owner):
    """
    同页重试与真正的前页比较，不能误判为重复末页。
    """
    owner, calls, _ = manual_owner
    first = await events(SearchManualOwner.events(owner, params={"keyword": "Show", "sites": [1]}))
    source = site_facts(first)[0]["source"]
    params = {"keyword": "Show", "page": 1, "source": source}
    second = await events(SearchManualOwner.events(owner, params=params))
    retried = await events(SearchManualOwner.events(owner, params=params))
    assert [page for _site, _keyword, page in calls] == [0, 1, 1]
    assert retried[-2]["items"] == second[-2]["items"]
    assert len(retried[-2]["items"]) == 1
    assert site_facts(retried)[0]["can_continue"]


@pytest.mark.asyncio
async def test_search_rounds_do_not_share_previous_page(manual_owner, monkeypatch):
    """
    独立搜索轮次不共享前页缓存，避免跨轮误判重复。
    """
    owner, _, _ = manual_owner
    first_pages = iter(["A", "B"])
    def request(**params):
        description = next(first_pages) if params["page"] == 0 else "B"
        report_site_search_outcome(attempted=True, outcome="success")
        report_site_search_page(raw_count=1)
        return [TorrentInfo(site=1, site_name="A", title="Show S01E01", description=description)]
    monkeypatch.setattr(owner, "search_site_torrents", request)
    params = {"keyword": "Show", "sites": [1]}
    first = await events(SearchManualOwner.events(owner, params=params))
    other = await events(SearchManualOwner.events(owner, params=params))
    first_source, other_source = site_facts(first)[0]["source"], site_facts(other)[0]["source"]
    assert first_source != other_source
    continued = await events(SearchManualOwner.events(owner, params={**params, "page": 1, "source": first_source}))
    repeated = await events(SearchManualOwner.events(owner, params={**params, "page": 1, "source": other_source}))
    assert len(continued[-2]["items"]) == 1 and site_facts(continued)[0]["can_continue"]
    assert repeated[-2]["items"] == [] and not site_facts(repeated)[0]["can_continue"]


@pytest.mark.asyncio
async def test_recovery_requests_both_pages_through_existing_site_interval(manual_owner, monkeypatch, page_clock):
    """
    恢复前页与目标页通过真实索引模块共用站点间隔，编排层不能重复计费。
    """
    import app.application.site.throttle as site_throttle
    import app.modules.indexer as indexer_module
    import app.runtime.rate as rate
    from app.modules.indexer import IndexerModule

    owner, calls, _ = manual_owner
    original_request = owner.search_site_torrents
    module = object.__new__(IndexerModule)
    monkeypatch.setattr(IndexerModule, "_IndexerModule__search_check", staticmethod(lambda *_args: True))
    monkeypatch.setattr(indexer_module, "get_configured_site_health_service", Mock())

    def spider_request(indexer, search_word=None, mtype=None, cat=None, page=0):
        """
        仅替换爬虫传输边界，保留索引请求准入、流控、观察与结果投影。
        """
        del cat
        items = original_request(site=indexer, keyword=search_word, mtype=mtype, page=page)
        return False, [{"title": item.title, "description": item.description, "enclosure": item.enclosure}
                       for item in items], None

    monkeypatch.setattr(IndexerModule, "_IndexerModule__spider_search", staticmethod(spider_request))
    monkeypatch.setattr(owner, "search_site_torrents", module.search_torrents)
    monkeypatch.setattr(site_throttle, "_site_requests", rate.RequestRateLimiter())
    monkeypatch.setattr(owner, "_sync_indexers", lambda _ids, *, media_type: [{"id": 1, "name": "A", "limit_seconds": 10}])
    waits = []
    def sleep(delay):
        """
        推进分页搜索使用的虚拟时钟。
        """
        waits.append(delay)
        page_clock[0] += delay
    clock = SimpleNamespace(monotonic=lambda: page_clock[0], sleep=sleep)
    monkeypatch.setattr(site_throttle, "time", clock)
    monkeypatch.setattr(rate, "time", clock)
    result = await events(SearchManualOwner.events(owner, params={
        "keyword": "Show", "page": 3, "source": encode_source("1", "Show")}))
    assert [page for _site, _keyword, page in calls] == [2, 3]
    assert waits == [10]
    assert [item["torrent_info"]["description"] for item in result[-2]["items"]] == ["1-3"]


@pytest.mark.asyncio
async def test_diagnostics_distinguishes_empty_error_and_cooldown_without_secrets(manual_owner, monkeypatch):
    """
    页诊断只包含实际调度来源，保留空结果、请求失败与未发请求冷却的区别。
    """
    owner, _, _ = manual_owner

    def request(**params):
        """
        模拟含敏感地址的失败与未发请求的冷却，不访问外部站点。
        """
        first = params["site"]["id"] == 1
        report_site_search_outcome(
            attempted=first, outcome="error" if first else "deferred",
            error="https://secret.example/download?passkey=private&token=private",
        )
        return []

    monkeypatch.setattr(owner, "search_site_torrents", request)
    result = await events(SearchManualOwner.events(owner, params={"keyword": "Show"}))
    diagnostics = result[-1]["diagnostics"]
    sites = {site["site_id"]: site for site in diagnostics["searched_sites"]}
    assert sites[1]["outcome"] == "error" and sites[1]["attempted"] is True
    assert sites[2]["outcome"] == "cooldown" and sites[2]["attempted"] is False
    assert sites[None]["outcome"] == "empty"
    assert diagnostics["scope"] == "page"
    assert diagnostics["stage_counts"] == {"candidates": 0, "retained": 0}
    assert diagnostics["rejection_reasons"] == []
    assert {warning["code"] for warning in diagnostics["warnings"]} == {"provider_error", "provider_cooldown"}
    assert not any(value in str(diagnostics) for value in ("secret.example", "passkey", "token=", "private"))


@pytest.mark.asyncio
async def test_diagnostics_keeps_rule_skip_separate_from_resource_rejection(manual_owner, monkeypatch):
    """
    只适用外语电影的规则不会把动画电影资源伪报为被规则拒绝。
    """
    from app.application import rules as rule_module
    from app.schemas.rule import FilterRuleGroup

    owner, _, _ = manual_owner
    rule = FilterRuleGroup(name="中文字幕", media_type="电影", category="外语电影", rule_string="1080P")
    monkeypatch.setattr(rule_module.RuleHelper, "get_rule_groups", lambda _self: [rule])
    monkeypatch.setattr(manual_module, "get_configured_system_config", lambda: SimpleNamespace(get=lambda _key: ["中文字幕"]))
    media = MediaInfo(media_source=MediaSource.TMDB, media_id="1", tmdb_id=1, type=MediaType.MOVIE,
                      title="Show", original_title="Show", names=["Show"], category="动画电影")
    recognizer = manual_module.MediaChain()
    monkeypatch.setattr(recognizer, "async_recognize_media", AsyncMock(return_value=media))
    monkeypatch.setattr(recognizer, "async_supplement_media_info", AsyncMock(return_value=media))
    # 过滤模块没有适用组时保留全部输入，诊断不能改变这一既有合同。
    monkeypatch.setattr(owner, "filter_torrents", lambda **params: params["torrent_list"])
    result = await events(SearchManualOwner.events(owner, params={"media_source": MediaSource.TMDB, "media_id": "1"}))
    diagnostics = result[-1]["diagnostics"]
    assert diagnostics["rule_groups"] == [{
        "name": "中文字幕", "status": "skipped", "reason": "rule_group_not_applicable",
        "media_type": "电影", "categories": ["外语电影"],
    }]
    assert {warning["code"] for warning in diagnostics["warnings"]} == {"rule_group_not_applicable"}
    assert all(reason["code"] != "filter_rules" for reason in diagnostics["rejection_reasons"])


@pytest.mark.asyncio
async def test_page_diagnostics_and_context_bind_to_current_user_and_search(manual_owner, monkeypatch):
    """
    首页按认证用户一次发布完整快照，续页沿用搜索编号但不覆盖首页结果。
    """
    owner, _, _ = manual_owner
    save_context = AsyncMock()
    monkeypatch.setattr(owner, "async_save_search_context", save_context)
    first = await events(SearchManualOwner.events(owner, params={"keyword": "Show", "user_id": 31, "sites": [1]}))
    user_id, snapshot = save_context.await_args.args
    assert user_id == 31
    assert snapshot.params["keyword"] == "Show"
    assert len(snapshot.results) == snapshot.diagnostics.stage_counts.retained == 1
    assert snapshot.diagnostics.search_id == first[-1]["diagnostics"]["search_id"]
    assert {site["site_id"] for site in first[-1]["diagnostics"]["searched_sites"]} == {1, None}
    source = site_facts(first)[0]["source"]
    next_page = await events(SearchManualOwner.events(owner, params={
        "keyword": "Show", "user_id": 31, "page": 1, "source": source,
    }))
    assert next_page[-1]["diagnostics"]["search_id"] == first[-1]["diagnostics"]["search_id"]
    assert [site["site_id"] for site in next_page[-1]["diagnostics"]["searched_sites"]] == [1]
    assert save_context.await_count == 1
    other = await events(SearchManualOwner.events(owner, params={"keyword": "Other", "user_id": 32, "sites": [2]}))
    assert other[-1]["diagnostics"]["search_id"] != first[-1]["diagnostics"]["search_id"]
    assert save_context.await_args.args[0] == 32


@pytest.mark.asyncio
async def test_cancelled_page_never_publishes_diagnostics_snapshot(manual_owner, blocked_site, monkeypatch):
    """
    关闭预览等待工作线程结束，但不发布当前用户的完成快照。
    """
    owner, _, _ = manual_owner
    _, release, _, _ = blocked_site
    save_context = AsyncMock()
    monkeypatch.setattr(owner, "async_save_search_context", save_context)
    stream = SearchManualOwner.events(owner, params={"keyword": "Show", "user_id": 31})
    try:
        while not (await anext(stream)).get("items"):
            pass
        release.set()
        await stream.aclose()
    finally:
        release.set()
        await stream.aclose()
    save_context.assert_not_awaited()


@pytest.fixture
def resource_search(manual_owner, monkeypatch):
    """
    将真实资源注册表注入隔离搜索链，同一来源返回两个独立版本和一个重复候选。
    """
    from app.domain.resources import Resource, ResourceCapabilities, ResourceType
    from app.runtime.extensions.plugin.resources import ResourceRegistry

    async def search(request):
        """
        保留宿主传递的完整身份和季号，禁止用展示标题作为版本键。
        """
        return [
            Resource(
                type_id="video.clip", source_id="sample.source", resource_id=key, title="Show",
                page_url=f"https://video.example.org/watch?id={key}",
                thumbnail_url=f"https://cdn.example.org/{key}.jpg" if key == "first" else None,
                media_source=request.media_source, media_id=request.media_id, media_type=request.media_type,
                season=request.season, episodes=request.episodes or ((1, 2) if request.season is not None else ()),
                match_warning="季号待核对" if request.episodes and key == "first" else None,
                author_name="频道", author_id=key, can_expand=True, source_order=2 if key == "first" else 3,
            )
            for key in ("first", "second", "first")
        ]

    registry = ResourceRegistry()
    source = SimpleNamespace(
        source_id="sample.source", source_name="公开资料库", type_ids=("video.clip",),
        search=AsyncMock(side_effect=search), search_author=AsyncMock(return_value=[]),
        search_playlist=AsyncMock(return_value=[]),
    )
    registry.replace("Sample", ResourceCapabilities(
        types=(ResourceType(type_id="video.clip", name="视频"),), sources=(source,),
    ))
    owner, _, _ = manual_owner
    monkeypatch.setattr(owner, "pluginmanager", SimpleNamespace(resource_registry=registry))
    # 撤下手动页测试的记数替身，验证真实的共享缓存与按用户快照分流。
    monkeypatch.delattr(owner, "_async_save_results")
    cache = {owner._RESULT_CACHE_KEY: [Context(torrent_info=TorrentInfo(title="旧结果"))]}

    async def save_cache(value, key):
        """
        仅在用例内模拟跨 JSON 序列化的缓存存储。
        """
        cache[key] = value

    async def load_cache(key):
        """
        按用户上下文缓存键取回模拟值。
        """
        return cache.get(key)

    monkeypatch.setattr(owner, "async_save_cache", save_cache)
    monkeypatch.setattr(owner, "async_load_cache", load_cache)
    return owner, source.search


@pytest.mark.asyncio
async def test_mixed_page_preserves_pt_order_and_keeps_resource_versions(resource_search, monkeypatch):
    """
    站点结果保留原下载信息；插件只返回候选，续页和显式站点请求不重新调用来源。
    """
    owner, search = resource_search
    save = AsyncMock()
    monkeypatch.setattr(owner, "async_save_search_context", save)
    result = await events(owner.search_page_events(params={"keyword": "Show", "user_id": 12}))
    page, done = result[-2:]
    assert page["type"] == "replace" and done["type"] == "done"
    assert page["total_items"] == page["candidate_items"] == 4
    assert done["diagnostics"]["stage_counts"] == {"candidates": 4, "retained": 4}
    plugin = next(site for site in done["diagnostics"]["searched_sites"] if site["site_id"] is None)
    assert plugin["outcome"] == "success" and plugin["raw_count"] == 2
    pt, clips = page["items"][:2], page["items"][2:]
    assert [item["torrent_info"]["site"] for item in pt] == [1, 2]
    assert all(item["resource"]["type_id"] == "bt.torrent" and item["torrent_info"]["enclosure"] for item in pt)
    assert [item["resource"]["resource_id"] for item in clips] == ["first", "second"]
    assert all(item["torrent_info"] is None and item["media_info"] is None for item in clips)
    user, snapshot = save.await_args.args
    assert user == 12 and snapshot.results[-1].resource.resource_id == "second"
    assert [item.to_dict() for item in await owner.async_last_search_results()] == pt
    assert search.await_args.args[0].media_id is None
    for extra in ({"sites": [1]}, {"page": 1}, {"source": site_facts(result)[0]["source"], "page": 0}):
        filtered = await events(owner.search_page_events(params={"keyword": "Show", **extra}))
        assert all(item["torrent_info"] for item in filtered[-2]["items"])
    search.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["page", "list", "stream"])
@pytest.mark.parametrize("episode", [None, 2])
async def test_exact_resource_only_result_round_trips_special_season(resource_search, monkeypatch, mode, episode):
    """
    三种精确搜索都传递特别篇身份，纯在线结果经用户 JSON 快照还原后保留非空集号。
    """
    from app.api.endpoints import search as endpoint
    from app.schemas.search import SearchLastContextData
    from app.schemas.token import TokenPayload

    owner, search = resource_search
    media = MediaInfo(media_source=MediaSource.TMDB, media_id="7", tmdb_id=7,
                      type=MediaType.TV, title="Show", names=["Show"])
    recognizer = manual_module.MediaChain()
    monkeypatch.setattr(recognizer, "async_recognize_media", AsyncMock(return_value=media))
    monkeypatch.setattr(recognizer, "async_supplement_media_info", AsyncMock(return_value=media))
    monkeypatch.setattr(owner, "_sync_indexers", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(owner, "_SearchChain__async_search_all_sites", AsyncMock(return_value=[]))
    monkeypatch.setattr(owner, "_SearchChain__async_search_all_sites_stream", _empty_search_batches)
    monkeypatch.setattr(owner, "async_save_last_search_params", AsyncMock())
    monkeypatch.setattr(owner, "cancel_ai_recommend", Mock())
    monkeypatch.setattr(endpoint, "SearchChain", lambda: owner)
    params = {"media_source": MediaSource.TMDB, "media_id": "7", "mtype": "tv", "season": "0",
              "episode": episode, "_": TokenPayload(sub=17)}
    if mode in {"page", "stream"}:
        async def stream_events(_request, source):
            """
            直接消费源事件，保留本次发布的完整上下文，隔离网络传输分包。
            """
            async for event in source:
                yield event

        monkeypatch.setattr(endpoint, "_stream_search_events", stream_events)
        response = await endpoint.search_by_id_stream(request=None, manual_paging=mode == "page", **params)
        result = await events(response.body_iterator)
        items = result[-2]["items"]
        if mode == "page":
            assert result[-1]["diagnostics"]["stage_counts"] == {"candidates": 2, "retained": 2}
        else:
            assert result[-1]["items"] == items
            assert result[-1]["candidate_items"] == result[-1]["total_items"] == 2
    else:
        response = await endpoint.search_by_id(**params)
        assert response.success
        items = response.data
    assert [item["resource"]["resource_id"] for item in items] == ["first", "second"]
    assert all(item["torrent_info"] is None and item["media_info"]["media_id"] == "7" for item in items)
    search.assert_awaited_once()
    request = search.await_args.args[0]
    assert (request.media_id, request.season) == ("7", 0)
    expected = (2,) if episode else (1, 2)
    assert request.episodes == ((2,) if episode else ())
    assert items[0]["resource"]["episodes"] == list(expected)
    assert items[0]["resource"].get("match_warning") == ("季号待核对" if episode else None)
    assert "match_warning" not in items[1]["resource"]
    if mode != "page":
        assert owner.async_save_last_search_params.await_args.kwargs.get("episode") == episode
    assert await owner.async_last_search_results() == []
    restored = (await endpoint.search_latest_context(TokenPayload(sub=17))).data
    assert isinstance(restored, SearchLastContextData)
    assert restored.params["episode"] == ("2" if episode else "")
    assert restored.results[0].resource.episodes == expected
    assert restored.results[0].resource.season == 0
    for item, cached in zip(items, restored.results, strict=True):
        resource = item["resource"]
        assert resource == cached.resource.model_dump(mode="json")
        assert resource["source_name"] == "公开资料库"
        assert resource["page_url"] == f"https://video.example.org/watch?id={resource['resource_id']}"
    assert items[0]["resource"]["thumbnail_url"] == "https://cdn.example.org/first.jpg"
    assert "thumbnail_url" not in items[1]["resource"]
    assert not (await endpoint.search_latest_context(TokenPayload(sub=18))).data.results
    source = owner.pluginmanager.resource_registry.source_snapshot()[0].source
    anchor = _anchor(restored.results[0].resource)
    assert await owner.search_resource_author(18, anchor) is None
    assert await owner.search_resource_author(17, anchor) == []
    expanded_request, author = source.search_author.await_args.args
    assert author == "first" and expanded_request == request
    assert await owner.search_resource_author(17, anchor) is None
    source.search_author.assert_awaited_once()


async def _empty_search_batches(**_params):
    """
    模拟所有站点均无种子的渐进搜索结果。
    """
    yield {"type": "append", "items": []}


@pytest.mark.asyncio
async def test_title_only_source_is_published_and_respects_search_scope(resource_search, monkeypatch):
    """
    无种子结果时仍返回标题命中，站点浏览、音乐、指定站点及后续页不调用扩展来源。
    """
    owner, search = resource_search
    monkeypatch.setattr(owner, "_SearchChain__async_search_all_sites", AsyncMock(return_value=[]))
    monkeypatch.setattr(owner, "_SearchChain__async_search_all_sites_stream", _empty_search_batches)
    monkeypatch.setattr(owner, "async_save_last_search_params", AsyncMock())
    monkeypatch.setattr(owner, "cancel_ai_recommend", Mock())
    result = await owner.async_search_by_title("Show", cache_local=True)
    assert await owner.async_last_search_results() == []
    stream = await events(owner.async_search_by_title_stream("Show", cache_local=True))
    assert [item.resource.resource_id for item in result] == ["first", "second"]
    assert stream[-1]["items"] == stream[-2]["items"] == [item.to_dict() for item in result]
    assert stream[-1]["candidate_items"] == stream[-1]["total_items"] == 2
    assert await owner.async_last_search_results() == []
    assert await owner.async_search_by_title("Show", sites=[1]) == []
    assert await owner.async_search_by_title("Show", page=1) == []
    assert await owner.async_search_by_title("") == []
    assert await owner.async_search_by_title("Show", mtype=MediaType.MUSIC) == []
    assert search.await_count == 2


@pytest.mark.asyncio
async def test_mixed_title_stream_publishes_same_identities_in_append_and_done(resource_search, monkeypatch):
    """
    关键词流没有替换事件，逐批追加的种子必须从首批起就带上最终的统一资源身份。
    """
    owner, search = resource_search

    async def site_batches(**_params):
        """
        分两批返回站点结果，模拟客户端逐批构造资源列表。
        """
        for site in (1, 2):
            yield {"items": [TorrentInfo(site=site, title="Show", site_name=f"PT {site}")]}

    monkeypatch.setattr(owner, "_SearchChain__async_search_all_sites_stream", site_batches)
    stream = owner.async_search_by_title_stream("Show", rule_groups=[])
    first = await anext(stream)
    search.assert_not_awaited()
    remaining = await events(stream)
    appended = [item for event in [first, *remaining[:-1]] for item in event["items"]]
    assert remaining[-1]["type"] == "done"
    assert [item["resource"]["source_id"] for item in appended] == [
        "builtin.bt", "builtin.bt", "sample.source", "sample.source",
    ]
    assert appended == remaining[-1]["items"]
    search.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("error, codes", [
    (None, set()), (TimeoutError("private"), {"provider_timeout"}),
    (RuntimeError("private"), {"provider_error"}),
])
async def test_resource_page_distinguishes_empty_from_failure(resource_search, monkeypatch, error, codes):
    """
    插件未返回可用候选时区分正常空结果、超时和失败，不能泄露异常内容。
    """
    owner, search = resource_search
    monkeypatch.setattr(owner, "_sync_indexers", lambda *_args, **_kwargs: [])
    search.side_effect = error
    search.return_value = []
    page = await events(owner.search_page_events(params={"keyword": "Show", "user_id": 17}))
    diagnostics = page[-1]["diagnostics"]
    plugin, = diagnostics["searched_sites"]
    assert plugin["site_id"] is None and plugin["attempted"] and plugin["raw_count"] == 0
    assert plugin["outcome"] == ("error" if error else "empty")
    assert {warning["code"] for warning in diagnostics["warnings"]} == codes
    assert "private" not in str(diagnostics)
    assert (await owner.async_last_search_context(17)).diagnostics.model_dump(mode="json") == diagnostics


def _anchor(item):
    """
    模拟浏览器只回传作者展开所需的九项身份。
    """
    from app.schemas.search import SearchAuthorRequest

    return SearchAuthorRequest.model_validate(item.model_dump(include=set(SearchAuthorRequest.model_fields)))


@pytest_asyncio.fixture
async def author_search(resource_search):
    """
    在当前用户缓存两位同名作者和跨作者的播放列表。第一位的候选仅供查看。
    """
    from app.domain.resources import Resource, ResourcePlaylist
    from app.schemas.search import SearchLastContextData

    owner, _ = resource_search
    registration = owner.pluginmanager.resource_registry.source_snapshot()[0]
    origin = Resource(
        type_id="video.clip", source_id="sample.source", resource_id="one", title="原始视频",
        media_source="themoviedb", media_id="7", media_type="电视剧", season=0, episodes=(2,),
        author_id="a", author_name="同名作者", can_expand=True, source_order=1,
        season_episode_numbers=(2, 5), library_episodes=(5,),
        registration_id=registration.registration_id, view_only=True,
        playlists=(ResourcePlaylist(id="both", title="跨作者列表", can_expand=True),),
    )
    other = origin.model_copy(update={"resource_id": "two", "author_id": "b", "source_order": 4})
    context = SearchLastContextData.model_validate({
        "params": {"type": "电视剧", "media_source": "themoviedb", "media_id": "7", "result_type": "torrent",
                   "season": "0", "episode": "2"},
        "results": [
            {"resource": item.model_dump(mode="json"), "resource_source": "search", "media_info_is_target": True,
             "media_info": {"title": "剧名", "media_source": "themoviedb", "type": "电视剧", "media_id": "7"}}
            for item in (origin, other)
        ],
    })
    await owner.async_save_search_context(17, context)
    return owner, registration.source.search_author, origin, context


@pytest.mark.asyncio
async def test_subscription_group_requires_whole_season_personal_registered_anchor(author_search, monkeypatch):
    """
    缓存恢复实际集号及入库预览。单集查询、伪造列表和他人搜索不能授权剧季订阅。
    """
    from app.schemas.search import ResourcePlaylistSubscription

    owner, _, item, context = author_search
    registry = owner.pluginmanager.resource_registry
    source = registry.source_snapshot()[0].source
    source.search_subscription = AsyncMock(return_value=[])
    source.search_group_subscription = AsyncMock(return_value=[])
    monkeypatch.setattr(registry, "staged_provider", lambda *_: object())
    anchor = ResourcePlaylistSubscription(
        **_anchor(item).model_dump(exclude={"author_id"}), playlist_id="both", action="bind",
    )
    restored = (await owner.async_last_search_context(17)).results[0].resource
    assert restored.season_episode_numbers == (2, 5) and restored.library_episodes == (5,)
    with pytest.raises(ValueError):
        await owner.resource_subscription_anchor(17, anchor, bind=False)
    context.params["episode"] = ""
    await owner.async_save_search_context(17, context)
    with pytest.raises(ValueError):
        await owner.resource_subscription_anchor(17, anchor, bind=True)
    group, request, _ = await owner.resource_subscription_anchor(17, anchor, bind=False)
    assert group.group_id == "both" and request.season == 0 and not request.episodes
    context.results[0].resource = item.model_copy(update={"can_subscribe": True, "view_only": False})
    await owner.async_save_search_context(17, context)
    assert (await owner.resource_subscription_anchor(17, anchor, bind=True))[0] == group
    for user_id, value in (
        (18, anchor), (17, _anchor(item)), (17, anchor.model_copy(update={"playlist_id": "other"})),
        (17, anchor.model_copy(update={"registration_id": "stale"})),
    ):
        with pytest.raises(ValueError):
            await owner.resource_subscription_anchor(user_id, value, bind=True)
    context.results[0].resource = context.results[0].resource.model_copy(update={"playlists": ()})
    await owner.async_save_search_context(17, context)
    channel, _, _ = await owner.resource_subscription_anchor(17, _anchor(item), bind=True)
    assert channel.kind == "author" and channel.group_id == "a"
    source.search_group_subscription.assert_not_awaited()


@pytest.mark.asyncio
async def test_author_limits_scope_preserves_duplicate_authorization_and_updates_playlists(author_search):
    """
    只在同季同作者内补充列表归属。保留跨作者列表和旧候选权限，拒绝重写原视频或越界。
    """
    from app.domain.resources import ResourcePlaylist

    owner, expand, original, _ = author_search
    anchor = _anchor(original)
    for update in ({"season": 1}, {"resource_id": "two"}, {"author_id": "b"}, {"registration_id": "old"}):
        assert await owner.search_resource_author(17, anchor.model_copy(update=update)) is None
    expand.assert_not_awaited()
    entry = original.model_copy(update={
        "view_only": False, "title": "不能重写", "source_order": 0,
        "playlists": (ResourcePlaylist(id="extra", title="补充列表"),),
    })
    fresh = entry.model_copy(update={"resource_id": "fresh", "source_order": 1})
    expand.return_value = [
        entry, entry, fresh, fresh, fresh.model_copy(update={"resource_id": "stolen", "author_id": "b"}),
        fresh.model_copy(update={"resource_id": "two"}),
        fresh.model_copy(update={"resource_id": "other-season", "season": 1}),
        fresh.model_copy(update={"resource_id": "other-episode", "episodes": (1,)}),
        fresh.model_copy(update={"resource_id": "other-show", "media_id": "8"}),
    ]
    changed = await owner.search_resource_author(17, anchor)
    assert [row.resource.resource_id for row in changed] == ["one", "fresh"]
    latest = await owner.async_last_search_context(17)
    first, second, added = (row.resource for row in latest.results)
    assert [group.id for group in first.playlists] == ["both", "extra"]
    assert first.view_only and first.title == original.title and not first.can_expand
    assert second.can_expand and second.author_id == "b" and second.playlists == original.playlists
    assert not added.can_expand and added.source_order == 5 and added.registration_id == anchor.registration_id
    assert await owner.search_resource_author(17, anchor) is None
    expand.assert_awaited_once()


def _playlist_anchor(item):
    """
    播放列表锚点只带一个真实列表编号，不传发布作者和已知成员。
    """
    from app.schemas.search import SearchPlaylistRequest

    return SearchPlaylistRequest(
        **item.model_dump(include=set(SearchPlaylistRequest.model_fields)), playlist_id=item.playlists[0].id,
    )


@pytest.mark.asyncio
async def test_playlist_continuation_merges_existing_video_and_updates_all_members(author_search):
    """
    按本人完整列表去重。更新跨频道收录时保留原视频权限，新增成员不得夹带其他列表。
    """
    from app.domain.resources import ResourcePlaylist

    owner, author, original, context = author_search
    read = owner.pluginmanager.resource_registry.source_snapshot()[0].source.search_playlist
    anchor = _playlist_anchor(original)
    other = ResourcePlaylist(id="other", title="同名", can_expand=True)
    previous = original.model_copy(update={
        "resource_id": "overlap", "author_id": "c", "playlists": (other,), "match_level": "low",
        "episodes": (), "episode_choices": (2,), "match_warning": "待核对", "view_only": False,
    })
    context.results.append(context.results[0].model_copy(update={"resource": previous}))
    context.results[1].resource = context.results[1].resource.model_copy(update={"match_level": "low"})
    await owner.async_save_search_context(17, context)
    extra = ResourcePlaylist(id="unauthorized", title="同名", can_expand=True)
    group = original.playlists[0]
    incoming = original.model_copy(update={
        "resource_id": "overlap", "author_id": "c", "view_only": False, "title": "不能重写",
        "playlists": (extra, group), "can_download": True,
    })
    fresh = incoming.model_copy(update={
        "resource_id": "fresh", "author_id": "d", "source_order": 2,
        "playlists": (extra, group.model_copy(update={"can_expand": False})),
    })
    read.return_value = [
        original, incoming, incoming, fresh, fresh,
        fresh.model_copy(update={"resource_id": "wrong-list", "playlists": (extra,)}),
        fresh.model_copy(update={"resource_id": "wrong-type", "type_id": "demo.other"}),
        fresh.model_copy(update={"resource_id": "wrong-season", "season": 1}),
        fresh.model_copy(update={"resource_id": "wrong-episode", "episodes": (1,)}),
        fresh.model_copy(update={"resource_id": "wrong-show", "media_id": "8"}),
    ]
    added = await owner.search_resource_playlist(17, anchor)
    request, playlist_id, known_ids = read.await_args.args
    assert request.media_id == "7" and request.season == 0 and request.episodes == (2,)
    assert playlist_id == "both" and known_ids == ("one", "two")
    overlap, new = (row.resource for row in added)
    assert overlap == previous.model_copy(update={"playlists": (other, group)})
    assert new.author_id == "d" and new.playlists == (group,) and not new.can_download
    assert [row.resource.resource_id for row in (await owner.async_last_search_context(17)).results] == [
        "one", "two", "overlap", "fresh",
    ]
    read.return_value = []
    assert await owner.search_resource_playlist(17, _playlist_anchor(new)) == []
    assert read.await_args.args[2] == ("one", "two", "overlap", "fresh")
    assert await owner.search_resource_playlist(17, anchor) is None
    assert read.await_count == 2
    current = await owner.async_last_search_context(17)
    assert all(not row.resource.playlists[-1].can_expand for row in current.results)
    assert current.results[2].resource.playlists[0].can_expand and current.results[0].resource.can_expand
    author.return_value = [original.model_copy(update={"resource_id": "from-author", "playlists": (group, extra)})]
    row, = await owner.search_resource_author(17, _anchor(original))
    assert not row.resource.playlists[0].can_expand and row.resource.playlists[1].can_expand
    assert await owner.search_resource_playlist(17, _playlist_anchor(row.resource)) is None


@pytest.mark.asyncio
async def test_playlist_requires_personal_manual_anchor_and_active_capability(author_search):
    """
    拒绝过期或冒用的身份。频道能力不能代替列表能力，失败后保留原入口重试。
    """
    owner, author, original, context = author_search
    source = owner.pluginmanager.resource_registry.source_snapshot()[0].source
    read = source.search_playlist
    anchor = _playlist_anchor(original)
    for update in ({"playlist_id": "a"}, {"source_id": "other"}, {"type_id": "other"}, {"media_id": "8"},
                   {"season": 1}, {"registration_id": "old"}, {"resource_id": "other"}):
        assert await owner.search_resource_playlist(17, anchor.model_copy(update=update)) is None
    assert await owner.search_resource_playlist(18, anchor) is None
    for update in ({"resource_source": "rss"}, {"media_info_is_target": False}):
        snapshot = context.model_copy(deep=True)
        snapshot.results[0] = snapshot.results[0].model_copy(update=update)
        await owner.async_save_search_context(17, snapshot)
        assert await owner.search_resource_playlist(17, anchor) is None
    await owner.async_save_search_context(17, context)
    source.search_playlist = Mock()
    assert await owner.search_resource_playlist(17, anchor) is None
    source.search_playlist.assert_not_called()
    source.search_playlist = read
    read.assert_not_awaited()
    author.assert_not_awaited()
    read.side_effect = [TimeoutError(), RuntimeError("private"), []]
    for _ in range(2):
        assert await owner.search_resource_playlist(17, anchor) is None
        assert await owner.async_last_search_context(17) == context
    assert await owner.search_resource_playlist(17, anchor) == []
    assert await owner.search_resource_playlist(17, anchor) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("playlist", [False, True])
async def test_author_new_search_even_with_same_contents_wins_and_prevents_concurrent_queries(author_search, playlist):
    """
    来源查询中不持有发布锁，同一用户的在途请求被限制，完全相同的新搜索也令旧扩展失效。
    """
    owner, expand, original, context = author_search
    anchor = _anchor(original)
    if playlist:
        expand = owner.pluginmanager.resource_registry.source_snapshot()[0].source.search_playlist
    started = asyncio.Event()
    finish = asyncio.Event()

    async def delayed(*_args):
        """
        等新快照发布后模拟旧来源返回新版本。
        """
        started.set()
        await finish.wait()
        return [original.model_copy(update={"resource_id": "late"})]

    expand.side_effect = delayed
    query = (owner.search_resource_playlist(17, _playlist_anchor(original)) if playlist
             else owner.search_resource_author(17, anchor))
    pending = asyncio.create_task(query)
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert await owner.search_resource_author(17, anchor) is None
        assert await owner.search_resource_playlist(17, _playlist_anchor(original)) is None
        await owner.async_save_search_context(17, context)
    finally:
        finish.set()
    assert await pending is None
    assert await owner.async_last_search_context(17) == context
    expand.assert_awaited_once()


@pytest.mark.asyncio
async def test_author_failure_and_reload_leave_original_snapshot_untouched(author_search, monkeypatch):
    """
    超时、取消、来源异常及重载都不消耗原有入口，不提交不完整的扩展结果。
    """
    from app.chain.search import resources

    owner, expand, original, context = author_search
    anchor = _anchor(original)
    expand.side_effect = RuntimeError("private")
    assert await owner.search_resource_author(17, anchor) is None
    expand.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await owner.search_resource_author(17, anchor)

    async def delayed(*_args):
        """
        模拟来源未在预定时间内返回。
        """
        await asyncio.sleep(1)

    monkeypatch.setattr(resources, "_SOURCE_TIMEOUT_SECONDS", 0.01)
    expand.side_effect = delayed
    assert await owner.search_resource_author(17, anchor) is None
    registry = owner.pluginmanager.resource_registry

    async def deactivate(*_args):
        """
        在作者展开过程中令其注册失效。
        """
        registry.remove("Sample")
        return [original.model_copy(update={"resource_id": "late"})]

    expand.side_effect = deactivate
    assert await owner.search_resource_author(17, anchor) is None
    assert await owner.async_last_search_context(17) == context
    assert not registry.source_snapshot()


@pytest.mark.asyncio
@pytest.mark.parametrize("playlist", [False, True])
async def test_author_expansion_keeps_original_search_scope_and_bounded_response(author_search, playlist):
    """
    站点限定不允许绕行到作者或列表查询，恢复有效快照后也只处理前一百条返回值。
    """
    owner, expand, original, context = author_search
    if playlist:
        anchor = _playlist_anchor(original)
        query = owner.search_resource_playlist
        expand = owner.pluginmanager.resource_registry.source_snapshot()[0].source.search_playlist
    else:
        anchor = _anchor(original)
        query = owner.search_resource_author
    context.params["sites"] = "1"
    await owner.async_save_search_context(17, context)
    assert await query(17, anchor) is None
    expand.assert_not_awaited()
    context.params["sites"] = ""
    await owner.async_save_search_context(17, context)
    expand.return_value = [
        original.model_copy(update={"source_order": 101 - i, "resource_id": f"clip-{i}"}) for i in range(101)
    ]
    changed = await query(17, anchor)
    assert len(changed) == 100
    assert changed[0].resource.resource_id == "clip-99" and changed[-1].resource.resource_id == "clip-0"
    assert [row.resource.source_order for row in changed] == list(range(5, 105))
    assert len((await owner.async_last_search_context(17)).results) == 102
