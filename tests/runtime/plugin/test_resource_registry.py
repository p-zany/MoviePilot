"""
插件资源能力注册表的原子替换、所有权与声明校验。
"""

from dataclasses import dataclass, replace
from types import SimpleNamespace

import pytest

from app.domain.resources import (
    AcquisitionRequest,
    AcquisitionResult,
    Resource,
    ResourceCapabilities,
    ResourceType,
    SearchRequest,
)
from app.runtime.extensions.plugin.resources import ResourceRegistry


@dataclass(frozen=True)
class _Adapter:
    """
    兼任搜索源与获取方的离线示例。

    :param type_ids: 支持的类型
    :param source_id: 搜索源标识
    :param provider_id: 获取方式标识
    """

    type_ids: tuple[str, ...] = ("demo.video",)
    source_id: str = "demo.search"
    provider_id: str = "demo.file"

    async def search(self, request: SearchRequest) -> tuple[Resource, ...]:
        """
        注册期间不得执行搜索。
        """
        raise AssertionError(request.query)

    async def acquire(self, request: AcquisitionRequest) -> AcquisitionResult:
        """
        注册期间不得执行获取。
        """
        raise AssertionError(request.request_id)


def _declarations(adapter: _Adapter) -> ResourceCapabilities:
    """
    为示例构造完整的单类型资源声明。
    """
    return ResourceCapabilities(
        types=(ResourceType(type_id=adapter.type_ids[0], name="视频"),),
        sources=(adapter,),
        providers=(adapter,),
    )


@pytest.mark.parametrize(
    "conflict",
    [
        _Adapter(type_ids=("demo.video",), source_id="other.search", provider_id="other.file"),
        _Adapter(type_ids=("other.video",), source_id="demo.search", provider_id="other.file"),
        _Adapter(type_ids=("other.video",), source_id="other.search", provider_id="demo.file"),
    ],
)
def test_conflicting_replacement_preserves_both_owners(conflict: _Adapter) -> None:
    """
    任一命名空间冲突时，既不能覆盖其它插件，也不能部分撤销自身原声明。
    """
    registry = ResourceRegistry()
    first = _Adapter()
    second = _Adapter(("second.video",), "second.search", "second.file")
    registry.replace("First", _declarations(first))
    registry.replace("Second", _declarations(second))
    with pytest.raises(ValueError, match="占用"):
        registry.replace("Second", _declarations(conflict))
    for adapter in (first, second):
        assert registry.get_type(adapter.type_ids[0]) == _declarations(adapter).types[0]
        assert registry.get_source(adapter.source_id) is adapter
        assert registry.get_provider(adapter.provider_id) is adapter
    assert registry.get_type("other.video") is None
    assert registry.get_source("other.search") is None
    assert registry.get_provider("other.file") is None


def test_replace_and_remove_discard_complete_old_declaration() -> None:
    """
    替换整个实例能力，一次撤销全部标识，允许重复撤销。
    """
    registry = ResourceRegistry()
    first = _Adapter()
    second = _Adapter(("new.video",), "new.search", "new.file")
    registry.replace("Demo", _declarations(first))
    registry.replace("Demo", _declarations(second))
    assert registry.get_type("demo.video") is None
    assert registry.get_source(first.source_id) is None
    assert registry.get_provider(first.provider_id) is None
    assert registry.get_source(second.source_id) is second
    registry.remove("Demo")
    registry.remove("Demo")
    assert registry.get_type("new.video") is None
    assert registry.get_source(second.source_id) is None
    assert registry.get_provider(second.provider_id) is None


def test_invalid_capabilities_do_not_publish_partial_declarations() -> None:
    """
    拒绝重复、错误签名、无效标识和未声明的类型引用。
    """
    registry = ResourceRegistry()
    valid = _declarations(_Adapter())
    sync = SimpleNamespace(source_id="sync", type_ids=("demo.video",), search=lambda _query: ())
    invalid = [
        replace(valid, types=valid.types * 2),
        replace(valid, types=(valid.types[0].model_copy(update={"name": ""}),)),
        replace(valid, sources=valid.sources * 2),
        replace(valid, providers=valid.providers * 2),
        replace(valid, sources=(sync,)),
        replace(valid, providers=(sync,)),
        replace(valid, sources=(_Adapter(source_id="bad id"),)),
        replace(valid, providers=(_Adapter(provider_id=""),)),
        replace(valid, sources=(_Adapter(type_ids=()),)),
        replace(valid, providers=(_Adapter(type_ids=("other.type",)),)),
        replace(valid, sources=(_Adapter(type_ids=("demo.video", "demo.video")),)),
    ]
    for item in invalid:
        with pytest.raises(ValueError):
            registry.replace("Demo", item)
        assert registry.get_type("demo.video") is None
        assert registry.get_source("demo.search") is None
        assert registry.get_provider("demo.file") is None


