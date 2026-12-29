"""
资源发现和获取的领域契约。媒体身份、来源内的资源标识和交付任务各自独立。
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Final, Literal, Optional, Protocol, Self, runtime_checkable

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, PositiveInt, model_validator

from app.schemas.common import JsonData

# 标识插件声明所依赖的资源契约版本，与宿主及插件发行版本独立。
RESOURCE_EXTENSION_API_VERSION: Final[int] = 1
# 宿主已保留的种子类型及检索来源，插件声明不得覆盖。
BUILTIN_BT_TYPE_ID: Final = "bt.torrent"
BUILTIN_BT_SOURCE_ID: Final = "builtin.bt"

_IDENTIFIER_PATTERN = r"^[a-z][a-z0-9_-]*(\.[a-z][a-z0-9_-]*)*$"
_Identifier = Annotated[str, Field(max_length=128, pattern=_IDENTIFIER_PATTERN)]


def is_resource_identifier(value: object) -> bool:
    """
    检查类型、来源或获取方的稳定标识。

    :param value: 插件声明的标识
    :return: 是否为长度不超过 128 的小写标识，可用点号分隔命名空间
    """
    return isinstance(value, str) and len(value) <= 128 and re.fullmatch(_IDENTIFIER_PATTERN, value) is not None


def _check_text(value: str) -> str:
    """
    拒绝空白、首尾空格及控制字符，避免不同标识经清理后发生冲突。
    """
    if not value or value.strip() != value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("文本不能为空、含首尾空白或含控制字符")
    return value


# 只接收可直接展示的公开定位地址。限制原始字符集，避免浏览器和宿主对转义、分隔符或主机的解释不同。
_DISPLAY_URL = re.compile(
    r"https://(?P<host>(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})(?::443)?"
    r"(?P<path>/[a-z0-9._~/-]*)?(?:\?(?P<query>[a-z0-9._~=&-]+))?",
    re.I | re.ASCII,
)
_DISPLAY_QUERY_KEYS = {"id", "v", "video_id", "item_id", "clip_id", "list", "w", "h", "width", "height"}
_LOCAL_SUFFIXES = (".localhost", ".local", ".localdomain", ".internal", ".lan", ".home", ".arpa")
# 即使没有查询参数，播放路由、下载入口和路径中的票据也不得当作原始页面或图片。
_PRIVATE_SEGMENT = re.compile(
    r"(?:\.{1,2}|play|playback|videoplayback|stream|download|strm|token|ticket|passkey|signature|sig|secret"
    r"|auth|authorization|cookie|password|api[_-]?key|access[_-]?token|credential"
    r"|.*\.(?:strm|m3u8?|mpd|mp4|mkv|webm|ts|torrent))",
    re.I,
)


def _display_url(value: Optional[str]) -> Optional[str]:
    """
    只保留公开 HTTPS 域名、简单路径和定位或图片尺寸参数。逐个丢弃不合规的地址，不访问网络。
    """
    if not value or len(value) > 2048 or not (match := _DISPLAY_URL.fullmatch(value)):
        return None
    host = match["host"].lower()
    if len(host) > 253 or host.endswith(_LOCAL_SUFFIXES):
        return None
    path = match["path"] or ""
    if "//" in path or any(_PRIVATE_SEGMENT.fullmatch(part) for part in path.split("/")):
        return None
    if match["query"]:
        seen: set[str] = set()
        for pair in match["query"].lower().split("&"):
            key, _, item = pair.partition("=")
            if key not in _DISPLAY_QUERY_KEYS or key in seen or not item or "=" in item:
                return None
            seen.add(key)
    return value


def resource_source_name(value: object) -> str:
    """
    检查来源声明的展示名称，拒绝地址、凭据键值对和控制字符。

    :param value: 搜索源声明的公开名称或缺省使用的来源标识
    :return: 未经改写的来源名称
    :raises ValueError: 名称不是短文本或可能包含私密内容
    """
    if not isinstance(value, str) or len(value) > 128 or ":" in value or "=" in value:
        raise ValueError("资源来源名称无效")
    return _check_text(value)


_Text = Annotated[str, AfterValidator(_check_text)]
_DisplayUrl = Annotated[Optional[str], AfterValidator(_display_url)]
_SourceName = Annotated[str, AfterValidator(resource_source_name)]


class _Contract(BaseModel):
    """
    宿主和插件交换的值对象。跨界重验已有实例，拒绝未声明字段及隐式类型转换。
    """

    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, validate_default=True, revalidate_instances="always",
        allow_inf_nan=False,
    )


class ResourceSchema(_Contract):
    """
    插件继承此模型声明资源专有的 JSON 属性，使用 model_json_schema 提供字段描述。

    默认声明不接受任何属性。属性只描述候选，不携带凭据、播放直链或下载命令。
    """


class _MediaSelection(_Contract):
    """
    可选的媒体身份与单季集号。未确定媒体身份时保留空值，不猜测媒体来源。
    """

    media_source: Optional[_Text] = Field(default=None, description="元数据来源，和媒体类型、编号一起提供")
    media_type: Optional[_Text] = Field(default=None, description="元数据来源中的媒体类型")
    media_id: Optional[_Text] = Field(default=None, description="元数据来源和媒体类型范围内的媒体编号")
    season: Optional[int] = Field(default=None, ge=0, description="季号，0 为特别篇，缺省表示未指定")
    episodes: tuple[PositiveInt, ...] = Field(default=(), description="同一季的不重复集号，空元组表示未指定")

    @model_validator(mode="after")
    def _check_selection(self) -> Self:
        """
        媒体身份三项必须同时存在或同时缺省。有集号时必须明确季号，且集号不得重复。
        """
        if (self.media_source, self.media_type, self.media_id).count(None) not in (0, 3):
            raise ValueError("请完整指定媒体来源、类型与编号")
        if self.episodes and self.season is None:
            raise ValueError("指定集号时必须指定季号")
        if len(self.episodes) != len(set(self.episodes)):
            raise ValueError("同一季的集号不能重复")
        return self


class SearchRequest(_MediaSelection):
    """
    请求来源按关键词和已知媒体信息检索。搜索只提供候选，不提交获取任务。
    """

    query: _Text = Field(..., description="非空的搜索关键词")
    year: Optional[int] = Field(default=None, ge=1000, le=2999, description="四位上映年份")
    original_title: Optional[_Text] = Field(default=None, description="媒体原名")
    en_title: Optional[_Text] = Field(default=None, description="媒体英文名")
    director: Optional[_Text] = Field(default=None, description="导演姓名")
    original_director: Optional[_Text] = Field(default=None, description="导演原名")
    runtime_minutes: Optional[PositiveInt] = Field(default=None, description="参考片长，单位为分钟")


class SubscriptionGroup(_Contract):
    """
    宿主从本人搜索快照提取并存储的订阅分组。绑定插件实例而非会随重载变化的注册批次。
    """

    plugin_id: _Text = Field(description="已注册的插件实例标识")
    source_id: _Identifier = Field(description="稳定的检索来源标识")
    type_id: _Identifier = Field(description="来源下的单集资源类型")
    kind: Literal["author", "playlist"] = Field(description="用户确认的频道或播放列表")
    group_id: _Text = Field(max_length=128, description="该来源中的稳定分组编号")
    title: _Text = Field(max_length=256, description="来自检索快照的分组名称")


class ResourcePlaylist(_Contract):
    """
    候选所属的公开播放列表。列表只表示收录关系，不能替代视频作者身份。
    """

    id: _Text = Field(max_length=128, description="来源内稳定的列表编号")
    title: _Text = Field(max_length=256, description="公开列表标题")
    page_url: _DisplayUrl = Field(
        default=None, exclude_if=lambda value: value is None, description="公开列表页，地址不合规时省略",
    )
    can_expand: bool = Field(
        default=False, exclude_if=lambda value: not value, description="可继续读取本列表的剧集候选，须经宿主复核",
    )


class Resource(_MediaSelection):
    """
    一条资源候选，由类型、来源和来源内的稳定标识共同定位。

    通用字段在构造时检查。交由获取方前，宿主还须使用对应类型声明校验扩展属性。
    """

    type_id: _Identifier = Field(..., description="注册的资源类型标识")
    source_id: _Identifier = Field(..., description="提供此候选的搜索源标识")
    resource_id: _Text = Field(..., description="来源内稳定的资源标识，与媒体编号及任务编号独立")
    title: _Text = Field(..., description="来源提供的资源标题")
    match_level: Optional[Literal["high", "possible", "low"]] = Field(
        default=None, exclude_if=lambda value: value is None, description="来源给出的匹配程度，不代表精确概率",
    )
    source_order: Optional[int] = Field(
        default=None, ge=0, exclude_if=lambda value: value is None, description="候选在当前来源内的原始顺序",
    )
    author_id: Optional[_Text] = Field(
        default=None, max_length=128, exclude_if=lambda value: value is None, description="实际发布作者的来源内稳定编号",
    )
    author_name: Optional[_Text] = Field(
        default=None, max_length=128, exclude_if=lambda value: value is None, description="视频发布作者的公开名称",
    )
    author_url: _DisplayUrl = Field(
        default=None, exclude_if=lambda value: value is None, description="作者公开主页，地址不合规时省略",
    )
    playlists: tuple[ResourcePlaylist, ...] = Field(
        default=(), strict=False, max_length=20, exclude_if=lambda value: not value,
        description="收录该候选的公开列表，不作为作者、季集或权限依据",
    )
    view_only: bool = Field(
        default=False, exclude_if=lambda value: not value, description="来源限制为只读，人工确认也不能交付",
    )
    season_episode_count: Optional[PositiveInt] = Field(
        default=None, exclude_if=lambda value: value is None,
        description="来源提供的该季分集总数，仅供展示，未知时省略，不限定可选集号",
    )
    season_episode_numbers: tuple[PositiveInt, ...] = Field(
        default=(), max_length=1000, exclude_if=lambda value: not value,
        description="手动选集预览用的本季实际集号，不授予交付权限",
    )
    library_episodes: tuple[PositiveInt, ...] = Field(
        default=(), max_length=1000, exclude_if=lambda value: not value,
        description="来源已核实入库的本季集号，仅供预览",
    )
    can_subscribe: bool = Field(
        default=False, exclude_if=lambda value: not value, description="来源允许用户另行确认本季分组订阅",
    )
    episode_choices: tuple[PositiveInt, ...] = Field(
        default=(), max_length=1000, exclude_if=lambda value: not value,
        description="仅在单集未知时可供人工选择的本季真实集号，由宿主复核范围",
    )
    can_expand: bool = Field(
        default=False, exclude_if=lambda value: not value, description="可继续查询同剧同季同作者的候选，须经宿主复核",
    )
    match_warning: Optional[_Text] = Field(
        default=None, max_length=128, exclude_if=lambda value: value is None,
        description="电影或单集需人工核对的具体疑点，订阅不得提交",
    )
    source_name: Optional[_SourceName] = Field(
        default=None, exclude_if=lambda value: value is None,
        description="宿主写入的注册来源名称，未声明时使用来源标识，仅供展示",
    )
    page_url: _DisplayUrl = Field(
        default=None, exclude_if=lambda value: value is None,
        description="来源的公开 HTTPS 原始页面，缺省或不合规时省略",
    )
    thumbnail_url: _DisplayUrl = Field(
        default=None, exclude_if=lambda value: value is None,
        description="来源的公开 HTTPS 缩略图，缺省或不合规时省略",
    )
    duration_seconds: Optional[PositiveInt] = Field(default=None, description="时长，单位为秒，未知时留空")
    resolution: Optional[_Text] = Field(default=None, description="画面分辨率，例如 1080p，未知时留空")
    attributes: dict[str, JsonData] = Field(default_factory=dict, description="由资源类型声明约束的扩展属性")
    registration_id: Optional[_Text] = Field(
        default=None, exclude_if=lambda value: value is None,
        description="宿主写入的来源注册批次，重载后须重新检索，不能作为授权凭据",
    )
    can_download: bool = Field(
        default=False, exclude_if=lambda value: not value,
        description="检索时宿主可为该候选提供电影或单集下载入口，仅作展示，不代表用户有权下载",
    )


class ResourceType(_Contract):
    """
    一类资源的显示名称与属性声明。属性模型保留在进程内，跨进程只传输其 JSON Schema。
    """

    type_id: _Identifier = Field(..., description="全局唯一的资源类型标识")
    name: _Text = Field(..., description="展示给用户的类型名称")
    attributes: type[ResourceSchema] = Field(default=ResourceSchema, description="专有属性的校验模型类")

    def validate_resource(self, resource: Resource) -> Resource:
        """
        核对类型并严格校验属性，不改变原始候选。

        :param resource: 搜索源提供的候选
        :return: 具有默认属性值的独立候选
        :raises ValueError: 类型不匹配或属性不符合声明
        """
        candidate = Resource.model_validate(resource)
        if candidate.type_id != self.type_id:
            raise ValueError("候选与声明的资源类型不一致")
        attributes = self.attributes.model_validate(candidate.attributes, strict=True, extra="forbid")
        # 插件可自定义序列化器，再次校验以确保导出的是合法属性字典。
        serialized = attributes.model_dump(mode="json", by_alias=True)
        return Resource.model_validate({**candidate.model_dump(exclude={"attributes"}), "attributes": serialized})


class AcquisitionRequest(_Contract):
    """
    一次经宿主授权的资源获取请求。重试时复用请求标识，获取方据此避免重复交付。
    """

    request_id: _Text = Field(..., description="宿主分配的本次请求幂等标识")
    resource: Resource = Field(..., description="宿主已按类型声明校验的资源候选")
    staging_dir: Optional[_Text] = Field(default=None, description="宿主仅为本次同步交付分配的私有暂存目录")


class AcquisitionStatus(StrEnum):
    """
    获取方对本次提交的回执，不代表宿主已完成整理或订阅。
    """

    # 异步任务已受理，后续按任务标识查询。
    ACCEPTED = "accepted"
    # 文件已交付宿主暂存区，等待宿主核实。
    COMPLETED = "completed"
    # 获取失败，不应计入订阅进度。
    FAILED = "failed"


class AcquisitionResult(_Contract):
    """
    获取回执。受理、完成、失败分别只允许返回任务编号、暂存文件、错误信息。

    路径只做语法检查。宿主整理前仍须检查真实文件、符号链接及暂存区边界。
    """

    status: AcquisitionStatus = Field(..., strict=False, description="获取方报告的受理、完成或失败状态")
    task_id: Optional[_Text] = Field(default=None, description="异步受理时返回的真实任务标识")
    files: tuple[_Text, ...] = Field(default=(), description="交付文件相对本次暂存目录的路径，使用正斜线分隔")
    error: Optional[_Text] = Field(default=None, description="失败时展示的脱敏原因")

    @model_validator(mode="after")
    def _check_result(self) -> Self:
        """
        检查状态和载荷一一对应。禁止重复文件、绝对路径、盘符、网址及目录跳转。
        """
        supplied = (self.task_id is not None, bool(self.files), self.error is not None)
        expected = (
            self.status == AcquisitionStatus.ACCEPTED,
            self.status == AcquisitionStatus.COMPLETED,
            self.status == AcquisitionStatus.FAILED,
        )
        if supplied != expected:
            raise ValueError("获取回执与状态不一致")
        if len(self.files) != len(set(self.files)):
            raise ValueError("交付文件不能重复")
        for path in self.files:
            if ":" in path or "\\" in path or any(part in {"", ".", ".."} for part in path.split("/")):
                raise ValueError("交付文件必须使用暂存区内的相对路径")
        return self


@runtime_checkable
class ResourceSource(Protocol):
    """
    搜索源异步检索资源，仅提供候选，不写入媒体库。

    可额外声明字符串属性 ``source_name`` 作为公开名称，宿主在注册时读取，缺省时使用来源标识。
    可选的异步方法 ``search_author(request, author_id)`` 只检索本次目标季中该发布作者的候选。
    可选的异步方法 ``search_playlist(request, playlist_id, known_ids)`` 只补充指定列表中尚未收录的候选。
    ``known_ids`` 为本次快照中该列表已有资源编号的元组。列表还有未读取的候选时在返回的列表上标记可继续。
    可额外实现同签名的异步方法 ``search_subscription``，只返回适合自动交付的明确匹配结果。
    未实现时不参与订阅，手动检索不会因此触发自动获取。
    可额外实现异步方法 ``search_group_subscription(request, kind, group_id)``。请求范围是指定季的本轮缺集。
    kind 为 author 或 playlist，返回的每条候选都要携带真实发布者或列表成员关系，不得回退到其他范围。
    """

    @property
    def source_id(self) -> str:
        """
        :return: 搜索源的全局稳定标识
        """
        ...

    @property
    def type_ids(self) -> tuple[str, ...]:
        """
        :return: 此来源可以提供的资源类型标识
        """
        ...

    async def search(self, request: SearchRequest) -> Sequence[Resource]:
        """
        按请求检索本来源的候选。

        :param request: 关键词及已知的媒体、季集信息
        :return: 标有本来源和已声明类型的候选，未命中时为空序列
        """
        ...


@runtime_checkable
class AcquisitionProvider(Protocol):
    """
    按已声明的获取方式交付资源，宿主负责授权、整理和订阅状态。
    """

    @property
    def provider_id(self) -> str:
        """
        :return: 获取方的全局稳定标识
        """
        ...

    @property
    def type_ids(self) -> tuple[str, ...]:
        """
        :return: 此获取方支持的资源类型标识
        """
        ...

    async def acquire(self, request: AcquisitionRequest) -> AcquisitionResult:
        """
        处理已授权的获取请求，同一请求重试不得重复创建任务或文件。

        :param request: 资源候选及宿主分配的请求标识
        :return: 异步任务受理、文件交付或失败回执
        """
        ...


@runtime_checkable
class StagedAcquisitionProvider(AcquisitionProvider, Protocol):
    """
    同步交付文件的获取方。插件只写私有暂存目录，宿主核对文件和历史后通知结算。
    """

    @property
    def library_root(self) -> str:
        """
        :return: 插件已配置的本地媒体库绝对路径，不得从候选或请求展示字段读取
        """
        ...

    async def finalize(
        self, request: AcquisitionRequest, *, committed: bool, destination: Optional[str] = None,
    ) -> None:
        """
        结束一次交付。失败时只释放本次未提交状态，不得撤销既有播放凭据。

        :param request: 同一次获取请求，重复提交时请求标识不变
        :param committed: 宿主已核实文件及历史，可提交播放绑定
        :param destination: 仅确认单集时传入已核实的绝对目标路径，用于绑定播放来源
        :raises Exception: 持久化失败时通知宿主，本次不能报告成功
        """
        ...


@dataclass(frozen=True, slots=True)
class ResourceCapabilities:
    """
    一个插件或内置模块提供的资源能力声明，空元组表示未提供此项能力。

    :param types: 此扩展定义的资源类型
    :param sources: 可提供候选的搜索源
    :param providers: 可交付资源的获取方
    """

    types: tuple[ResourceType, ...] = ()
    sources: tuple[ResourceSource, ...] = ()
    providers: tuple[AcquisitionProvider, ...] = ()
