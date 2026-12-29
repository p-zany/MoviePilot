"""
资源扩展第一版公共契约，供插件声明资源类型、搜索源和获取方式。
"""

from app.domain.resources import (
    RESOURCE_EXTENSION_API_VERSION,
    AcquisitionProvider,
    AcquisitionRequest,
    AcquisitionResult,
    AcquisitionStatus,
    Resource,
    ResourceCapabilities,
    ResourcePlaylist,
    ResourceSchema,
    ResourceSource,
    ResourceType,
    SearchRequest,
    StagedAcquisitionProvider,
)

__all__ = [
    "RESOURCE_EXTENSION_API_VERSION",
    "AcquisitionProvider",
    "AcquisitionRequest",
    "AcquisitionResult",
    "AcquisitionStatus",
    "Resource",
    "ResourceCapabilities",
    "ResourcePlaylist",
    "ResourceSchema",
    "ResourceSource",
    "ResourceType",
    "SearchRequest",
    "StagedAcquisitionProvider",
]
