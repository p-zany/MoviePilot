"""
从公开 SDK 验证资源声明、候选校验和获取回执。模拟插件只返回数据，不连接下载器或写文件。
"""

from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import Field, ValidationError, model_serializer

from app.sdk import plugin as sdk_plugin
from app.sdk.resources import (
    RESOURCE_EXTENSION_API_VERSION,
    AcquisitionProvider,
    AcquisitionRequest,
    AcquisitionResult,
    AcquisitionStatus,
    MediaSource,
    MediaType,
    Resource,
    ResourceCapabilities,
    ResourceEpisode,
    ResourceExpansion,
    ResourceGroup,
    ResourceSchema,
    ResourceSeason,
    ResourceSource,
    ResourceType,
    SearchRequest,
    load_resource_season,
)


class _VideoAttributes(ResourceSchema):
    """
    视频插件声明频道名称和认证状态，来源没有返回认证信息时按未认证处理。
    """

    channel: str = Field(..., min_length=1, description="发布频道的非空名称")
    verified: bool = Field(default=False, description="频道是否已认证，默认未认证")


class _TorrentAttributes(ResourceSchema):
    """
    BT 插件仅声明检索时观察到的做种人数。
    """

    seeders: int = Field(..., ge=0, description="做种人数，零表示暂无做种者")


_VIDEO = ResourceType(type_id="video.clip", name="在线视频", attributes=_VideoAttributes)
_TORRENT = ResourceType(type_id="bt.torrent", name="BT", attributes=_TorrentAttributes)
_CLIP = {"type_id": _VIDEO.type_id, "source_id": "video.search", "resource_id": "clip", "title": "示例"}


@dataclass(frozen=True)
class _Plugin:
    """
    仅实现公开能力协议的插件替身，同时提供搜索与获取。

    :param kind: 插件支持的资源类型
    :param source_id: 搜索源标识
    :param provider_id: 获取方式标识
    :param candidate: 模拟命中的候选
    :param receipt: 获取该候选时返回的回执
    """

    kind: ResourceType
    source_id: str
    provider_id: str
    candidate: Resource
    receipt: AcquisitionResult

    @property
    def type_ids(self) -> tuple[str, ...]:
        """
        搜索与获取支持相同的资源类型。

        :return: 唯一的资源类型标识
        """
        return (self.kind.type_id,)

    async def search(self, request: SearchRequest) -> tuple[Resource, ...]:
        """
        仅响应命中片名的查询。

        :param request: 宿主发来的搜索请求
        :return: 匹配的候选或空列表
        """
        return (self.candidate,) if request.query == self.candidate.title else ()

    async def acquire(self, request: AcquisitionRequest) -> AcquisitionResult:
        """
        确认请求仍指向已选版本。

        :param request: 宿主校验候选后构造的请求
        :return: 对应的模拟回执
        """
        assert request.resource == self.kind.validate_resource(self.candidate)
        return self.receipt

    def get_capabilities(self) -> ResourceCapabilities:
        """
        声明资源模型与两个协议的实现，不依赖宿主加载器。

        :return: 当前插件提供的能力
        """
        return ResourceCapabilities(types=(self.kind,), sources=(self,), providers=(self,))


def test_capabilities_are_optional_for_existing_plugins() -> None:
    """
    旧插件无需实现新方法，也不会默认声明任何资源能力。
    """
    assert RESOURCE_EXTENSION_API_VERSION == 3
    base = sdk_plugin._PluginBase
    assert "get_capabilities" not in base.__abstractmethods__
    assert base.get_capabilities(Mock(spec=base)) is None
    assert ResourceCapabilities() == ResourceCapabilities(types=(), sources=(), providers=())


