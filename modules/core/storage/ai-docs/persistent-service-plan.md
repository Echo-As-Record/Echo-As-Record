---
audience: ai
doc-type: guide
based-on: ADR-0001、设计 v1.2；ear_storage 的 schema、repository、backend、auth、snapshots、http、cli、relay、消费者及 ear_storage_client 和相关测试
---

# 存储 PostgreSQL 持久化服务与 Outbox Relay

本文说明 [ADR-0001](../../../../docs/adr/0001-storage-and-runtime-modules.md) 在当前代码中的工程实现：基础 HTTP 与授权、事务与幂等、远程快照、有序投递。消费者与管理接口见 [SDK 指南](interface.md)，初始化与运维见[隔离部署指南](deployment.md)。公共契约以 `contracts/` 为准。

<a id="1-技术选择工程决定不是产品承诺"></a>

## 1. 工程技术选择

| 项 | 实际选择 | 说明 |
|---|---|---|
| 数据库 | PostgreSQL 17；测试用已有 `postgres:17-alpine` 镜像的隔离容器 | 隔离部署及备份见[操作指南](deployment.md) |
| 驱动 | psycopg 3，同步 API | 与同步 `StorageClient` Protocol 一致 |
| 传输 | HTTP + JSON，`/v1` 前缀，FastAPI；`serve` 用 uvicorn | 请求体默认上限 8 MiB、读取超时 15 s（`create_app` 参数） |
| SDK | 同步 `RemoteStorageClient`（httpx），实现现有 `StorageClient` / `Reader` Protocol | `MemoryStorage` 保留为参考实现；共享纯逻辑在 `engine.py` |
| 版本 | 精确版本由 `uv.lock` 锁定 | 部署与复现使用锁定版本 |
| 总线 | NATS JetStream，`nats-py>=2,<3` 异步客户端；测试用已有 `nats:2.11-alpine` 官方镜像的隔离容器 | 部署 NATS（账户、TLS、持久卷、容量）由 I 负责 |

## 2. 接口形态（实际）

- 路由：`GET /v1/identity`（token 对应的模块/principal 信息）、`GET /v1/registry`、`POST /v1/batches`（写批次，含 `request_id`）、`POST /v1/read`（统一读入口，按 `wire.ReadMethod` 分派，可带 snapshot）、`POST /v1/snapshots`（创建租约）、`DELETE /v1/snapshots/{snapshot_id}`（提前释放）。管理、调度及其他专用入口见 [SDK 指南](interface.md)。
- 编码：请求/结果/读参数由 `ear_storage_client.wire` 定义（封闭模型，拒绝未知键，时间必须 UTC）。冲突通过正常结果的 `conflict` 字段返回。状态码与错误体以 `http.py`、`wire.py` 和 `modules/core/storage/tests/test_http.py` 为准。
- SDK 错误：`AuthenticationError`、`PermissionDenied` / `SnapshotUnavailable`（缺失、过期、他人或失效 principal 的租约同一错误）、`ResourceLimit`、`ServiceUnavailable`、`ProtocolError`、`CommitUnknown`（见第 6 节）。
- 订阅：`/v1/consumers/{register,fetch,ack,nack,deadletters,replay}` 由存储代理 JetStream。`serve` 配置 `EAR_NATS_SERVERS` 时启用；模块经 SDK 调用，见 [SDK 指南](interface.md)。
- 认证取自可信 token；服务端派生的 module/registry 用作描述信息，授权查实时 grant。

## 3. 可信身份与读授权（实际）

