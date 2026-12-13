---
audience: human
doc-type: reference
---

# 源材料收件与分派

服务端基础模块，负责对可信传输层交来的来源、材料元数据和原始字节做持久收件和分派，并提供幂等回执。采集、识别与业务记录写入由各自的所属模块负责。

[`ingest`](../ingest/README.md) 管手机传输和旧协议；服务端采集器也可将材料交给本模块，复用持久收件与分派。

- 职责边界：[渠道扩展设计](../../../docs/design/channel-extensions.md#采集与收件的边界)。
- 手机直连与中继：[手机协议](../../../docs/modules/phone-client-protocol.md#11-独立源材料上传服务端可选)。
- 元数据：[JSON Schema](../../../contracts/source-material/source-material-v1.schema.json)。
- 部署者的隔离验证和回退边界：[收件配置与验收](ai-docs/operation.md)。

配对手机可分别上传 `recording_audio` 和 `gps_points`；两条路线都可独立收件、分派和重试。`dispatched` 表示下游已持久接手；识别、归属和提取各有自己的处理状态。网页和旧手机上传走原有协议。

## 原件管理

`Inbox` 的原件能力只依赖通用材料契约，不做识别。服务端用 `OriginalScope(prefix=..., kinds=(...,))` 选择保留的来源前缀和类型，创建、重新打开及分派时须注入相同的 `original_scope`。这是可信保留配置，不能来自客户端，也不能替代账号来源校验。

没有处理器时，可信接收方在核验来源和格式版本后可调用 `store_original(source, material, stream, size=..., sha256=..., max_bytes=...)`。限额来自服务端。此操作复用收件校验、去重和原子保存，`dispatched` 表示原件库已持久接手，不会生成处理任务。该入口不替代现有队列的路由授权；未匹配路由的旧上传不会自动转入原件库。

默认设备策略下，仅 `phone:` 和 `desktop:` 来源的 `recording_audio` 在本地或远端确认分派后继续保留收件原件。明确拒绝仍清空载荷；其他材料和入口沿用原有生命周期。旧回执已清空的原件不补建，收件表结构与重传规则不变。

- `Inbox.open_existing(root)` 只打开已有的非绑定收件箱，不创建、不迁移。绑定库仍须 `Inbox.open_bound(root, binding)`。访问前由服务验证账号并提供其允许的来源集合；仅在 portable 账号适配器已在同一事务中校验全库来源时允许传 `sources=None`。
- `Inbox.originals(request, sources=...)` 使用 [OriginalRequest](src/ear_materials/originals.py)。列表只显示仍有原件的 `accepted` 和 `dispatched` 材料，按采集时间、回执 ID 从新到旧排列。可按来源、类型精确筛选，下一页沿用相同筛选和 `next_before`；删除上一页末项不影响翻页。详情和分块读取均使用回执 ID；分块按零基字节偏移与精确长度读取，返回 Base64，越界拒绝。
- portable 完整版对设备录音使用本地引用交接：`deliver_once` 的处理函数确认使用引用后返回 `hold`。与 `dispatched` 同事务标记保留；处理器读取须匹配目标、来源、回执、长度和摘要。没有已启用的接收方时仍需先通过设备路由授权，随后仅归档，不把未授权格式当作兜底输入。
- `delete` 仅清空已分派且不再被占用的材料的收件载荷，重复删除成功；待投递或投递中的 `accepted` 返回冲突。回执与去重信息保留，同一输入重传不会恢复原件。此操作不删除设备、副本、下游录音或业务记录，也不代表安全擦除。
