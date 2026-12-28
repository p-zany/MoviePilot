"""
插件资源类型、搜索源和获取方式的进程内注册表。
"""

from __future__ import annotations

import inspect
import threading
from dataclasses import dataclass, field

from app.domain.resources import (
    AcquisitionProvider,
    ResourceCapabilities,
    ResourceSource,
    ResourceType,
    is_resource_identifier,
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


@dataclass(slots=True)
class _Declarations:
    """
    在锁外读取并验证一个插件的声明，发布后不再更改索引。

    :param types: 类型标识到类型声明
    :param sources: 来源标识到搜索源
    :param providers: 获取方式标识到提供者
    """

    types: dict[str, ResourceType] = field(default_factory=dict)
    sources: dict[str, ResourceSource] = field(default_factory=dict)
    providers: dict[str, AcquisitionProvider] = field(default_factory=dict)

    @classmethod
    def build(cls, capabilities: ResourceCapabilities) -> _Declarations:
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
            declared.attributes.model_json_schema()
            _insert(result.types, declared.type_id, declared)
        for source in capabilities.sources:
            if not isinstance(source, ResourceSource) or not inspect.iscoroutinefunction(source.search):
                raise ValueError("资源来源必须实现异步搜索")
            _check_types(source.type_ids, result.types)
            _insert(result.sources, source.source_id, source)
        for provider in capabilities.providers:
            if not isinstance(provider, AcquisitionProvider) or not inspect.iscoroutinefunction(provider.acquire):
                raise ValueError("资源获取方式必须实现异步获取")
            _check_types(provider.type_ids, result.types)
            _insert(result.providers, provider.provider_id, provider)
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
        candidate = _Declarations.build(capabilities)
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
            return next((p.sources[source_id] for p in self._plugins.values() if source_id in p.sources), None)

    def get_provider(self, provider_id: str) -> AcquisitionProvider | None:
        """
        按获取方式标识查找当前提供者，未注册时返回 None。
        """
        with self._lock:
            return next(
                (p.providers[provider_id] for p in self._plugins.values() if provider_id in p.providers),
                None,
            )