- 凭据：`secrets.token_urlsafe(32)`（256 bit），DB 只存 SHA-256 摘要，绑定一个模块 principal；明文只在签发时返回一次，无取回接口。
- 签发：部署环境内部用 `AuthOperator`（`issue_principal`、`revoke`、`set_grants` 整体替换授权；应急 `rotate(principal_id)` 保留 ID、授权和模块启用状态，递增 `credential_epoch` 使待领取项作废）。仅可信部署进程可直接调用。日常插件凭据管理走管理反馈（`rotate_credentials` / `revoke_credentials`）和一次性 claim（见[接口说明](interface.md#6-事件与测试工具)）。
- 请求中的模块名不采信；principal 只来自 token。每个操作在全局读写闸下（只读共享、可能写入独占）重新认证并读取授权，撤权在其提交后对之后受理的操作立即生效。
- 授权模型：没有隐式授权（包括所有者读自己的类型）；一行 grant 即读权限，`can_subscribe` 是该行上的附加能力（用于持久消费者的投递过滤）。写入需要单写者所有权，**并**对本批实际读到的输入类型（目标、cause、依赖引用、被引用对象等）有读权限，隐式时间来源读取也不得成为存在性预言。
- 读授权覆盖全部 Reader 路径；依赖两端都检查，计数与查询同权，反向/过时依赖只返回可读条目；无权与不存在对外不可区分，错误详情脱敏。
- 核心/插件来源：`bootstrap` 写入受信核心登记表；插件可经管理反馈动态注册。`Registry.extend` / `extend_core` 仍只是构造时的静态登记表。

## 4. 写事务与并发（实际）

- 每个操作一个短 `READ COMMITTED` 事务，第一步取得事务级 advisory 锁 `WRITER_GATE`（`schema.py` 常量）。完全只读路径通过 `reader()` 取得共享锁 `pg_advisory_xact_lock_shared`，可能修改表的路径通过 `writer()` 取得独占锁 `pg_advisory_xact_lock`。调用方显式选择；内部 session 的保守默认仍为独占。取闸后再认证和读取校验数据，事务边界、隔离级别与请求内资源上限不变。
- 事务内只做校验与写入，不等待模型、外部 HTTP 或用户输入；锁随提交/回滚释放，方法返回后不残留锁。
- 每次提交在闸下分配单调 `commit_seq`（`storage.meta`），用于在本存储实例内排序 Outbox。
- 批末检查（完整登记、新鲜度、无环、核心不依赖插件）复用 `engine.py` 的共享逻辑，在同一事务、闸下对**有界当前图投影**执行。`repository.Limits` 默认：10 000 节点、50 000 依赖边、32 MiB 投影、每批 2 000 操作、8 MiB 请求；超限抛 `ProjectionLimit`，整批不提交。依赖边预算针对本批相关投影，见[依赖校验的读取范围](interface.md#写入依赖校验的读取范围)；语义对象仍受投影预算约束。

### 操作与锁分类

| 操作／入口 | 锁类型 | 锁内行为与理由 |
|---|---|---|
| `AuthenticatedClient.module`、`registry`、`require_recording_publish_identity` | 共享 | 认证、登记读取；`authenticate` / `can_use_consumer` 无 last_used、claim 或失效标记写入 |
| 业务 `query/count`（非 `plugin_management_result`） | 共享 | 只读投影和授权 |
| `get_version/history/type_revision/get_reevaluation_result` | 共享 | 仅读版本、修订与完成索引 |
| `dependency_set/dependencies_of/dependents_of/stale_dependencies` | 共享 | 查询依赖及两端权限，不修复依赖 |
| `is_processed` | 共享 | 只读处理标记与消费者归属，不改 `consumer_deliveries` |
| `get/get_many/get_system_record/system_history`；管理结果 `query/count` | 独占 | 可能调用 `ManagementProcessor.reconcile` 写管理任务／结果；ID 路径在认证前无法判定对象类型，保守独占，包含没有管理授权的调用；不升级锁、不拆事务 |
| `week_coverage/read_location_uploads/scheduler_state/list_plugin_directory/call_id_occupied/preflight_llm_call` | 共享 | 只读；目录 `_status` 不调用 reconcile |
| `read_snapshot` 与 `SnapshotReader` 全部读取 | 共享 | 验证租约、当前授权并还原副本，不续租、不清理、不修复管理状态 |
| `create_snapshot/create_lease`（含历史执行内创建） | 独占 | 虽不分配 commit_seq、不改 meta，且随机租约 ID 分隔条目，但活跃租约上限按 principal 计数；共享创建会使 count-then-insert 超额。行数／字节数才是按租约计数 |
| `release_snapshot/sweep_expired` | 独占 | 删除租约并级联删除条目；过期清理原本就是独立维护入口 |
| `AuthenticatedClient.write/PostgresClient.write`（含重放、标记、录音发布） | 独占 | 回执、业务状态、处理标记、Outbox、commit_seq；重放复核不变 |
| `submit_location_upload/submit_source_evidence` | 独占 | 去重与追加记录、回执／事件 |
| `AuthOperator.issue_principal/_reserve_consumer/set_admin/rotate/revoke/set_grants` | 独占 | 修改主体、凭据、grant 或消费者身份；撤权／轮换提交后新的共享读取重新认证 |
| `management.submit` 的受理前后查询 | 共享 | 这两段只有 SELECT；中间 `client.write` 仍独占 |
| `ManagementProcessor.process/poll_once` 的所有事务、`credentials.claim_credentials` | 独占 | 状态修复、反馈处理、重配置、凭据领取和轮换 |
| `history.job_status/history_scheduler.list_reevaluations` | 独占 | 看似查询，但会 reconcile 历史任务 |
| `history_execution.claim/commit`、`history_scheduler.attach/claim_assignment` | 独占 | 认领、租约、历史结果／回执和关联状态 |
| `ConsumerService.deadletters`、`_flush` 的 broker 调用前查询 | 共享 | 只读死信、待 ack 项和授权；现有 `owned` 行锁保留，因此同一消费者的死信查询仍可能串行 |
| `ConsumerService.register/fetch/finish/replay` 各事务、`_flush` 的 ack 后标记事务 | 独占 | 消费者 ready/fence/lease、delivery、receipt、ack_pending 状态写入；broker I/O 仍在事务外 |
| `schema.migrate/bootstrap`、`bootstrap_core/bootstrap_location_upload/bootstrap_source_evidence` | 独占 | DDL、注册、初始化状态 |
| `deployment.init_identities` | 独占 | 同一路径可签发身份与写 grant |
| `core_deployment.init_core_identities` 的 profile/preflight/verify 四段 | 共享 | 数据库只读；外层初始化锁／文件保护不变，实际签发和保留身份由独占 AuthOperator 完成 |
| `scripts/repair_recording_times.py` apply | 独占 | 修复业务记录；check 模式原有只读事务不变 |

`reader` / `writer` 是唯一锁模式术语；保留 `WRITER_GATE` 的名称和数值作为同一锁键，没有增加同义模块。内部 `PostgresReader.read_connection` 原有 `REPEATABLE READ READ ONLY`、健康探针及 Relay 行锁路径原本不拿此闸，本次不改其事务或职责。

共享锁之间可并发；持锁期间独占路径不能提交，故被闸保护的业务数据与授权在多语句读取期间一致。Relay 自有状态仍按原有行锁协议更新，不把此保证扩展为所有数据库表冻结。

PostgreSQL 17 的 [`lock.c`](https://github.com/postgres/postgres/blob/REL_17_STABLE/src/backend/storage/lmgr/lock.c#L1031)（`LockAcquireExtended`）在授予锁前检查 `waitMask`：新共享请求与排队中的独占请求冲突时进入等待队列。`test_reader_gate.py` 先通过 `pg_locks` 确认写者已等待，再发起八个持续读客户端，要求写者在释放旧读锁后 3 秒内完成且排在新读者前。此为有限事务下的公平性，不是任意长事务的实时保证；原有 5 秒 lock_timeout 不变。测试同时覆盖共享读取重叠、持锁状态一致、撤权／轮换／set_grants 后排队读取与 snapshot 的重新认证。

## 5. 数据布局（实际）

- 不一类型一表，不把内存状态序列化为单行 blob。
- `storage` schema 公共表：`meta`（`schema_revision`、`commit_seq`）、`registry`、`publishers`、`modules`、`identity`、`dependency_sets`、`dependency_edges`、`processed`、`published`、`outbox`、`idempotency`、`principals`、`type_grants`、`snapshot_leases`、`snapshot_items`，以及 Relay、持久消费者、管理、集合修订和历史任务等表；完整布局见 [`schema.py`](../src/ear_storage/schema.py)。
- 每个模块一个独立 schema，内含规范化的记录表（由 `bootstrap` 按模块创建）。
- payload 以 `canonical_json` 规范**文本**保存；“无变化”、字段新鲜度等比较在 Python 中对规范文本/解码值进行，不依赖 `jsonb` 相等。

## 6. 请求 ID 与提交结果未知（实际）

- `RemoteStorageClient.write(ops, context, request_id=None)` 默认生成 UUIDv7；SDK 不读环境变量、**没有隐藏重试**。
- 传输中断、服务不可用、回执格式异常时抛 `CommitUnknown(request_id)`：调用方用**同一** `request_id`、ops、context 重放以得知结果；不得自动重新计算。`write_with_retry` 遇到它不重算（有测试）。
- 服务端回执按 principal 作用域保存，与业务写入同一事务；同 ID 同内容返回已存结果（真实 TCP 下响应丢失后重放结果字节一致、不重复发事件）。
- 重放前按**当前**凭据复核，并对原请求的实际输入复核读权限；此前复用旧依赖输入可绕过权限的问题已修并有回归测试（`test_auth.py::test_reused_input_*`）。
- 保留期：不自动清理幂等回执；保留策略属部署事项，与 I 确定。

## 7. 远程 snapshot（实际）

- snapshot 是**有界物化副本**；需要历史视图时须在目标时刻创建，并在租约内读取。
- 创建：在全局 `WRITER_GATE` 独占锁下的短 `READ COMMITTED` 读写事务中，按创建者当时的读授权把可读数据物化到 `snapshot_items`，写入租约 `snapshot_leases`（含 `commit_seq` 参考值、条目数、字节数、到期时间）后提交。不保持跨请求事务或锁。
- 上限（`SnapshotLimits` 默认）：每个 snapshot 50 000 行、32 MiB；每 principal 4 个活跃租约；TTL 默认 300 s、最大 3600 s。超限直接报错，成功后返回完整授权视图。
- 读取：共享锁内只读，不续租、不清理。每次读取都复核 token、租约归属、`expires_at > clock_timestamp()` 和该 principal 当前读权限；他人租约、过期、principal 失效与不存在同一错误。可见范围取创建时物化范围与当前授权的交集。
- 清理：释放与清理均持独占锁；`sweep_expired(dsn, batch_size=100)` 分批删除过期租约及条目；可手动执行 `ear-storage snapshot-sweep --batch-size 100`；无内置定时调度。
- 实时 query 分页使用 offset，每次请求可看到当时的数据；需要跨页一致时用 snapshot。

## 8. 迁移、Outbox Relay 与能力启用

- 迁移：`ear-storage migrate` 显式逐级执行 [`schema.py`](../src/ear_storage/schema.py) 中的 DDL，当前 `SCHEMA_VERSION = 15`。v15 仅为时序记录增加实例来源、预处理器与版本列及[五元去重索引](../src/ear_storage/sequential_identity.py)，不把旧数据或旧登记猜测转换为时序记录；测试实例以新空库和新登记启动。已发布 revision 不原地改写；启动不自动迁移或重建，`check_schema` 不匹配即拒绝。旧版升级保留记录、依赖和 Outbox 的回归见 `test_relay_schema.py`；生产升级不在本文范围内。
- CLI：`ear-storage {migrate,bootstrap,serve} [--host 127.0.0.1] [--port 8000]`，只读显式 `EAR_STORAGE_DSN`，不读 `.env`、无默认库，`serve` 不自动迁移。`relay [--once]`（持续运行，或只跑一批并输出 JSON 摘要）、`relay-health`、`relay-pause`、`relay-resume`；这些命令另读部署环境的 `EAR_NATS_SERVERS`（逗号分隔，`nats://`/`tls://`，须带端口，URL 不得含用户名/密码）及可选 `EAR_NATS_TOKEN`、`EAR_NATS_STREAM`（默认 `EAR_EVENTS`）、`EAR_NATS_PREFIX`（默认 `ear.events`），以及 `EAR_NATS_STREAM_MAX_BYTES` / `EAR_NATS_STREAM_MAX_MSGS`（严格正十进制，不接受空值、符号、空格、前导零或指数；默认 268435456 / 1000000）。relay、manage-worker、serve 和预览流入口使用同一解析函数；其余参数取 `RelayConfig` 默认值。NATS 凭据只来自部署环境，不写入数据库或普通记录，不出现在健康输出。
- Outbox：写事务内原子写入 Outbox 行。Relay（`relay.py`）：
  - 顺序与 fence：数据库全局唯一租约（默认 30 s）加单调 fence。认领在短事务内 `FOR UPDATE` 锁 `relay_state`，只取按 `(commit_seq, ordinal)` 的**队首**并递增 fence，提交后才做网络 I/O；broker 调用不在任何数据库事务内。标记须 fence 一致、租约未过期、未暂停，否则不推进。租约过期的慢发布者仍可能把同一事件再发到 broker，但不能标记或推进其他事件。
  - 先 PubAck 后标记：拿到 PubAck（校验 stream 与 seq ≥ 1）后在新事务写 `delivered_at`、`ack_stream`、`ack_seq`。PubAck 后数据库标记失败或进程退出会重发，交付语义为至少一次。`Nats-Msg-Id` 为 `event_id`，在流的 `duplicate_window`（默认 120 s）内去重；消费方须按 `event_id` 幂等处理重复。
  - 失败处理：失败队首阻塞后续事件，**从不跳过**；退避 `min(retry_max, retry_base × 2^(attempts−1))`，默认 1 s 起、上限 60 s，次数不限。单次网络总时限 `timeout`（默认 5 s，含连接、流校验与 PubAck）。安全错误码仅 `publish_failed`、`invalid_event`、`stream_mismatch`。没有 Relay 侧死信或跳过命令：无效队首需人工处置，可用 `relay-pause` 暂停（同时递增 fence，使在途认领无法标记）。
  - 流：不存在时创建——文件存储、limits 保留、`discard=new`、默认 256 MiB / 1 000 000 条（上述环境变量可覆盖）、`max_age=0`（无 TTL）、单副本、禁止 delete/purge、`duplicate_window` 120 s。已存在的流（含并发创建者建立的）逐项比对上述配置，并拒绝 mirror、sources、republish、subject transform、rollup、消息 TTL 等额外能力；不符即 `stream_mismatch` 失败关闭，**绝不修改**已有流。流满时 broker 拒收新消息、不淘汰已接受消息，Outbox 行保持未投递并按退避重试。无自动流清理，默认持久化不强制每条 fsync。
  - 主题：`<prefix>.<event_type>.<类型>.<所属模块>`；`data_changed` 取 `data_type`，`reevaluation_requested` 取 `target_type`，所属模块为 registry 中该类型的 `writer`。仍只有这两类事件，消息体是 Outbox 中原样的事件 JSON，不附加记录正文。类型缺失或路由字段不合法记为 `invalid_event`。
  - 目标：servers/stream/prefix 的 SHA-256 摘要记入 `relay_state.destination`；部署改指其他目标时认领失败关闭，不静默换流。
  - 健康：`relay-health` 仅读数据库（`scope: database_relay_state`、`broker_probed: false`），给出 `paused`、`leased`、`pending`、`delivered`、队首（`commit_seq`、`ordinal`、`attempts`、安全错误码、`next_attempt_at`）、`ready` 与 `status`（idle / pending / retry / in_flight / paused）。Broker 连通性须另行探测，输出仅含上述数据库状态。
  - 持久消费者经存储按类型过滤；隔离切片不配置按模块隔离的 NATS 账户/主题权限。
- 能力项：通用 `bootstrap` 不默认开启强制依赖与重判。新空库要选严格核心轮廓，见[部署指南第 9 节](deployment.md)；已有库不能靠重跑 bootstrap 改规格。

已有流只允许运维调大容量，应用不会自动更新；步骤及 NATS 管理命令见[流容量调整](deployment.md#流容量调整)。

## 9. 测试与验收（实际）

- 夹具：`modules/core/storage/tests/conftest.py` 只用 `docker run --rm` 起独立临时 PostgreSQL（`postgres:17-alpine`，`--pull=never`，随机密码，只绑 `127.0.0.1`）；**不支持外部库**：启用时若设置了 `EAR_POSTGRES_TEST_DSN`，夹具抛 `RuntimeError` 拒绝运行、不连接该 DSN，不得指向开发库、共享库或生产库。需设 `EAR_RUN_POSTGRES_TESTS=1`，否则 `postgres` 标记的测试明确 skip；报告必须写出该次运行实际的 skip 数，不得预估。
- 覆盖：独立进程竞争（`test_p1a_regressions.py`）、重启持久与重放（`test_postgres.py`）、授权/撤权/脱敏/重放复核（`test_auth.py`）、HTTP 与 SDK 错误映射（`test_http.py`）、真实 TCP 提交后响应丢失（`test_http_postgres.py`）、snapshot 上限/TTL/跨 principal（`test_snapshots.py`）、编解码（`test_codec.py`）。
- NATS 夹具：同一 `conftest.py` 用 `docker run --rm` 起隔离 NATS（官方 `nats:2.11-alpine`，`--pull=never`，随机名称与标签，128 MiB 内存、1 CPU，数据在 64 MiB tmpfs，只绑 `127.0.0.1` 随机端口；随机 token 经 `docker exec` 的 stdin 写入配置，不进 argv、环境或诊断）。需同时设 `EAR_RUN_NATS_TESTS=1` 与 `EAR_RUN_POSTGRES_TESTS=1`，只设前者会 `pytest.fail` 而不静默 skip；设置 `EAR_NATS_TEST_DSN` 同样 `pytest.fail`，**不支持外部 NATS**。
- Relay 覆盖见 `test_relay_unit.py`、`test_relay_schema.py`、`test_relay.py`；消费者与重配置见 `test_consumer*.py`、`test_marker_identity.py`、`test_reconfiguration.py`。用临时 PostgreSQL/NATS 验证实际并发与 broker 投递；老版本 SDK 另做端到端兼容验证，当前 SDK 保留 `dependency_cycle` 回归。

### 读写闸测试复核（2026-12-04）

**交付前已取得单次全量全绿：6514 passed、81 skipped、0 failed、5 warnings，1137.35 秒。** 验证代码为 `64e6a83`；后续仅更新本文验证记录。最终命令为 `EAR_RUN_POSTGRES_TESTS=1 EAR_RUN_NATS_TESTS=1 uv run pytest -x`，收集的 6595 项全部处理完。`-x` 只在失败时停止，本次未触发；没有筛选、自动重试或新增跳过条件。81 项跳过按现有测试门控执行，不代表全部可选集成都已开启。

- 环境：`origin/dev` 的 `a383a37` 与分支 `64e6a83` 用 `git archive` 放入同一临时 Debian 13 / Linux aarch64 容器的可写目录，各自通过 `uv sync --locked` 建立 Python 3.12.16 `.venv`，不挂载 Mac `.venv`。全程设置 `EAR_RUN_POSTGRES_TESTS=1 EAR_RUN_NATS_TESTS=1`，只用合成数据和夹具创建的临时 PostgreSQL/NATS。
- 单项对照：`tests/test_mvp_worker.py::test_automatic_timeline_legacy_review_exact_pinned_one_trial[original_pins]` 两边各单独运行 **100 次，均 100 passed / 0 failed / 0 skipped**；每次启动独立 pytest 进程，逐轮交替先跑 dev 或分支。200 份 JUnit 均核对为实际执行 1 项、无失败/错误/跳过。该用例实际使用 `SyntheticStorage` / `MemoryStorage` 和模拟 HTTP，不经过 PostgreSQL advisory gate；测试、worker、内存存储、提取 orchestration 及 `uv.lock` 在两边的 SHA-256 相同。未复现历史错误，证据不支持共享锁竞态或可见性回归；也不能据此声称已证明 dev 不稳定。未修改该测试或提取逻辑。
- MCP：`modules/core/api/tests/test_mcp.py::test_project_command_lists_tools_without_dotenv` 在可写 Linux 副本中单项 **1 passed，2.27 秒**，并在最终全量中通过。此前子进程尝试替换只读挂载的 Mac `.venv`，报 `Read-only file system (os error 30)`；可写源码和独立 Linux `.venv` 消除了该环境失败，无需改测试。
- README 检查：同一 Linux 副本的 `uv run ruff check .`、`uv run ruff format --check .`、`uv run pyright` 通过（548 个 Python 文件格式不变，Pyright 0 errors）。`uv run python tools/check_docs.py --base origin/dev` 在实际 Git worktree 通过；人工核对分类锚点、相对链接及审核字段未改动。
- 新增真实 PostgreSQL 读写闸回归 7 项在最终全量中全部通过，覆盖共享读并发、读阻塞写／排队写阻塞后续读、撤权／轮换／grant 提交后读取重新认证，以及并发 snapshot 创建不突破主体上限。snapshot 创建仍独占，没有改变锁分类。CommitUnknown、回执、commit_seq 等原有测试随整套通过。

复核过程保留失败，不将定向复跑拼接成全量通过：

| 本轮全仓库尝试 | 命令 | 结果与限制 |
|---|---|---|
| 1 | `uv run pytest` | 6513 passed、1 failed、81 skipped，1104.41 秒；八步 `[normal]` 在 extraction 启动阶段的本地 `--healthcheck` 返回 1、stdout/stderr 为空，尚未开始业务八步 |
| 2 | `uv run pytest` | 6513 passed、1 failed、81 skipped，1499.74 秒；三 worker 集成重判出现 `gateway_outcome_unknown`，等待 Finish 超过 180 秒 |
| 3 | `uv run pytest` | 八步 `[lookup-recovery]` 的 attribution 本地健康检查返回 1 后主动中断；1856 passed、1 failed、67 skipped，214.95 秒；不是完整运行 |
| 4 | `uv run pytest` | 迁移用例 `test_explicit_v9_to_v10_migration_preserves_request_history` 失败后主动中断；pytest teardown 又报内部 `KeyError`，没有原断言堆栈或完整汇总 |
| 5 | `uv run pytest -x` | 598 passed、1 failed、55 skipped，181.67 秒；八步 `[lookup-recovery]` 重判出现 `gateway_outcome_unknown` 并等待 Finish 超时，失败即停 |
| 6 | `uv run pytest -x` | **6514 passed、81 skipped、0 failed，1137.35 秒；单次完整全绿** |

排查边界：dev 单独复跑八步 `[normal]` 为 1 passed（46.74 秒），三 worker 为 1 passed（43.04 秒）。健康检查只读本地元数据、不访问数据库；临时 dev 诊断副本增加返回 False 分支观测后，三个集成用例 3 passed（256.54 秒），未捕获拒绝。第二轮失败留下的合成网关 journal 为 success/saved；另一次分支诊断复现了 preflight 返回 `403 invalid_call_context`，被调用方折叠为结果未知（2 passed、1 failed，195.09 秒）。再增加 preflight 分支观测的两轮均 3 passed（127.78 / 122.22 秒），未定位最内层拒绝条件。迁移单项复跑 1 passed（2.57 秒），整个 `test_completion.py` 73 passed（26.74 秒）。这些偶发失败根因仍未解决，不宣称已修复或已证明全都来自 dev。所有临时观测均仅在容器副本内，最终全量前已恢复并核对 SHA-256；未修改仓库测试、超时或业务代码。

单项复现命令（对照分别在两个可写源码目录执行 100 次）：

```sh
EAR_RUN_POSTGRES_TESTS=1 EAR_RUN_NATS_TESTS=1 uv run --locked pytest -q \
  'tests/test_mvp_worker.py::test_automatic_timeline_legacy_review_exact_pinned_one_trial[original_pins]'
EAR_RUN_POSTGRES_TESTS=1 EAR_RUN_NATS_TESTS=1 uv run pytest -q \
  modules/core/api/tests/test_mcp.py::test_project_command_lists_tools_without_dotenv
EAR_RUN_POSTGRES_TESTS=1 EAR_RUN_NATS_TESTS=1 uv run pytest -x
```

本机复核材料：`/tmp/ear-gate-followup-evidence/compare/` 保存逐次 JUnit/log 与 summary；`/tmp/ear-gate-followup-evidence/environment.json` 保存环境与源码摘要；最终全量日志为 `/tmp/ear-gate-followup-full-6.log`，此前尝试和诊断日志同前缀保留。这些临时文件不随仓库分发。

此前只读挂载环境全量为 6511 passed、3 failed、81 skipped；除 legacy-trial 和 MCP 外，网关测试替身缺少 `shared` 参数，已在 `64e6a83` 适配并断言共享选择。Mac 原生 Pyright 曾报 28 项 Linux API／平台分支错误，pytest 受 Linux-only 解码器收集检查阻断，不能算 Mac 全量通过；不是沙箱拒绝。backup、隔离 API/gateway 镜像部署、浏览器等可选门控未额外开启；生产、真实数据和模型未验证。锁公平性测试是在有界事务下观察排队顺序与完成期限，不是生产 SLA。

### 读写闸合成负载复核（2026-12-04）

基线为 `a383a37` 的独占准入行为；[复现脚本](../scripts/benchmark_gate.py)在同一实现上仅把读锁入口替换回原 `writer()`，避免其他代码差异。仅用测试夹具创建本机 PostgreSQL 17.11 临时容器（1 CPU、512 MiB，数据在 tmpfs），未访问外部 DSN、真实数据或生产进程。8 个持续读取客户端 + 1 个持续写客户端；每轮新库、100 条合成 activity 起始记录，读取为 `query(limit=100)`，写入为单条 Create，均经过 StorageService 认证与原有每请求连接；不含 HTTP。按独占／共享／共享／独占顺序各运行 10 秒，最终测量期间没有本任务的其他测试并行运行。

```sh
EAR_RUN_POSTGRES_TESTS=1 uv run python modules/core/storage/scripts/benchmark_gate.py
```

| 轮次／锁 | 读请求数 | 读吞吐 req/s | 读 p50 / p99 ms | 写请求数 | 写 p50 / p99 / max ms |
|---|---:|---:|---:|---:|---:|
| 1／独占基线 | 875 | 86.58 | 90.68 / 110.15 | 109 | 90.98 / 107.47 / 108.11 |
| 2／共享读取 | 1265 | 125.94 | 65.11 / 91.55 | 158 | 64.39 / 89.00 / 91.40 |
| 3／共享读取 | 1226 | 122.06 | 64.78 / 96.90 | 153 | 62.92 / 96.90 / 104.43 |
| 4／独占基线 | 864 | 85.48 | 92.11 / 113.82 | 108 | 92.05 / 111.69 / 122.43 |

两轮吞吐均值从 86.03 提升到 124.00 req/s（约 +44.1%）；共享轮写请求持续完成，最大写延迟 104.43 ms。这是上述合成查询负载的测量，不外推为 HTTP、生产负载、ID 读取或 snapshot 创建的收益；后两类仍保守独占。测试与性能改善分别取证。

## 10. 参考资料

- 参考（实现参考，非版本承诺）：
  - PostgreSQL 17 显式锁定：https://www.postgresql.org/docs/17/explicit-locking.html
  - psycopg 3 事务管理：https://www.psycopg.org/psycopg3/docs/basic/transactions.html
  - NATS JetStream：https://docs.nats.io/concepts/jetstream
  - NATS JetStream 流配置与去重窗口：https://docs.nats.io/nats-concepts/jetstream/streams
  - FastAPI 并发与 `def` 路由：https://fastapi.tiangolo.com/async/
