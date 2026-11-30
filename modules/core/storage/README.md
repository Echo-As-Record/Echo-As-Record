---
audience: human
doc-type: reference
---

# ① 存储与事件

独立存储服务，负责统一读写、版本、去重、依赖与权限、事件基础设施及动态模块管理。只消费自身管理反馈，不承担归属、提取或传播调度业务。

- [职责与接口目标](../../../docs/modules/storage.md)
- [本轮已确认决定](../../../docs/decisions/mvp-confirmed-decisions.md)
- [动态插件 MVP](../../../docs/design/plugins-mvp.md)
- [SDK 当前用法](ai-docs/interface.md)
- [实现状态](ai-docs/progress.md)及[全局实施计划](../../../ai-docs/plans/mvp-implementation.md)
- [①存储切片隔离部署指南](ai-docs/deployment.md)（Compose、显式初始化、健康检查、备份交接；非生产运行手册）
- [①实施准备与 P0 拆分](ai-docs/implementation-plan.md)；[P0 契约提案（accepted；P0a a6a1c5a、P0b cf337d1 已提交并随 PR8 合入 dev）](../../../docs/proposals/storage-p0-contracts.md)
- [P1 持久化服务与 P2 Relay 工程指南（P1 已提交 d7c9919；P2/P3 后端已提交 d0d8875，消费者、管理与订阅重配置以 progress 为准）](ai-docs/persistent-service-plan.md)

## 结果页周覆盖

