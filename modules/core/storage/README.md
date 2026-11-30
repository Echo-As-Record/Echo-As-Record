---
audience: human
doc-type: reference
---

# 存储与事件

独立存储服务，负责统一读写、版本、去重、依赖与权限、事件基础设施及动态模块管理。只消费自身管理反馈，不承担归属、提取或传播调度业务。

- [职责与接口目标](../../../docs/modules/storage.md)
- [已确认决定](../../../docs/decisions/mvp-confirmed-decisions.md)
- [动态插件 MVP](../../../docs/design/plugins-mvp.md)
- [SDK 与服务接口](ai-docs/interface.md)（读写、消费者、管理反馈、重判完成与历史交接）
- [持久化与 Relay 工程指南](ai-docs/persistent-service-plan.md)（事务、授权、回执、快照、总线）
- [隔离部署指南](ai-docs/deployment.md)（Compose、显式初始化、健康检查、备份交接；非生产运行手册）

## 结果页周覆盖

只读的 `POST /v1/coverage/week` 供API批量取得最多七个日期区间的 5 分钟占用格。存储按当前读授权聚合录音、转写、可选聊天事件和未整体替代的活动；不返回对象标识、逐条时间或正文，不写记录或发事件。活动覆盖复用普通查询的因果来源可见性。接口不需要迁移；API的调用及占用格语义见[结果页](../api/README.md#只读活动与笔记)。

## 可选渠道证据入库

`POST /v1/source-evidence` 接受[证据提交](../../../contracts/records/source-evidence-submission.schema.json)。此入口默认关闭：须由部署方注册核心原始类型 `source_evidence`，并逐一批准输入模块和凭据主体。存储 是唯一写入方，以该主体的受信模块名作为 `source.channel`，不接受请求方填写渠道或入库时间。普通批次不能写此类型；输入授权不等于查询或订阅授权。

同一渠道、`source_id`、`revision` 下，业务时间和完整载荷（包括 `kind`、`text`、`context`）相同则返回原记录；有差异则拒绝，不改记录、不发事件。不同渠道不去重；新的修订号追加独立原始记录，旧记录仍可读，原始记录 `version` 均为 1。同一渠道和 `source_id` 的事件时间区间不得跨修订改变。`context` 与 `text` 按提交值保存；存储 不推断活动或验证文本所述是否真实。见[启用和调用步骤](ai-docs/interface.md#可选渠道证据入库)。

## 实现与部署边界

- 内存实现用于开发与测试；独立 PostgreSQL 服务通过 `/v1` 与同步 `RemoteStorageClient` 提供可信授权、写入批次、请求 ID 重放和有界快照。业务写入与 Outbox 同事务提交；Relay 投递到 JetStream，再由存储代理持久消费者。投递为有限去重的至少一次，不保证恰好一次。
- 管理动作经API提交反馈、由存储处理，受理不等于生效；应急 `AuthOperator` 不是日常管理入口。存储提供调度权威、重判完成索引和插件历史交接接口；依赖分析已有[实时远程调度](../dependency/README.md)，但尚未接入存储的历史分配。
- 默认登记与新空库的 opt-in 核心轮廓不同；后者启用特定类型的强制依赖与重判、为依赖分析提供严格覆盖检查。不能对已有库用 `bootstrap-core` 升级。普通启动不迁移；配置与命令见[部署指南](ai-docs/deployment.md)。
- 隔离部署与备份测试不等于生产验证。全局写闸限制并发；JetStream 流满时拒收新消息，Outbox 持续重试；没有自动流清理或调用正文 TTL。生产容量、保留、升级及恢复流程不由本页承诺。