@pytest.mark.asyncio
async def test_two_sources_can_deliver_one_movie_with_distinct_resource_identities() -> None:
    """
    两个来源可复用同一局部编号。媒体身份相同，但应分别保留异步任务和同步文件。
    """
    query = SearchRequest(query="示例电影", media_source="tmdb", media_type="movie", media_id="101")
    common = dict(
        resource_id="item-1", title=query.query,
        **query.model_dump(include={"media_source", "media_type", "media_id"}),
    )
    plugins = (
        _Plugin(
            _TORRENT,
            "bt.index",
            "bt.client",
            Resource(type_id=_TORRENT.type_id, source_id="bt.index", attributes={"seeders": 2}, **common),
            AcquisitionResult(status=AcquisitionStatus.ACCEPTED, task_id="task-1"),
        ),
        _Plugin(
            _VIDEO,
            "video.search",
            "video.strm",
            Resource(type_id=_VIDEO.type_id, source_id="video.search", attributes={"channel": "资料馆"}, **common),
            AcquisitionResult(status=AcquisitionStatus.COMPLETED, files=("movie/main.strm",)),
        ),
    )
    receipts = {}
    for plugin in plugins:
        capabilities = plugin.get_capabilities()
        (source,) = capabilities.sources
        (provider,) = capabilities.providers
        assert isinstance(source, ResourceSource) and isinstance(provider, AcquisitionProvider)
        (candidate,) = await source.search(query)
        assert candidate.type_id in source.type_ids and candidate.type_id in provider.type_ids
        assert candidate.media_id == query.media_id
        checked = capabilities.types[0].validate_resource(candidate)
        request = AcquisitionRequest(resource=checked, request_id=f"request-{source.source_id}")
        receipt = await provider.acquire(AcquisitionRequest.model_validate_json(request.model_dump_json()))
        receipts[(checked.type_id, checked.source_id, checked.resource_id)] = receipt.model_dump(mode="json")
    assert receipts[("bt.torrent", "bt.index", "item-1")]["status"] == "accepted"
    assert receipts[("bt.torrent", "bt.index", "item-1")]["task_id"] == "task-1"
    assert receipts[("video.clip", "video.search", "item-1")]["status"] == "completed"
    assert receipts[("video.clip", "video.search", "item-1")]["files"] == ["movie/main.strm"]


def test_schema_describes_and_normalizes_only_its_own_resource_type() -> None:
    """
    声明可供界面读取，校验时补齐默认值，既不改变来源候选，也不跨资源类型套用。
    """
    schema = _VIDEO.attributes.model_json_schema()
    assert schema["required"] == ["channel"]
    assert schema["properties"]["verified"]["default"] is False
    assert schema["additionalProperties"] is False
    video = Resource.model_validate({**_CLIP, "attributes": {"channel": "资料馆"}})
    assert _VIDEO.validate_resource(video).attributes == {"channel": "资料馆", "verified": False}
    assert video.attributes == {"channel": "资料馆"}
    # model_copy 本身不验证更新内容，宿主接收候选与获取请求时都必须重新检查。
    invalid = video.model_copy(update={"duration_seconds": -1})
    with pytest.raises(ValidationError):
        _VIDEO.validate_resource(invalid)
    with pytest.raises(ValidationError):
        AcquisitionRequest(resource=invalid, request_id="request-1")
    with pytest.raises(ValueError):
        _VIDEO.validate_resource(video.model_copy(update={"type_id": _TORRENT.type_id}))


@pytest.mark.parametrize(
    "attributes", [{}, {"channel": ""}, {"channel": "甲", "verified": "1"}, {"channel": "甲", "seeders": 0}]
)
def test_declared_attributes_reject_omissions_coercion_and_unknowns(attributes: dict[str, object]) -> None:
    """
    动态候选在匹配类型时必须遵循插件声明的必填项、类型以及字段集合。
    """
    candidate = Resource.model_validate({**_CLIP, "attributes": attributes})
    with pytest.raises(ValidationError):
        _VIDEO.validate_resource(candidate)


def test_public_display_links_are_optional_and_survive_schema_validation() -> None:
    """
    旧来源无需填充新字段。公开定位链接不经重写，含额外参数的图片独立校验。
    """
    fields = {
        "source_name": "资料库",
        "page_url": "https://media.example.org/watch?v=vid_123-456",
        "thumbnail_url": "https://img.example.org:443/cover/vid_123-456.jpg?w=320&h=180",
    }
    old = Resource.model_validate({**_CLIP, "attributes": {"channel": "资料馆"}})
    assert fields.keys().isdisjoint(old.model_dump())
    video = _VIDEO.validate_resource(old.model_copy(update=fields))
    assert video.model_dump(mode="json", include=set(fields)) == fields
    assert Resource.model_validate_json(video.model_dump_json()) == video


@pytest.mark.parametrize("address", [
    "", "javascript:alert(1)", "data:text/html,html", "//media.example.org/poster", "http://media.example.org",
    "https:///missing", "https://localhost/a", "https://media.local/a", "https://127.0.0.1/a",
    "https://[::1]/a", "https://0x7f.1/a", "https://media.example.org:8000/a", "https://@media.example.org/a",
    "https://name:password@media.example.org/a", "https://media.example.org\\@example.net/a",
    "https://media.example.org/a\n", "https://media.example.org/a b", "https://media.example.org/%0d%0a",
    "https://media.example.org//example.net", "https://media.example.org/../a", "https://media.example.org/a#part",
    "https://media.example.org/play/secret", "https://media.example.org/video.strm", "https://media.example.org/a.m3u8",
    "https://media.example.org/watch?token=private", "https://media.example.org/watch?%74oken=private",
    "https://media.example.org/watch?v=one&signature=private", "https://media.example.org/watch?id=one=two",
    "https://media.example.org/watch?id=1&ID=2", "https://media.example.org/access_token/private",
    "https://media.example.org/watch?id=", "https://media.example.org/" + "a" * 2048,
])
def test_unsafe_link_is_omitted_without_discarding_other_display_fields(address: str) -> None:
    """
    每个链接独立处理，伪造的已构造对象也必须在宿主边界重新检查。
    """
    valid = "https://archive.example.org/record/123"
    video = Resource.model_validate({
        **_CLIP, "page_url": address, "thumbnail_url": valid, "attributes": {"channel": "资料馆"},
    })
    assert "page_url" not in video.model_dump() and video.thumbnail_url == valid
    copied = video.model_copy(update={"page_url": valid, "thumbnail_url": address})
    result = _VIDEO.validate_resource(copied)
    assert "thumbnail_url" not in result.model_dump() and result.page_url == valid