只读的 `POST /v1/coverage/week` 供⑥批量取得最多七个日期区间的 5 分钟占用格。①按当前读授权聚合录音、转写、可选聊天事件和未整体替代的活动；不返回对象标识、逐条时间或正文，不写记录或发事件。活动覆盖复用普通查询的因果来源可见性。接口不需要迁移；⑥的调用及占用格语义见[结果页](../api/README.md#只读活动与笔记)。

## 可选渠道证据入库

`POST /v1/source-evidence` 接受[证据提交](../../../contracts/records/source-evidence-submission.schema.json)。此入口默认关闭：须由部署方注册核心原始类型 `source_evidence`，并逐一批准输入模块和凭据主体。① 是唯一写入方，从该主体推导 `source.channel`，不接受请求方填写渠道或入库时间。普通批次不能写此类型；输入授权不等于查询或订阅授权。

同一渠道、`source_id`、`revision` 下，业务时间、`kind` 和 `text` 相同则返回原记录；有差异则拒绝，不改记录、不发事件。不同渠道不去重；新的修订号追加独立原始记录，旧记录仍可读，原始记录 `version` 均为 1。`context` 与 `text` 按提交值保存；① 不推断活动或验证文本所述是否真实。见[启用和调用步骤](ai-docs/interface.md#可选渠道证据入库)。

## 当前状态（PR8 已合入 dev 376294d）

**总览（以本段为准）：** PR8 于 2026-11-07T09:32:19Z 合并为 `dev` 376294d（`gh` 只读核对；用户述已审核并合并）。dev 上 CI run 42360158060 success：pytest 1503 passed, 5 skipped, 1 warning in 583.04s，`EAR_RUN_POSTGRES_TESTS`、`EAR_RUN_NATS_TESTS`、`EAR_RUN_BACKUP_TESTS` 均为 1。这是 CI 隔离环境的结果，不是生产验收：**尚无生产启动**；③④⑤未与①完整业务联调；②命令行已支持远程单轮/常驻扫描，真实①双门控联调测试与真实旧 Ear 数据写入临时①已于 2026-11-11 本机跑通（非生产验收）；⑥ [API](../api/README.md)、⑦ [大模型入口](../llm_gateway/README.md)本次获授权开始实现，尚非完成。以下分项保留各提交时的历史记录，其中“未合并”“尚未远程运行”等措辞属历史，不改历史测试数字。

- **P0**：内存实现（`libs/ear_storage_client/`）含 P0a 回归修复及 P0b 字段依赖、按能力强制登记、批末新鲜度与无环检查。核心类型的强制登记能力全部关闭（false），需③④提供实际输入、迁移验证后按类型启用。
- **P1（提交 d7c9919）**：服务包 `ear-storage`：PostgreSQL 后端、可信 token 身份与全部读路径授权、短事务全局写闸、持久 Outbox、请求 ID 幂等重放、有界持久 snapshot、FastAPI `/v1` HTTP 入口和部署 CLI；SDK 侧同步 `RemoteStorageClient`。
- **P2（已提交 d0d8875，已随 PR8 合入 dev；完成时 schema revision 5）**：有序 Outbox Relay → JetStream；服务端授权的 JetStream 持久 pull 消费者，由服务经 HTTP（`/v1/consumers/*`）代理；SDK `subscribe` / `poll_once` / `run_until_idle` 有界泵。按读与订阅授权过滤 `data_changed`，`reevaluation_requested` 只投给该类型所属且支持重判的模块。数据库租约与全局 `queue_seq` 定序，ack/重试退避/死信/同 consumer 重放；租约过期确定返回 `DeliveryExpired`（410）。语义是有限去重的**至少一次**，不是恰好一次。注册默认只收未来事件。真实 PostgreSQL + 隔离 NATS 完整测试 802 项在 P2 工作区快照（P3 改动前）上两次通过。
- **P3 后端（已提交 d0d8875；schema revision 8；⑥管理页未做）**：管理反馈类型 `plugin_management_feedback`（`api` 写）与结果 `plugin_management_result`（①写）；可信管理员角色绑定在身份上；运行时登记表与动态 namespace；启用待资源就绪后生效，停用关闭授权并防复权；`retry_task` 恢复失败任务；凭据经管理反馈 `rotate_credentials` / `revoke_credentials` 与一次性 claim（仅原提交者且仍为 active 管理员、300 秒内、epoch 与 principal 不变；明文只在响应中返回，库中只存 SHA-256；响应丢失须提交新的 rotate 反馈，不自动恢复授权或启用模块）；订阅完整重配置（schema 8）：新增类型只从切换时按类型记录的提交 watermark 之后投递、原有积压保留；多 consumer 在数据库事务外准备资源、最终在数据库事务内原子切换；已撤销/停用的身份可准备资源但不复活 token 或授权；owner/授权/凭据 epoch 竞态会使准备失效；退役代的 ack 在已无权限时保持待清理，不阻塞当前已授权的新投递，普通 ack 仍按当前授权复核。验证：merge 前 P3 检查点（d0d8875）真实 PostgreSQL + NATS 完整 916 passed、0 skipped；b7307e9 合并 dev 后只跑默认 657 passed / 298 skipped，b7307e9 本身未做完整真实运行（合并后的完整真实运行见下方 106cd2e）。更早的 103 / 216 项目标组快照见 progress。
- **P4 集合守护（已提交 f747e89，schema revision 9；不是完整 P4）**：`Reader.type_revision(data_type) -> int` 与提交期操作 `AssertTypeRevision(data_type, expected_revision)`，冲突为可重试的 `collection_changed`；查询与 revision 须取自同一 snapshot。只有实际业务变更使 revision 增加；守护不产生事件或依赖边，不扫描历史；旧 snapshot 缺 revision 元数据时明确失败。规则与验证见 [progress](ai-docs/progress.md)。
- **P4 重判完成记录（已提交 106cd2e）**：按所属方验证的完成记录与权威查询；完成协议以①权威索引验真，只有登记表显式声明 `reevaluation_result` 能力的类型受保护，普通名称后缀不自动受保护，旧同名类型兼容。④的入队 marker 不是业务完成，④业务未改。真实 PostgreSQL + NATS 完整运行 1091 passed、0 skipped（`/tmp/ear-p4-completion-full.log`，EXIT=0）。
- **P4 多起因（已提交 daa767f 并推送，基于 106cd2e）**：保留 `cause` / `root` / `depth` 原含义；新增 `additional_causes`，每项（`TracedCause`）仅含 `cause` / `root_feedback_id` / `depth`，不带请求 ID；`request_event_id` 在 Context、语义记录与 `DataChanged` 上，`ReevaluationRequested.trigger_request_event_id` 指向上游请求，关联须指向真实已提交请求、不可自循环；执行中新增来源须在 Context 预合并并与 Finish 一致；逐 origin 复核读权限（含历史、结果、消费者与旧消费者代的待确认消息）。真实 PostgreSQL + NATS 完整运行 1168 passed、5 skipped（`/tmp/ear-p4-causality-full.log` 内 EXIT=0，`/tmp/ear-p4-causality-full.exit` 为 0；5 个 skip 均为 memory 参数不适用认证路径，明细见 progress）。
- **P4 ⑦调用记录存储（已提交 e9391dd 并推送，基于 daa767f）**：①为⑦网关提供调用记录的存储协议：系统记录类型 `llm_call` 只能由 `llm_gateway` 以 `PutSystemRecord` 为每个逻辑调用单写一次终态（`success` / `failed`），写后不可替换，系统记录不发事件；`caller_module` / `model` 是⑦的断言，不是①对远端调用方或模型的认证证明。请求关联须指向真实已提交请求并保存其全部起因；当前、历史、查询、计数与 snapshot 读取在 `llm_call` 授权之外逐一复核全部起因类型的读权限；按调用方或根反馈用现有 `Query(where=...)` / `count`。默认只存 metadata；正文 `request_text` / `response_text`（严格字符串，空串也算提供）须部署方经 `ModelBodyPolicy`（构造参数或 `serve` 环境变量）显式开启：默认关闭、两项累计 UTF-8 上限 64 KiB、`allowed_callers=None` 允许全部调用方、空元组全部拒绝，请求不能自行开启；关闭后既有正文仍按原类型/起因 ACL 可读，不删除，也没有 TTL。读取按类型授权，没有逐字段 ACL。schema revision 保持 10、无 DDL；已有库须显式可信 `bootstrap` 才登记新核心类型 `llm_call`。未改⑦服务，不发起实际模型调用。e9391dd 当时只有默认与定向真实分组；包含它的完整真实运行见下方 P5。
- **P5 ①侧插件历史恢复（已提交 9705b61 并随 PR8 合入 dev，基于 e9391dd；schema revision 14）**：管理反馈恢复选择 `resume_choice=catch_up|skip` 须带 `expected_revision`；显式范围补处理 `history_backfill`（`rangeStart` / `rangeEnd` 半开区间 + 已授权 `input_types`）。①持久化按当前状态生成的候选，不盲目重放旧事件；skip 不改旧结果与依赖、不伪造 Finish；W 之后的交接即使首次 consumer 也保留；重叠恢复门控，过期输入只读。所属方 `claim`（snapshot + 租约 + epoch/fence）/ `commit`（业务写入与进度原子）；供⑤：列出重判项、关联真实请求（复核权限与起因覆盖）、所属方安全领取分配后自行 Finish；完成索引与历史依赖按 `commit_seq` 验新鲜，终态冻结。未接入实际⑤调度、未改④业务。完整真实运行 `/tmp/ear-p5-checkpoint-full.log`（`.exit` 为 1）为 **1 failed / 1411 passed / 5 skipped**（共 1417），**不是全绿**；唯一失败 `test_llm_calls.py::test_existing_database_requires_explicit_bootstrap` 是测试硬编码 schema revision 11、实际为 14，由主会话修正测试并定向重跑（历史记录：已修复，其后的完整运行见上方总览，此处历史数字不改）。接口与验证见 [progress](ai-docs/progress.md)。
- **未做**：⑥ 页面与⑦ 网关只是 `api/gateway-mvp` 未提交工作区里的部分交付、待审（⑥ 的 34 项真实浏览器检查只对假①，另有对真实①的 API 层集成测试；⑦ 无任何真实模型调用，见[进度](ai-docs/progress.md)文末“⑥⑦ 与①的真实边界”）；调用正文保留期与清理，以及③④⑤⑦对完成记录、集合守护、多起因与调用记录的业务接入（P4 其余部分；①侧提供存储协议不代表业务对齐完成）；P5 的⑤实际调度接入、④业务改动、真实多层示例与示例插件（①侧历史恢复已实现，见上）；生产流保留/清理与容量策略（与 I 协作）；可用于生产的备份/恢复（新版隔离真实往返与五种竞争已通过，但未生产使用，备份文件的保留与删除工具不提供）；生产部署与升级迁移流程；生产验收（尚无生产启动；远程 CI 通过与 PR8 合并都不是生产验收）。
- **提交与部署切片**：P5 已提交 9705b61，②适配器经 84f20fe 合并。①存储切片的 Compose 部署（显式 migrate/bootstrap/init-identities、身份卷 0600、健康探针）已在本分支实现（提交状态以提交历史为准），**已随 PR8 合入 dev，无生产启动，未做生产验收**；容器冒烟 16 项通过（`/tmp/ear-storage-final-smoke.log`，`.exit` 0）；插件链 `test_plugin_chain_e2e.py` 2 passed 使用固定⑤测试驱动，不是真实调度；备份/恢复新版真实往返与五种真实竞争通过（`/tmp/ear-final-race-84lx9T/real.log` 为 1 passed in 100.61 s，汇总 `/tmp/ear-final-race-close.json`（`roundtrip.phase=passed`、`production_touched=false`、`cleanupFailures=[]`）；原部署冒烟 16 项与插件链 2 passed 结果不变）；历史失败（早于新版，已被取代）已定位为 Compose `create --no-recreate` 停止其他项目的容器，现不再使用该命令；恢复只进独立的新项目，成功必须读取 JSON `.project` 并手动以该名字启动，`--start` 不接受，不在原目标项目执行 `up`；源需 `--allow-downtime`，备份必须可信（`--trust-backup`），manifest SHA-256 走独立渠道。仅隔离环境验证，**不是生产运行手册**，未生产启动；已合入 dev。三开启本地完整运行 `/tmp/ear-repro-suite-ykxiUWmy/{pytest.log,exit}`（`EAR_RUN_POSTGRES_TESTS`、`EAR_RUN_NATS_TESTS`、`EAR_RUN_BACKUP_TESTS` 均为 1，`uv run pytest -q`）：已结束，`exit` 为 0，末行 **1503 passed, 5 skipped, 1 warning in 890.20s (0:14:50)**；同目录 `static.exit` 为 0（pyright 0 errors，文档检查通过）。5 个 skip 均为 `memory` 参数、原因 `requires authenticated PostgreSQL`，与既有 `test_causality_context_guard.py` 的三处 skip 一致；日志只有汇总行，未逐项列出。对应运行时本分支的工作区（运行开始后无非 Markdown 文件被修改）。这是本地一次运行（当时说明）；同配置的远程 CI 随后在 dev 376294d 通过（run 42360158060，1503 passed, 5 skipped, 1 warning in 583.04s），PR8 已合并，均不是生产验收；上面本地的 890.20s 与 CI 的 583.04s 是两次不同运行，历史数字不改。流程、限制与运维交接（第 8 节）见[隔离部署指南](ai-docs/deployment.md)。

已知限制：JetStream 流满时拒收新消息、Outbox 积压并重试，目前没有清理；默认持久化不强制每条 fsync；全局写闸串行化所有操作。部署内 `AuthOperator` 的签发、消费者名预留与旧标记认领都不是日常管理入口，不能替代 P3 管理反馈流程。CLI 只读显式 `EAR_STORAGE_DSN`（relay、manage-worker 另读部署环境变量），不读 `.env`，`serve` 不自动迁移；调用正文策略只由部署方经构造参数或 `serve` 的 `EAR_MODEL_BODY_ENABLED` / `EAR_MODEL_BODY_MAX_BYTES` / `EAR_MODEL_BODY_ALLOWED_CALLERS` 设置，缺省关闭。本入口不将已采纳设计描述为已实现能力。
