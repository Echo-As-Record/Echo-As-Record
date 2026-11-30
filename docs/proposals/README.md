---
audience: human
doc-type: guide
---

# 专题决策与待评审提案

以文件自身的 `status` 为准。`accepted` 的专题仍提供有效决定；`proposed` 是待评审的方案，不代表代码完全没有类似能力，也不覆盖现行设计。通用决策查[确认索引](../decisions/mvp-confirmed-decisions.md)。

## 已采纳的专题参考

- [存储 P0 契约](storage-p0-contracts.md)：字段依赖、能力登记与批末检查。
- [独立手机采集](phone-recorder-extraction.md)：拆出手机录音链路。实际互操作见[手机协议](../modules/phone-client-protocol.md)。
- [GPS 逆地理编码](gps-reverse-geocoding.md)：怎样把地名与楼宇作为证据保留，不代替地点归属。

## 待评审

| 主题 | 入口 |
|---|---|
| 采集和输入 | [ASR 用户词表](asr-user-glossary.md)、[转写纠错](transcript-correction.md)、[微信来源](wechat-source-adapter.md) |
| 归属和记忆 | [归属与活动提取 设计纲领](attribution-extraction-outline.md)、[本人声音与按需识别](attribution-self-model-and-lazy-identity.md)、[人物合并](person-merge-mvp.md)、[人物记忆](person-memory.md)、[地点命名](place-names-editable.md) |
| 提取和结果 | [活动重要性](activity-assessment.md)、[提取结果复核](extraction-result-audit.md)、[有效时间投影](effective-time-projection.md) |
| 接口和基础设施 | [依赖调度接口](dependency-scheduler-interfaces.md)、[Codex 网关备选](llm-gateway-codex-provider.md)、[只读优先 MCP](mcp-interface.md) |