def test_specials_preserve_their_episode_numbers() -> None:
    """
    第零季是特别篇，不能按未指定季处理。
    """
    query = SearchRequest(query="示例", season=0, episodes=(1, 3))
    item = Resource.model_validate({**_CLIP, "season": query.season, "episodes": query.episodes})
    assert (item.season, item.episodes) == (0, (1, 3))


@pytest.mark.parametrize(
    "fields",
    [
        {"media_id": "101"},
        {"media_type": "movie", "media_source": "tmdb"},
        {"season": -1},
        {"episodes": (1,)},
        {"season": 1, "episodes": (0,)},
        {"season": 1, "episodes": (1, 1)},
    ],
)
def test_query_and_candidate_require_unambiguous_media_and_episodes(fields: dict[str, object]) -> None:
    """
    检索条件与返回候选都应拒绝残缺媒体身份和无法明确定位的集数。
    """
    with pytest.raises(ValidationError):
        SearchRequest.model_validate({"query": "示例", **fields})
    with pytest.raises(ValidationError):
        Resource.model_validate({**_CLIP, **fields})


@pytest.mark.parametrize(
    "fields",
    [
        {"type_id": "bad..type"},
        {"source_id": "源/未知"},
        {"resource_id": " "},
        {"title": " 示例"},
        {"duration_seconds": 0},
        {"source_name": 1}, {"page_url": False}, {"thumbnail_url": []},
        {"match_warning": ""}, {"match_warning": "x" * 129}, {"match_warning": "a\nb"}, {"match_warning": 1},
        {"provider_id": "from-client"},
    ],
)
def test_rejects_invalid_resource_fields(fields: dict[str, object]) -> None:
    """
    候选不允许包含非法标识、异常时长或未经声明的获取方式。
    """
    with pytest.raises(ValidationError):
        Resource.model_validate({**_CLIP, **fields})


def test_failure_cannot_be_mistaken_for_an_accepted_task_or_delivery() -> None:
    """
    失败回执可以上报脱敏原因，序列化后不携带任务号或文件。
    """
    result = AcquisitionResult(status=AcquisitionStatus.FAILED, error="无可用版本")
    assert result.model_dump(mode="json", exclude_defaults=True) == {"status": "failed", "error": "无可用版本"}


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "accepted"},
        {"status": "accepted", "task_id": "task", "files": ("item.strm",)},
        {"status": "completed"},
        {"status": "completed", "files": ("item.strm",), "error": "错误"},
        {"status": "failed"},
        {"status": "failed", "error": "失败", "task_id": "task"},
    ],
)
def test_receipts_require_only_the_evidence_for_their_state(payload: dict[str, object]) -> None:
    """
    缺失或矛盾的交付证据不能成为合法回执。
    """
    with pytest.raises(ValidationError):
        AcquisitionResult.model_validate(payload)


@pytest.mark.parametrize(
    "files",
    [
        ("item.strm", "item.strm"),
        ("../escape",),
        ("dir/../escape",),
        ("/absolute",),
        ("D:/item",),
        ("dir\\item",),
        ("dir//item",),
        ("./item",),
        ("dir/line\nbreak",),
    ],
)
def test_delivery_files_are_unique_relative_paths(files: tuple[str, ...]) -> None:
    """
    文件交付只接受暂存目录下无歧义的相对路径。
    """
    with pytest.raises(ValidationError):
        AcquisitionResult(status=AcquisitionStatus.COMPLETED, files=files)


def test_attribute_serializer_cannot_change_candidate_shape() -> None:
    """
    插件有权自定义属性序列化，但不得突破候选通用契约的字典约束。
    """
    class InvalidAttributes(ResourceSchema):
        """
        模拟在导出时错误地返回一维列表。
        """

        @model_serializer
        def export(self) -> list[str]:
            """
            将无字段模型输出为列表，检验宿主的出站校验。
            """
            return ["invalid"]

    declared = ResourceType(type_id="video.clip", name="视频", attributes=InvalidAttributes)
    with pytest.raises(ValidationError):
        declared.validate_resource(Resource.model_validate(_CLIP))


