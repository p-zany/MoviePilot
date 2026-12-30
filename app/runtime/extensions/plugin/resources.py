"""
插件资源类型、搜索源和获取方式的进程内注册表。
"""

from __future__ import annotations

import inspect
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Optional
from uuid import uuid4

from app.domain.resources import (
    BUILTIN_BT_SOURCE_ID,
    BUILTIN_BT_TYPE_ID,
    AcquisitionProvider,
    ResourceCapabilities,
    ResourceSource,
    ResourceType,
    StagedAcquisitionProvider,
    is_resource_identifier,
    resource_source_name,
)


def _insert[T](index: dict[str, T], identifier: str, item: T) -> None:
    """
    向候选索引添加一项声明，同类标识在单次声明内也必须唯一。

    :raises ValueError: 标识无效或重复
    """
    if not is_resource_identifier(identifier) or identifier in index:
        raise ValueError("资源能力标识无效或重复")
    index[identifier] = item


def _check_types(type_ids: tuple[str, ...], types: dict[str, ResourceType]) -> None:
    """
    限定能力引用同批声明的资源类型，防止其它插件停用后遗留悬空引用。

    :raises ValueError: 类型引用为空、重复或未声明
    """
    if not isinstance(type_ids, tuple) or not type_ids:
        raise ValueError("资源能力需提供非空的类型元组")
    if any(not is_resource_identifier(type_id) for type_id in type_ids) or len(set(type_ids)) != len(type_ids):
        raise ValueError("类型标识无效或重复")
    if any(type_id not in types for type_id in type_ids):
        raise ValueError("资源能力引用了本插件未声明的类型")


@dataclass(frozen=True, slots=True, eq=False)
class RegisteredSource:
    """
    单次注册的来源快照。同一对象重新注册也会得到独立快照，用于淘汰在途旧结果。

    :param plugin_id: 注册此来源的插件实例标识
    :param source_id: 注册时校验过的稳定来源标识
    :param source_name: 注册时保存的来源展示名称，缺省使用来源标识
    :param source: 只在注册表锁外调用的异步搜索源
    :param types: 此搜索源声明支持的资源类型子集
    :param registration_id: 由宿主签发的本次来源注册标识，进程重启或重载后更换
    """

    plugin_id: str
    source_id: str
    source_name: str
    source: ResourceSource
    types: Mapping[str, ResourceType]
    registration_id: str = field(default_factory=lambda: uuid4().hex)

    @property
    def source_key(self) -> str:
        """
        返回不随重载变化的来源身份，注册批次仍用于单轮结果核验。
        """
        return f"{self.plugin_id}/{self.source_id}"


@dataclass(slots=True)
class _Declarations:
    """
    在锁外读取并验证一个插件的声明，发布后不再更改索引。

    :param types: 类型标识到类型声明
    :param sources: 来源标识到搜索源
    :param providers: 获取方式标识到提供者
    :param by_type: 同批声明中各资源类型支持的获取方式，避免运行时读取已变更的插件属性
    """

    types: dict[str, ResourceType] = field(default_factory=dict)
    sources: dict[str, RegisteredSource] = field(default_factory=dict)
    providers: dict[str, AcquisitionProvider] = field(default_factory=dict)
    by_type: dict[str, list[AcquisitionProvider]] = field(default_factory=dict)

    @classmethod
    def build(cls, plugin_id: str, capabilities: ResourceCapabilities) -> _Declarations:
        """
        在锁外构建完整索引，重验已有值对象及其可导出的属性模式。

        :raises ValueError: 声明、异步方法或标识无效
        """
        if not isinstance(capabilities, ResourceCapabilities):
            raise ValueError("插件资源能力声明类型错误")
        result = cls()
        for item in capabilities.types:
            if not isinstance(item, ResourceType):
                raise ValueError("资源类型声明无效")
            declared = ResourceType.model_validate(item)
            if declared.type_id == BUILTIN_BT_TYPE_ID:
                raise ValueError("资源类型已由宿主占用")
            declared.attributes.model_json_schema()
            _insert(result.types, declared.type_id, declared)
        for source in capabilities.sources:
            if not isinstance(source, ResourceSource) or not inspect.iscoroutinefunction(source.search):
                raise ValueError("资源来源必须实现异步搜索")
            source_id, type_ids = source.source_id, source.type_ids
            if source_id == BUILTIN_BT_SOURCE_ID:
                raise ValueError("资源来源已由宿主占用")
            _check_types(type_ids, result.types)
            types = MappingProxyType({key: result.types[key] for key in type_ids})
            label = getattr(source, "source_name", None)
            name = resource_source_name(source_id if label is None else label)
            _insert(result.sources, source_id, RegisteredSource(plugin_id, source_id, name, source, types))
        for provider in capabilities.providers:
            if not isinstance(provider, AcquisitionProvider) or not inspect.iscoroutinefunction(provider.acquire):
                raise ValueError("资源获取方式必须实现异步获取")
            supported = provider.type_ids
            _check_types(supported, result.types)
            _insert(result.providers, provider.provider_id, provider)
            for type_id in supported:
                result.by_type.setdefault(type_id, []).append(provider)
        return result

    def conflicts(self, other: _Declarations) -> bool:
        """
        分别检查三种标识是否已由其它实例占用。
        """
        return bool(
            self.types.keys() & other.types.keys()
            or self.sources.keys() & other.sources.keys()
            or self.providers.keys() & other.providers.keys()
        )


