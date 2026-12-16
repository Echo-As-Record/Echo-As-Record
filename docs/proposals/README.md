---
audience: human
doc-type: guide
---

# 专题决策与待评审提案

专题状态以各文件的 `status` 为准：`accepted` 记载已采纳的决定，`proposed` 收录待评审的方案。现行规则以已采纳设计为准；实现情况查对应模块。通用决策查[确认索引](../decisions/mvp-confirmed-decisions.md)。

## 已采纳的专题参考

- [存储 P0 契约](storage-p0-contracts.md)：字段依赖、能力登记与批末检查。
- [独立手机采集](phone-recorder-extraction.md)：拆出手机录音链路。实际互操作见[手机协议](../modules/phone-client-protocol.md)。
- [GPS 逆地理编码](gps-reverse-geocoding.md)：把地图地名与楼宇保留为原始证据；地点归属仍由归属模块负责。
- [服务器部署与计算服务](server-deployment-and-inference.md)：计算服务 `inference` 归基础设施，默认在服务器、可本地部署；网页上传直发收件；手机与电脑联动方向。

- [按字段查询的索引](declared-field-index.md)：方案 A 已采纳，类型登记声明、存储异步维护。

## 待评审

| 主题 | 入口 |
|---|---|
| 架构演进 | [Ear 渐进式重构路线图](incremental-refactor.md) |
| 部署与发行 | [纯 Compose 与自包含 Linux 包](portable-distributions.md) |
| 设备上传 | [手机录音只走两条上传通道](phone-upload-channels.md) |
| 手机音频 | [内录与麦克风分轨收件、外放串音处理](phone-audio.md) |
| 设备配对 | [设备配对只依赖 EarLink](earlink-only-pairing.md) |
| 长录音转写 | [同一录音内的窗口并行](asr-window-parallelism.md) |
| 采集和输入 | [ASR 用户词表](asr-user-glossary.md)、[转写纠错](transcript-correction.md)、[微信来源](wechat-source-adapter.md) |
| 归属和记忆 | [归属与活动提取 设计纲领](attribution-extraction-outline.md)、[本人声音与按需识别](attribution-self-model-and-lazy-identity.md)、[人物合并](person-merge-mvp.md)、[人物记忆](person-memory.md)、[地点命名](place-names-editable.md) |
| 提取和结果 | [活动重要性](activity-assessment.md)、[提取结果复核](extraction-result-audit.md)、[有效时间投影](effective-time-projection.md) |
| 接口和基础设施 | [依赖调度接口](dependency-scheduler-interfaces.md)、[Codex 网关备选](llm-gateway-codex-provider.md)、[只读优先 MCP](mcp-interface.md) |
