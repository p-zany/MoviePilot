# RFC 0001 · 可注册的资源类型、搜索源与获取方式

状态为本地草案。公共入口为 [app.sdk.resources](../../app/sdk/resources.py)，契约版本为 `RESOURCE_EXTENSION_API_VERSION = 1`。本文约定插件如何描述候选及回执。手动搜索支持多来源候选。网页管理员可以提交单部电影的同步 STRM 交付。种子下载与订阅沿用原流程。

## 问题

同一部电影可能有种子和在线版本。种子提交给下载器后可能仍需等待数小时，在线视频插件可以立即生成 STRM。用户需要在同一处比较版本，宿主需要知道任务是否已受理、交付了哪些文件、能否进入整理。

现有 [ResourceDownload 与 ResourceSubmit](../../app/schemas/event.py) 分别用于准备和提交阶段的干预。取消下载不能表达成功交付。[批量下载](../../app/chain/download/batch.py) 还可能提前读取种子核对集数。只包装单次下载入口容易遗漏批量路径和下载历史。保留这些事件的原有语义，将资源描述与交付结果分别建模。

## 决策

1. 复用现有插件安装、配置和生命周期。插件可以实现 [get_capabilities](../../app/sdk/plugin/base.py)，一次返回一个 `ResourceCapabilities`。缺省返回 `None`。已有插件不需要迁移。
2. [领域模型](../../app/domain/resources.py)定义协议与值对象。SDK 负责公开导入路径。内置模块可以实现同一协议，保持原有装载方式。宿主实现不反向导入 SDK。
3. [注册表](../../app/runtime/extensions/plugin/resources.py)按插件实例管理声明。搜索只返回候选。宿主决定用户授权、订阅规则、选择获取方和整理结果。插件不得借助展示字段选择任意下载地址或文件系统路径。

### 三种身份

| 对象 | 标识 | 用途 |
| --- | --- | --- |
| 媒体 | `media_source, media_type, media_id` | 三项同时提供或同时省略。同片不同版本共享媒体身份 |
| 候选 | `type_id, source_id, resource_id` | 来源内编号可以相同。跨来源保留不同候选，播放地址变化不改变身份 |
| 获取 | `request_id` | 由宿主签发，同一操作重试复用。异步下载器的 `task_id` 独立保存 |

`season=0` 表示特别篇。指定集号时必须指定季，集号为互不重复的正整数。空集号表示未指定，不能据此认定整季已交付。

### 声明与校验

类型、搜索源、获取方各有独立的标识空间。标识使用小写字母开头的分段名，段内允许小写字母、数字、下划线和连字符，以点分段，总长至多 128。建议使用稳定的领域前缀。v1 要求搜索源与获取方引用同批声明的类型，以免其它插件停用时留下无效引用。

以下示例展示一个只声明类型的插件片段。实现搜索和获取后，分别在 `sources` 和 `providers` 元组中返回实现协议的实例。

```python
from pydantic import Field
from app.sdk.resources import ResourceCapabilities, ResourceSchema, ResourceType


class VideoAttributes(ResourceSchema):
    channel: str = Field(min_length=1, description="发布频道")
    verified: bool = Field(default=False, description="频道是否已认证")


VIDEO = ResourceType(type_id="video.clip", name="在线视频", attributes=VideoAttributes)


def get_capabilities(self) -> ResourceCapabilities:
    return ResourceCapabilities(types=(VIDEO,))
```

时长和分辨率属于通用字段。频道等专有字段由 `ResourceSchema` 子类声明。通过 `VIDEO.attributes.model_json_schema()` 读取描述。构造 `Resource` 只检查通用结构，使用 `VIDEO.validate_resource(candidate)` 核对类型和扩展字段，并使用返回的副本。来源和获取方都必须声明相应类型，宿主还须检查候选的来源与本次调用一致。客户端回传的展示数据不能充当授权凭证。

### 原生多来源检索

[调度器](../../app/chain/search/resources.py)复用插件管理器持有的注册表。媒体详情搜索传入主标题、来源、类型、编号和所选季号，以及可用的年份、原名、英文名、导演和片长。媒体来源和类型使用宿主枚举的值，例如 `themoviedb` 和 `电影`。普通标题查询只传入关键词。指定站点、来源续页、音乐、字幕和订阅不调度扩展源。

原有 BT/PT 和种子插件先完成站点检索、别名回退、过滤与排序。启用资源搜索源后，内置适配器将保留的种子投影为 `bt.torrent`，来源为 `builtin.bt`。两项标识由宿主保留。候选编号由站点编号和原有去重键的摘要生成，不依赖临时下载地址。无法投影时仍保留原种子。

同一轮扩展检索最多并发调用四个来源，每个来源的 20 秒协作式超时包含排队时间。来源须自行限制阻塞工作与子进程。每次检索按注册顺序合并，保留来源内的顺序。来源失败或超时不影响其他来源。调用方取消会传给在途查询。等待名额、来源返回和最终合并时都要核对注册快照，已撤销和重载前的结果作废。

