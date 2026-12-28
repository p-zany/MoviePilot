# RFC 0001 · 可注册的资源类型、搜索源与获取方式

状态为本地草案。公共入口为 [app.sdk.resources](../../app/sdk/resources.py)，契约版本为 `RESOURCE_EXTENSION_API_VERSION = 1`。本文约定插件如何描述候选及回执。原生搜索、下载和订阅尚未调用这套接口。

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

### 交付与结算

`ResourceSource.search(SearchRequest)` 异步返回候选序列，空序列表示未命中。只有宿主批准的手动操作或订阅任务才可调用 `AcquisitionProvider.acquire(AcquisitionRequest)`。提供者按请求标识保证幂等。回执 `AcquisitionResult` 的三种载荷互斥。

| 状态 | 必需载荷 | 宿主应如何处理 |
| --- | --- | --- |
| `accepted` | 真实的 `task_id` | 跟踪异步任务，等待后续确认 |
| `completed` | 非空且去重的 `files` | 核实本次暂存目录中的实际文件，再调用整理 |
| `failed` | 脱敏的 `error` | 保留失败原因，禁止结算成功 |

文件名使用正斜线分隔的相对路径。模型只校验文本。宿主必须另行确认暂存目录归属、文件存在性、符号链接和真实路径边界。不得将凭据、Cookie、签名直链或原始异常放入候选、回执及日志。任何回执均不能单独证明已入库或已满足订阅。

### 注册、重载和故障

启用后读取声明。注册表在锁外检查声明，在锁内检查冲突并整批替换。直接替换失败时旧记录保持不变。插件重新初始化或停止时，宿主先撤销旧实例能力。若新声明无效，不回退到失效实例，不影响其他插件。调用方不得跨重载缓存提供者。

## 兼容边界与待决问题

现有 BT/PT 和下载历史行为保持原样。插件仓库格式、数据库、HTTP 接口、前端不变。[双来源示例与契约测试](../../tests/contracts/compatibility/test_sdk_resources.py)使用模拟提供者。[注册测试](../../tests/runtime/plugin/test_resource_registry.py)与[生命周期测试](../../tests/runtime/plugin/test_plugin_lifecycle_status.py)覆盖冲突、停用、重载和失败隔离。

正式调度需要进一步确定跨插件共享类型的归属、多获取方选择规则、暂存目录如何授予、异步任务恢复、部分集数核实及运行中插件重载的并发边界。变更回执语义或移除必需字段时须显式评估契约版本兼容性。
