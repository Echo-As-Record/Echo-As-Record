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

配对手机可分别上传 `recording_audio` 和 `gps_points`；两条路线都可独立收件、分派和重试。`dispatched` 表示下游已持久接手；识别、归属和提取各有自己的处理状态。网页和旧手机上传走原有协议。服务端主动采集可显式让 LibreChat 的单轮完整导出、旧 Ear 的选定 Evidence 使用同一个持久收件机制；各入口按部署配置单独开启，旧任务留在原队列。
