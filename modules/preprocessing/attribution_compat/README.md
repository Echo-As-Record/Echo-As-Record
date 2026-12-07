---
audience: human
doc-type: reference
generated-by: Claude (AI)
generated-at: 2026-11-11
based-on: 基线 05354d3 及录音、位置归属拆分；Storage core 轮廓与 tools/mvp_worker.py；设计 v1.2、信号补充和渠道扩展设计
---

# 旧版统一归属写者（兼容与恢复）

本页只描述采用旧统一写者的存储轮廓。分域轮廓由录音和位置模块分别写入；不能通过同时启动新旧消费者迁移存量库。新建账号、旧库适用范围、离线演练、切换和回退条件见[写者交接说明](ai-docs/cutover.md)。

在旧轮廓下，`ear-attribution` 是录音、位置预处理共用的私有 Python 运行库。[录音侧](../recording/README.md)负责声纹匹配，[位置侧](../location/README.md)负责 GPS 匹配和显式创建地点；`attribution` 存储身份仍是人物、地点、参考和归属关系的唯一写者。它把声纹归到人物、GPS 点归到地点，处理归属反馈并响应所属类型的重判请求。输入为预处理后的声纹与 GPS 点；逆地理编码地址属于独立的原始证据。结果和完整依赖经存储提交；自动重判保留用户纠正或确认过的归属。

- **了解职责**：[归属设计](../../../docs/design/design-v1.2.md#61-新数据mvp)、[处理条件与完成记录](../../../docs/design/signals-supplement.md#4-重判完成上游等待与持续输入)、[录音与位置的预处理边界](../../../docs/design/channel-extensions.md#录音与位置信息分开预处理)、[归属工作分解](../../../docs/design/work-breakdown-v1.2.md)。
- **接入与维护**：[实现、配置与测试](ai-docs/implementation.md)、[API反馈接口](../../core/api/README.md#34-接口一览)。
- **尚未采纳**：[本人声音模型与按需识别](../../../docs/proposals/attribution-self-model-and-lazy-identity.md)、[归属与活动提取设计纲领与交接](../../../docs/proposals/attribution-extraction-outline.md)。

## 实现范围

- **录音与位置输入**：新 `voiceprint`、`gps_point` 走各自的类型校验与规划入口，仍共享现有归属写者、围栏及消费者。暂停网页收件时，归属消费者和旧 Ear 等其他来源继续独立运行。未知声纹新建未命名人物；匹配不到的 GPS 归全局唯一未知地点。声音旧配置逐参考匹配，显式给齐参数才启用按人聚合与分差；GPS 距离阈值也必须显式配置。匹配逻辑已有测试；阈值和 D2 指标须在目标环境单独校准、验收。
- **反馈与重判**：支持纠正、确认、增删参考、改名和 `create_place`。创建地点用明确选取的 GPS，原子更新参考和归属，拒绝受保护归属。以归属写入的 `attribution_feedback_result` 确认反馈处理结果，API 只读该回执。归属结果相同的重判也刷新依赖并提交完成记录。
- **范围**：`reattribute_range` 写入 `rejected` 回执，错误码为 `unsupported_command`，并且不排补扫任务。空人物整体替代、提示数据和经授权的历史缺失归属补扫尚未实现。

## 运行前提

`AttributionService.business()` 要求登记表具备归属类型与能力，仅使用 `DEFAULT_REGISTRY` 时会拒绝启动。新空库可显式采用存储的 [core 轮廓与专用身份](../../core/storage/ai-docs/deployment.md)；旧库升级与授权须显式办理。可信 Linux worker 的启动与健康检查见[运行约束](ai-docs/implementation.md#14-运行约束)。必须保留私有 journal 和同一部署命名空间；发现 WAL、权限不符或未知结果时，保留日志原样供运维核查。