class ResourceRegistry:
    """
    按插件实例原子发布资源声明。调用方在每次分发时重新查找，不能跨重载缓存提供者。
    """

    def __init__(self) -> None:
        """
        为当前宿主创建独立的声明表。
        """
        self._lock = threading.Lock()
        self._plugins: dict[str, _Declarations] = {}

    def replace(self, plugin_id: str, capabilities: ResourceCapabilities) -> None:
        """
        替换单个插件的全部资源声明。失败时表内各实例的声明均保持原样。

        :param plugin_id: 宿主分配的插件实例标识
        :param capabilities: 同一实例的完整声明
        :raises ValueError: 插件标识为空、声明无效或同类标识已由其它实例占用
        """
        if not plugin_id.strip():
            raise ValueError("插件实例标识不能为空")
        candidate = _Declarations.build(plugin_id, capabilities)
        with self._lock:
            if any(
                owner != plugin_id and candidate.conflicts(current)
                for owner, current in self._plugins.items()
            ):
                raise ValueError("资源能力标识已由其它插件实例占用")
            self._plugins[plugin_id] = candidate

    def remove(self, plugin_id: str) -> None:
        """
        撤销实例的全部声明，允许多次调用。
        """
        with self._lock:
            self._plugins.pop(plugin_id, None)

    def get_type(self, type_id: str) -> ResourceType | None:
        """
        按资源类型标识查找声明，未注册时返回 None。
        """
        with self._lock:
            return next((p.types[type_id] for p in self._plugins.values() if type_id in p.types), None)

    def get_source(self, source_id: str) -> ResourceSource | None:
        """
        按来源标识查找当前搜索源，未注册时返回 None。
        """
        with self._lock:
            return next((p.sources[source_id].source for p in self._plugins.values() if source_id in p.sources), None)

    def has_sources(self) -> bool:
        """
        判断当前是否有启用的搜索源，仅声明类型或获取方不影响原搜索。
        """
        with self._lock:
            return any(plugin.sources for plugin in self._plugins.values())

    def source_snapshot(self) -> tuple[RegisteredSource, ...]:
        """
        按注册顺序取得本次搜索的全部来源，锁内不访问插件属性或方法。
        """
        with self._lock:
            return tuple(item for plugin in self._plugins.values() for item in plugin.sources.values())

    def is_current(self, item: RegisteredSource) -> bool:
        """
        核实来源仍由本次注册持有；插件重载、停用或者撤销后旧快照失效。
        """
        with self._lock:
            plugin = self._plugins.get(item.plugin_id)
            return plugin is not None and plugin.sources.get(item.source_id) is item

    def staged_provider(self, source: RegisteredSource, type_id: str) -> Optional[StagedAcquisitionProvider]:
        """
        只允许同一次注册、来源支持的类型及唯一的同步交付方，存在歧义时拒绝猜测。

        :param source: 本次从注册表取得的来源快照
        :param type_id: 用户选择且由宿主复核过的类型标识
        :return: 可执行的交付方，调用前后仍须验证来源有效性
        """
        with self._lock:
            plugin = self._plugins.get(source.plugin_id)
            if not plugin or plugin.sources.get(source.source_id) is not source or type_id not in source.types:
                return None
            providers = plugin.by_type.get(type_id, [])
            if len(providers) != 1:
                return None
            provider = providers[0]
        if isinstance(provider, StagedAcquisitionProvider) and inspect.iscoroutinefunction(provider.finalize):
            return provider
        return None

    def get_provider(self, provider_id: str) -> AcquisitionProvider | None:
        """
        按获取方式标识查找当前提供者，未注册时返回 None。
        """
        with self._lock:
            return next(
                (p.providers[provider_id] for p in self._plugins.values() if provider_id in p.providers),
                None,
            )