@pytest.mark.parametrize("adapter", [_Adapter(type_ids=("bt.torrent",)), _Adapter(source_id="builtin.bt")])
def test_plugins_cannot_impersonate_builtin_torrents(adapter: _Adapter) -> None:
    """
    内置类型或来源被占用时，不能让同批声明部分生效。
    """
    registry = ResourceRegistry()
    with pytest.raises(ValueError, match="宿主占用"):
        registry.replace("Fake", _declarations(adapter))
    assert not registry.has_sources()
    assert registry.get_type(adapter.type_ids[0]) is None
    assert registry.get_provider(adapter.provider_id) is None


def test_source_snapshot_tracks_registration_instead_of_plugin_object() -> None:
    """
    重复初始化复用同一实例和标识时，旧请求也不能将结果归入新注册。
    """
    registry = ResourceRegistry()
    capabilities = _declarations(_Adapter())
    registry.replace("Demo", capabilities)
    original, = registry.source_snapshot()
    assert registry.has_sources() and registry.is_current(original)
    registry.replace("Demo", capabilities)
    current, = registry.source_snapshot()
    assert original.source is current.source
    assert not registry.is_current(original) and registry.is_current(current)
    registry.remove("Demo")
    assert not registry.has_sources() and not registry.is_current(current)


def test_source_name_is_optional_and_snapshotted_only_on_successful_registration() -> None:
    """
    旧来源按标识展示。名称变更只随成功的整批替换生效。
    """
    registry = ResourceRegistry()
    valid = _declarations(_Adapter())
    registry.replace("Demo", valid)
    original, = registry.source_snapshot()
    assert original.source_name == original.source_id
    source = SimpleNamespace(source_id="demo.search", type_ids=("demo.video",), search=original.source.search)
    declared = replace(valid, sources=(source,))
    for name in (123, "", " 资料馆", "名称\n换行", "长" * 129, "https://example.org", "token=private", "Cookie: private"):
        source.source_name = name
        with pytest.raises(ValueError):
            registry.replace("Demo", declared)
        assert registry.is_current(original)
    source.source_name = None
    registry.replace("Demo", declared)
    assert registry.source_snapshot()[0].source_name == source.source_id
    source.source_name = "资料馆"
    registry.replace("Demo", declared)
    current, = registry.source_snapshot()
    source.source_name = "新名称"
    assert current.source_name == "资料馆"
    registry.replace("Demo", declared)
    assert registry.source_snapshot()[0].source_name == "新名称"


def test_staged_provider_requires_single_supported_provider_and_current_source() -> None:
    """
    不把非暂存提供者、同类型的多个提供者或旧注册快照用于交付。
    """
    class Staged(_Adapter):
        """
        在原示例上增加暂存交付协议。
        """

        library_root = "/library"

        async def finalize(self, request: AcquisitionRequest, *, committed: bool) -> None:
            """
            注册期间不得执行确认。
            """
            raise AssertionError(request.request_id)

    registry = ResourceRegistry()
    registry.replace("Demo", _declarations(_Adapter()))
    assert registry.staged_provider(registry.source_snapshot()[0], "demo.video") is None
    provider = Staged()
    declaration = _declarations(provider)
    registry.replace("Demo", declaration)
    first = registry.source_snapshot()[0]
    assert registry.staged_provider(first, "demo.video") is provider
    assert registry.staged_provider(first, "other") is None
    registry.replace("Demo", replace(declaration, providers=(provider, Staged(provider_id="other.file"))))
    second = registry.source_snapshot()[0]
    assert first.registration_id != second.registration_id
    assert registry.staged_provider(first, "demo.video") is None
    assert registry.staged_provider(second, "demo.video") is None
    registry.remove("Demo")
    assert registry.staged_provider(second, "demo.video") is None
