---
audience: human
doc-type: reference
generated-by: Claude (AI)
generated-at: 2026-11-11
based-on: 重构基线 10f8d0d 的 modules/preprocessing/attribution、Storage core 轮廓与 tools/mvp_worker.py；设计 v1.2、信号补充和渠道扩展设计
---

# 录音与位置预处理共享的归属实现

归属是人物、地点、参考和归属关系的唯一写者。它把声纹归到人物、GPS 点归到地点，处理归属反馈并响应所属类型的重判请求。不识别原始音频，不接收 GPS 上传，不把逆地理编码地址当成 `place`。结果和完整依赖经存储提交；用户纠正或确认过的归属不被自动重判推翻。

- **了解职责**：[归属设计](../../../docs/design/design-v1.2.md#61-新数据mvp)、[处理条件与完成记录](../../../docs/design/signals-supplement.md#4-重判完成上游等待与持续输入)、[录音与位置的预处理边界](../../../docs/design/channel-extensions.md#录音与位置信息分开预处理)、[归属工作分解](../../../docs/design/work-breakdown-v1.2.md)。
- **接入与维护**：[实现、配置与测试](ai-docs/implementation.md)、[预处理输入格式](../adapters/ai-docs/payloads.md)、[API反馈接口](../../core/api/README.md#34-接口一览)。
- **尚未采纳**：[本人声音模型与按需识别](../../../docs/proposals/attribution-self-model-and-lazy-identity.md)、[归属与活动提取设计纲领与交接](../../../docs/proposals/attribution-extraction-outline.md)可供讨论，不是当前操作指南或产品决定。

## 代码基线 `10f8d0d`

- **录音与位置输入**：新 `voiceprint`、`gps_point` 走各自的类型校验与规划入口，仍共享现有归属写者、围栏及消费者。暂停网页收件不暂停归属，也不关闭旧 Ear 等其他来源。未知声纹新建未命名人物；匹配不到的 GPS 归全局唯一未知地点。声音旧配置逐参考匹配，显式给齐参数才启用按人聚合与分差；GPS 距离阈值也必须显式配置。实现有匹配测试，不等于阈值已校准或达到 D2 指标。
- **反馈与重判**：支持纠正、确认、增删参考、改名和 `create_place`。创建地点用明确选取的 GPS，原子更新参考和归属，拒绝受保护归属。API只读归属写的 `attribution_feedback_result`；入队不是完成。不变的重判也刷新依赖并提交完成记录。
- **范围**：`reattribute_range` 返回 `unsupported_command`，不排后台任务；未做空人物整体替代、提示数据及授权的历史缺失归属补扫。只读页面不会触发这些操作。未采纳提案不改变这些行为。

## 运行前提

`AttributionService.business()` 不接受未具备归属类型与能力的 `DEFAULT_REGISTRY`。新空库可显式采用存储的 [core 轮廓与专用身份](../../core/storage/ai-docs/deployment.md)；不自动升级旧库或补授权。可信 Linux worker 的启动与健康检查见[运行约束](ai-docs/implementation.md#14-运行约束)。必须保留私有 journal 和同一部署命名空间；已有 WAL、权限不符或未知结果不能靠清空日志解决。此处只说明仓库能力，不宣称任何实例已上线或通过生产验收。
