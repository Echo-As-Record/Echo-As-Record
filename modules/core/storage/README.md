---
audience: human
doc-type: reference
---

# 存储与事件

独立存储服务，负责统一读写、版本、去重、依赖与权限、事件基础设施及动态模块管理。存储消费自己的管理反馈；归属、提取由各业务模块处理。普通写入可选择登记来源，存储保留显式登记的校验、历史和读权限，不自动传播重判。

- [职责与接口目标](../../../docs/modules/storage.md)
- [已确认决定](../../../docs/decisions/mvp-confirmed-decisions.md)
- [动态插件 MVP](../../../docs/design/plugins-mvp.md)
- [SDK 与服务接口](ai-docs/interface.md)（读写、消费者、管理反馈、重判完成与历史交接）
- [持久化与 Relay 工程指南](ai-docs/persistent-service-plan.md)（事务、授权、回执、快照、总线）
- [隔离部署指南](ai-docs/deployment.md)（隔离 Compose、显式初始化、健康检查和备份交接）

## 转写文字纠错

已授权读取 `transcript_segment` 的 `api` 身份可以通过 [EditTranscriptText](client/src/ear_storage_client/ops.py) 按预期版本纠正文字。新版本沿用原 ID、采集时间、说话人、音频引用和去重键；不改原始录音，不投递变更或重判事件。预处理器重传仍命中首次追加，不覆盖纠正。原文和历史按 [SDK 说明](ai-docs/interface.md#3-写入调用)读取，不需要新增数据库表。

## 结果页周覆盖

只读的 `POST /v1/coverage/week` 供 API 批量取得最多七个日期区间的 5 分钟占用格。存储按当前读授权聚合录音、转写、可选聊天事件和未整体替代的活动，响应仅含聚合覆盖信息。活动覆盖复用普通查询的因果来源可见性。现有 schema 即可使用；API 的调用及占用格语义见[结果页](../api/README.md#只读活动与笔记)。

## 可选渠道证据入库

`POST /v1/source-evidence` 接受[证据提交](../../../contracts/records/source-evidence-submission.schema.json)。此入口默认关闭：须由部署方注册核心原始类型 `source_evidence`，并逐一批准输入模块和凭据主体。存储是唯一写入方，通过此专用端点落库，以该主体的受信模块名作为 `source.channel`，并生成入库时间。查询和订阅须分别显式授权。

同一渠道、`source_id`、`revision` 下，业务时间和完整载荷（包括 `kind`、`text`、`context`）相同则返回原记录；有差异则拒绝，已有记录和事件保持原样。去重以渠道为界；新的修订号追加独立原始记录，旧记录仍可读，原始记录 `version` 均为 1。同一渠道和 `source_id` 的所有修订必须使用相同事件时间区间。`context` 与 `text` 按提交值保存，活动推断和内容核实由下游负责。见[启用和调用步骤](ai-docs/interface.md#可选渠道证据入库)。

## 实现与部署边界

- 内存实现用于开发与测试；独立 PostgreSQL 服务通过 `/v1` 与同步 `RemoteStorageClient` 提供可信授权、写入批次、请求 ID 重放和有界快照。业务写入与 Outbox 同事务提交；Relay 投递到 JetStream，再由存储代理持久消费者。投递为有限去重的至少一次；消费方须处理重复投递。
- 管理动作经 API 受理，随后由存储异步处理；从管理结果确认生效。`AuthOperator` 用于部署和应急。存储保留调度授权、重判完成索引和插件历史交接兼容协议，不要求安装调度模块。
- 新空库显式启用核心轮廓时保留旧登记标志与严格授权检查，不强制普通写入同时登记来源。`bootstrap-core` 仅用于新空库初始化或完全相同轮廓的复核。演示用分域库不支持接管、转换或自动清理旧统一归属数据库。配置与命令见[部署指南](ai-docs/deployment.md)。
- 全局读写闸允许完全只读操作共享并发，写入及带状态修复的读取保持独占（[逐项分类](ai-docs/persistent-service-plan.md#操作与锁分类)）；JetStream 流满时拒收新消息，Outbox 持续重试。运维须单独规划流清理、调用正文保留、生产容量、升级及恢复，并在目标环境验收。

## 声明式字段索引

类型登记可选 `indexed_fields: ["status"]`，最多四个互不重复的 payload 顶层字段。
核心登记和动态插件共用校验，索引只优化等值查询，不改变结果、版本或权限。
存储服务启动后异步维护，登记受理成功不等于索引就绪；中断会自动重建无效索引。
首个声明是 `propagation_record.status`，用于兼容历史传播记录。已有库的显式声明修改、撤销及恢复见
[接口说明](ai-docs/interface.md#字段索引声明)和[实现与验证](ai-docs/persistent-service-plan.md#声明式字段索引)。
