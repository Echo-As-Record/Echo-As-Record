---
audience: human
doc-type: reference
---

# 源材料收件与分派

服务端基础模块，不是一个采集模块。它对可信传输层交来的来源、材料元数据和原始字节分派、持久收件并提供幂等回执。它不识别音频、不写业务时序记录，也不改变存储与事件的所有权。

- 职责边界：[渠道扩展设计](../../../docs/design/channel-extensions.md#采集与收件的边界)。
- 手机直连与中继：[手机协议](../../../docs/modules/phone-client-protocol.md#11-独立源材料上传服务端可选)。
- 元数据：[JSON Schema](../../../contracts/source-material/source-material-v1.schema.json)。
- 部署者的隔离验证和回退边界：[收件配置与验收](ai-docs/operation.md)。

配对手机可分别上传 `recording_audio` 和 `gps_points`；两条路线都可独立收件、分派和重试。`dispatched` 是下游已持久接手，不是识别、归属或提取完成。网页和旧手机上传仍走原有协议。服务端主动采集可显式让 LibreChat 的单轮完整导出、旧 Ear 的选定 Evidence 使用同一个持久收件机制；默认入口不变，不会启动或重放旧任务。
