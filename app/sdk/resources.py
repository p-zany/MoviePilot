"""
资源扩展第三版公共契约，供插件声明资源类型、搜索源和获取方式。
"""

from app.chain.search.season import load_resource_season
from app.domain.resources import (
    RESOURCE_EXTENSION_API_VERSION,
    AcquisitionProvider,
    AcquisitionRequest,
    AcquisitionResult,
    AcquisitionStatus,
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
    StagedAcquisitionProvider,
)
from app.schemas.types import MediaSource, MediaType

__all__ = [
    "RESOURCE_EXTENSION_API_VERSION",
    "AcquisitionProvider",
    "AcquisitionRequest",
    "AcquisitionResult",
    "AcquisitionStatus",
    "MediaSource",
    "MediaType",
    "Resource",
    "ResourceCapabilities",
    "ResourceEpisode",
    "ResourceExpansion",
    "ResourceGroup",
    "ResourceSchema",
    "ResourceSeason",
    "ResourceSource",
    "ResourceType",
    "SearchRequest",
    "StagedAcquisitionProvider",
    "load_resource_season",
]
