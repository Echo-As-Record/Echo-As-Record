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
- 请求中的模块名不采信；principal 只来自 token。每个操作在全局写闸下重新认证并读取授权，撤权在其提交后对之后受理的操作立即生效。
- 授权模型：没有隐式授权（包括所有者读自己的类型）；一行 grant 即读权限，`can_subscribe` 是该行上的附加能力（用于持久消费者的投递过滤）。写入需要单写者所有权，**并**对本批实际读到的输入类型（目标、cause、依赖引用、被引用对象等）有读权限，隐式时间来源读取也不得成为存在性预言。
- 读授权覆盖全部 Reader 路径；依赖两端都检查，计数与查询同权，反向/过时依赖只返回可读条目；无权与不存在对外不可区分，错误详情脱敏。
- 核心/插件来源：`bootstrap` 写入受信核心登记表；插件可经管理反馈动态注册。`Registry.extend` / `extend_core` 仍只是构造时的静态登记表。

## 4. 写事务与并发（实际）

- 每个操作一个短 `READ COMMITTED` 事务，第一步取得事务级 advisory 锁 `WRITER_GATE`（`schema.py` 常量）。**写批次、普通读取、snapshot 创建/读取和 `AuthOperator` 管理共用同一闸**，取闸后再认证和读取校验数据。后续优化须保留事务边界与请求内资源上限。
- 事务内只做校验与写入，不等待模型、外部 HTTP 或用户输入；锁随提交/回滚释放，方法返回后不残留锁。
- 每次提交在闸下分配单调 `commit_seq`（`storage.meta`），用于在本存储实例内排序 Outbox。
- 批末检查（完整登记、新鲜度、无环、核心不依赖插件）复用 `engine.py` 的共享逻辑，在同一事务、闸下对**有界当前图投影**执行。`repository.Limits` 默认：10 000 节点、50 000 依赖边、32 MiB 投影、每批 2 000 操作、8 MiB 请求；超限抛 `ProjectionLimit`，整批不提交。依赖边预算针对本批相关投影，见[依赖校验的读取范围](interface.md#写入依赖校验的读取范围)；语义对象仍受投影预算约束。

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
- 创建：在全局 `WRITER_GATE` 下的短 `READ COMMITTED` 读写事务中，按创建者当时的读授权把可读数据物化到 `snapshot_items`，写入租约 `snapshot_leases`（含 `commit_seq` 参考值、条目数、字节数、到期时间）后提交。不保持跨请求事务或锁。
- 上限（`SnapshotLimits` 默认）：每个 snapshot 50 000 行、32 MiB；每 principal 4 个活跃租约；TTL 默认 300 s、最大 3600 s。超限直接报错，成功后返回完整授权视图。
- 读取：每次读取都复核 token、租约归属、`expires_at > clock_timestamp()` 和该 principal 当前读权限；他人租约、过期、principal 失效与不存在同一错误。可见范围取创建时物化范围与当前授权的交集。
- 清理：`sweep_expired(dsn, batch_size=100)` 分批删除过期租约及条目；可手动执行 `ear-storage snapshot-sweep --batch-size 100`；无内置定时调度。
- 实时 query 分页使用 offset，每次请求可看到当时的数据；需要跨页一致时用 snapshot。

## 8. 迁移、Outbox Relay 与能力启用

- 迁移：`ear-storage migrate` 显式逐级执行 [`schema.py`](../src/ear_storage/schema.py) 中的 DDL，当前 `SCHEMA_VERSION = 14`。已发布 revision 不原地改写；启动不自动迁移或重建，`check_schema` 不匹配即拒绝。旧版升级保留记录、依赖和 Outbox 的回归见 `test_relay_schema.py`；生产升级不在本文范围内。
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

## 10. 参考资料

- 参考（实现参考，非版本承诺）：
  - PostgreSQL 17 显式锁定：https://www.postgresql.org/docs/17/explicit-locking.html
  - psycopg 3 事务管理：https://www.psycopg.org/psycopg3/docs/basic/transactions.html
  - NATS JetStream：https://docs.nats.io/concepts/jetstream
  - NATS JetStream 流配置与去重窗口：https://docs.nats.io/nats-concepts/jetstream/streams
  - FastAPI 并发与 `def` 路由：https://fastapi.tiangolo.com/async/