def test_resource_public_groups_and_byline_round_trip() -> None:
    """
    分组与署名独立。缓存只保留公开链接，隐藏和关闭状态、真实集号与严格数值均可往返。
    """
    fields = {"season_episode_count", "season_episode_numbers", "library_episodes", "byline", "byline_verified", "groups"}
    assert not fields.intersection(Resource(**_CLIP).model_dump())
    safe = "https://video.example.org/catalog?id=demo"
    group = ResourceGroup(
        id="temporary", title="原声", label="配音", page_url=safe, link_label="查看", expand_label="更多",
        can_batch=True, scope_id="original", can_subscribe=True,
    )
    video = Resource(
        **_CLIP, match_level="possible", match_warning="未知集号", season=0, episode_choices=(2, 4),
        season_episode_count=2, season_episode_numbers=(2, 4), library_episodes=(4,),
        byline="制作组", byline_verified=True, source_order=0,
        groups=(group, ResourceGroup(id="proof", title="证明", label="来源", visible=False,
                                     page_url=f"{safe}&token=private")),
    )
    page = ResourceExpansion(items=(video,), has_more=True)
    restored = ResourceExpansion.model_validate_json(page.model_dump_json())
    assert restored == page and restored.has_more
    first, proof = restored.items[0].groups
    assert first.page_url == safe and first.scope_id == "original" and first.can_subscribe
    assert not proof.visible and proof.page_url is None and not proof.can_batch and "expand_label" not in proof.model_dump()
    assert video.byline_verified and video.byline == "制作组" and video.episode_choices == (2, 4)
    for invalid in ({"byline": " fake"}, {"byline_verified": "true"}, {"source_order": -1}, {"match_level": "91%"},
                    {"season_episode_numbers": (0,)}, {"library_episodes": (True,)}, {"can_subscribe": True},
                    {"season_episode_numbers": (1,) * 1001}, {"library_episodes": (1,) * 1001},
                    {"episode_choices": (False,)}, {"episode_choices": (0,)}, {"view_only": "true"},
                    {"season_episode_count": True}, {"season_episode_count": "2"}, {"season_episode_count": 0},
                    {"groups": [{"id": "public", "title": "收录", "label": "配音", "can_batch": 1}]},
                    {"groups": (group, group)}, {"groups": [group.model_copy(update={"id": str(i)}) for i in range(33)]},
                    {"playlists": ()}, {"author_id": "old"}, {"can_expand": True}):
        with pytest.raises(ValidationError):
            Resource(**_CLIP, **invalid)


def test_load_resource_season_preserves_real_numbers_and_matching_metadata(monkeypatch):
    """
    由 SDK 核实宿主的原始剧季信息，不允许来源直接依赖宿主识别对象。
    """
    show = SimpleNamespace(
        type=MediaType.TV, media_source=MediaSource.TMDB, media_id="7", title="示例", episode_group=None,
        original_title="Sample", en_title="Sample", names=("示例", "别名"), actors=[{"name": "甲"}],
        year="1995", season_years={0: 1998},
    )
    source = SimpleNamespace(recognize_media=Mock(return_value=show))
    rows = [SimpleNamespace(season_number=0, episode_number=n, name=None, air_date=None, runtime=45) for n in (4, 2)]
    metadata = SimpleNamespace(tmdb_episodes=Mock(return_value=rows))
    monkeypatch.setattr("app.chain.media.MediaChain", lambda: source)
    monkeypatch.setattr("app.chain.tmdb.TmdbChain", lambda: metadata)
    for identity in (("douban", "7", 0), ("themoviedb", "07", 0), ("themoviedb", "7", True)):
        with pytest.raises(ValueError):
            load_resource_season(*identity)
    source.recognize_media.assert_not_called()
    result = load_resource_season("themoviedb", "7", 0)
    assert result == ResourceSeason(
        title="示例", aliases=("Sample", "别名"), year=1995, lead="甲", season_year=1998,
        episodes=tuple(ResourceEpisode(number=n, title=f"第 {n} 集", runtime=45) for n in (2, 4)),
    )
    source.recognize_media.assert_called_once_with(mtype=MediaType.TV, media_source=MediaSource.TMDB, media_id="7")
    metadata.tmdb_episodes.assert_called_once_with(tmdbid=7, season=0)
    for invalid in ([], rows * 2, [SimpleNamespace(season_number=1, episode_number=1)]):
        metadata.tmdb_episodes.return_value = invalid
        with pytest.raises(ValueError):
            load_resource_season("themoviedb", "7", 0)
    show.episode_group = "other"
    with pytest.raises(ValueError, match="剧集组"):
        load_resource_season("themoviedb", "7", 0)