宿主按本次调用的来源、声明类型、扩展属性、媒体身份与指定季号逐条校验。类型、来源、来源内编号相同的候选只保留首条。不同版本和不同来源的同一编号各自保留。宿主拒绝常见凭据字段与包含传输地址的候选，来源仍须只提供可公开展示的数据。结果结构和用户缓存见[搜索接口](../mcp-api.md#多来源资源搜索)。

宿主覆盖插件自报的 `registration_id` 和 `can_download`。只有 TMDb 单部电影详情搜索中，候选满足电影下载请求的身份约束且本次注册有唯一匹配的同步交付方时，才返回 `can_download=true`。缺省时按只读展示扩展候选。该提示与账号权限无关，客户端不应将其回传。内置种子继续沿用原有下载选项。

### 交付与结算

`ResourceSource.search(SearchRequest)` 异步返回候选序列，空序列表示未命中。只有宿主批准的手动操作或订阅任务才可调用 `AcquisitionProvider.acquire(AcquisitionRequest)`。提供者按请求标识保证幂等。回执 `AcquisitionResult` 的三种载荷互斥。

| 状态 | 必需载荷 | 宿主应如何处理 |
| --- | --- | --- |
| `accepted` | 真实的 `task_id` | 跟踪异步任务，等待后续确认 |
| `completed` | 非空且去重的 `files` | 核实本次暂存目录中的实际文件，再调用整理 |
| `failed` | 脱敏的 `error` | 保留失败原因，禁止结算成功 |

文件名使用正斜线分隔的相对路径。模型只校验文本。宿主必须另行确认暂存目录归属、文件存在性、符号链接和真实路径边界。不得将凭据、Cookie、签名直链或原始异常放入候选、回执及日志。任何回执均不能单独证明已入库或已满足订阅。

### 单部电影的同步交付

[获取调度](../../app/chain/download/acquisition.py)仅接受[资源下载接口](../mcp-api.md#电影资源下载)核准的选择。在本人的最近搜索快照中恢复电影与候选，校验来源、类型、扩展字段和宿主写入的 `registration_id`。注册批次随来源重载而改变。不同进程的注册批次互不通用，搜索和提交需要命中同一个有效实例。客户端无权传入注册批次或覆盖快照字段。

同一次注册中的资源类型只能有一个匹配的获取方。实现 `StagedAcquisitionProvider` 的插件提供配置好的 `library_root` 和两个异步方法。

1. `acquire(request)` 向宿主分配的私有目录 `request.staging_dir` 独占写入一个 STRM。返回 `completed` 和一个相对文件名。每次重试分配新目录，`request_id` 不变。获取方不能自行整理或将播放凭据放入回执。
2. [交付核验](../../app/chain/download/delivery.py)检查真实文件、链接和目标边界。宿主按 TMDb 身份重新识别电影，预览并执行本地复制，禁止覆盖。核对文件内容和成功整理历史后，才用 `resource:<request_id>` 关联该记录，避免触发种子下载器的任务完成回写。
3. `finalize(request, committed=True)` 在核验后使新播放授权生效。提交失败必须抛出异常。未确认的交付通过 `committed=False` 释放临时状态。插件应保留同一请求重试所需的信息，不能因撤销本次操作而删除已有文件或吊销已有授权。
4. 宿主登记下载历史和最终 STRM 的单文件索引。再次提交时复核归属、已整理的原目标、内容和历史。已有文件冲突或用户编辑时停止操作。文件复制、凭据存储和历史登记分步完成，失败时可能已存在整理记录，应优先核对后重试。临时目录随本次操作释放。

### 注册、重载和故障

启用后读取声明。注册表在锁外检查声明，在锁内检查冲突并整批替换。直接替换失败时旧记录保持不变。插件重新初始化或停止时，宿主先撤销旧实例能力。若新声明无效，不回退到失效实例，不影响其他插件。调用方不得跨重载缓存提供者。

## 兼容边界与待决问题

现有 BT/PT 和下载历史行为保持原样。插件仓库格式和数据库表结构不变。原有 HTTP 路径保留。消费搜索结果的客户端需要识别可选的 `resource` 字段，并允许 `torrent_info` 为空。[双来源示例与契约测试](../../tests/contracts/compatibility/test_sdk_resources.py)使用模拟提供者。[注册测试](../../tests/runtime/plugin/test_resource_registry.py)与[生命周期测试](../../tests/runtime/plugin/test_plugin_lifecycle_status.py)覆盖冲突、停用、重载和失败隔离。

当前不支持跨插件共享类型、多获取方选择、异步任务恢复和剧集获取。变更回执语义或移除必需字段时须显式评估契约版本兼容性。
