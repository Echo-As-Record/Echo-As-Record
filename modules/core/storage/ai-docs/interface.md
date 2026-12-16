---
audience: ai
doc-type: guide
based-on: docs/modules/storage.md、ADR-0001、contracts/；当前 ear_storage_client、ear_contracts、ear_storage 的接口、实现及对应测试
---

# 存储 SDK 使用与实现导航

面向开发代理的工程指南。产品职责、跨模块保证和未决语义见[人的接口说明](../../../../docs/modules/storage.md)。字段以 contracts 为准，调用签名以当前代码为准；两者有偏差时按[已确认决策及其规范落点](../../../../docs/decisions/mvp-confirmed-decisions.md)处理。

<a id="0-当前代码与新目标不能混淆"></a>

## 0. 接口范围与部署轮廓

本页说明当前可调用的 SDK 和服务接口。单进程 `MemoryStorage` 用自报模块名，仅供开发与测试；真实认证、跨进程并发和持久化使用独立服务验证。默认 PostgreSQL 登记与显式启用的核心轮廓不同；初始化与兼容见[部署指南](deployment.md)。

远程客户端调用规则（以 `modules/core/storage/client/src/ear_storage_client/remote.py`、`remote_errors.py` 为准）：

- 模块身份只来自部署签发的 token。部署内 `AuthOperator` 负责签发，业务代码只使用部署显式注入的凭据。SDK 使用显式配置，由调用方控制重试。
- `write(ops, context, request_id=None)` 默认生成 UUIDv7。遇到 `CommitUnknown` 时，显式用 `e.request_id` 与原 ops、context 重放，即使使用的是 `write_with_retry`。冲突按第 3 节处理。
- `snapshot()` 创建有界持久租约（默认 TTL 300 s，上限见[持久化指南](persistent-service-plan.md#7-远程-snapshot实际)），超限报 `ResourceLimit`，过期或不可用报 `SnapshotUnavailable`。每次读取复核当前授权；持共享读锁还原同一快照时，同一消费者的历史处理标记共享一次当前归属查询，权限复用限于该请求。可信归属 worker 只能请求与自身身份同名的归属 profile：人物与地点分别为 `recording_attribution` 和 `location_attribution`，可信仅转写提取 worker 可请求 `snapshot(profile="transcript_extraction")`；这两种配置省略依赖组和边，依赖查询返回拒绝。仅转写配置在 SQL 统计行数和字节数之前，只保留 `transcript_segment`、`feedback` 两种原始记录及其类型登记和集合修订；非原始类型、处理标记和因果读授权规则不变。旧租约仍按实际存储大小复核上限，但重新打开时不暴露配置之外的原始记录及其类型元数据。默认、归属和历史执行快照的原始记录范围不变。
- 上述两个归属 profile 共用两个独立的存储端优化开关，均默认关闭，仅精确设置为 `1` 时启用。`EAR_ATTR_GROUP_VISIBILITY` 优化创建租约时系统记录的可见性计算；`EAR_ATTR_SCOPED_READS` 仅在租约标记与当前归属身份完全一致时按目标行读取。未指定 profile 或不支持局部读取的操作仍完整加载；两条路径都复核租约权限、整租约容量和完成索引标记，不扩大跨域读取范围。
- 远程 `subscribe`（签名以 `remote.py` 为准）向服务注册持久 consumer。调用方用 `poll_once()` 或 `run_until_idle(max_deliveries=100)` 驱动投递；`max_deliveries` 接受 1–10 000，轮询轮数也受同一有界泵限制。
- 只投递有读权限且带 `can_subscribe` 的类型的 `data_changed`；`reevaluation_requested` 只投给该类型的 writer，目标类型须可读、获准订阅且有 `supports_reevaluation`，请求起因也须通过授权复核。注册默认从已发布的最大 stream seq 之后接收；已有恢复交接的类型按对应 watermark 接续。显式 `from_beginning` 仅供策略列出的核心类型所属模块；插件历史补处理经管理反馈显式发起。改变现有订阅须经存储管理反馈完整重配置；重新注册沿用原配置。新增类型只收切换后的事件，原有积压保留。
- 语义是有限去重的**至少一次**：同一事件可能重投，handler 必须把业务写入与 `MarkProcessed` 放同一批；consumer 名必须属于本 principal。默认租约 30 秒、broker ack wait 60 秒、最多尝试 5 次、退避 1–60 秒（`ConsumerPolicy`）。租约过期的 ack/nack 得到确定的 `DeliveryExpired`（HTTP 410），之后会重投同一事件；超过最大尝试次数入死信，`replay` 只放回同一 consumer。旧消费标记没有 principal 时不自动认领，须由部署方用 `AuthOperator.reserve_consumer_identity` / `adopt_consumer_markers` 显式处理。
- 读取须有显式 grant（包括读本模块类型）；无权与不存在使用同一响应。

## 1. 先定位代码

| 内容 | 路径（仓库根相对） |
|---|---|
| 公共读取/写入/订阅接口 | `modules/core/storage/client/src/ear_storage_client/protocol.py` |
| 写操作与参数 | `modules/core/storage/client/src/ear_storage_client/ops.py` |
| 结果、冲突、异常 | `results.py`、`errors.py`（同包） |
| 查询与分页 | `queries.py`（同包） |
| Context 与反馈传播 | `context.py`（同包） |
| 参考实现、进程内事件队列 | `memory.py`（同包） |
| 合成数据工具 | `testing.py`（同包，仅开发/测试） |
| 远程 SDK | `remote.py`、`remote_errors.py`、`wire.py`、`consumer_wire.py`；共享校验逻辑 `engine.py`（同包） |
| 服务实现 | `modules/core/storage/src/ear_storage/`（`schema`、`repository`、`backend`、`auth`、`service`、`snapshots`、`reader`、`http`、`cli`、`relay`、`consumers`、`consumer_broker`、`management`、`management_input`、`credentials`、`reconfiguration`）；测试 `modules/core/storage/tests/`（Relay：`test_relay*.py`；消费者：`test_consumer*.py`、`test_marker_identity.py`、`test_p2b_mustfix.py`；管理：`test_management*.py`；凭据：`test_credentials*.py`；重配置：`test_reconfiguration.py`） |
| 公共模型与注册表 | `modules/core/framework/contracts/src/ear_contracts/` |
| 调用记录 | 模型 `modules/core/framework/contracts/src/ear_contracts/calls.py`；正文策略 `modules/core/storage/client/src/ear_storage_client/model_body.py`；契约 `contracts/records/llm-call-record.schema.json`；测试 `modules/core/storage/tests/test_llm_calls.py`、`test_model_bodies.py` |
| 历史恢复 | `modules/core/storage/src/ear_storage/history.py`（授权、范围、切换、`job_status`）、`history_execution.py`（所属方 `claim` / `commit`）、`history_scheduler.py`（供依赖分析的 `list_reevaluations` / `attach` / `claim_assignment`）；管理输入 `management_input.py`；迁移 `schema.py` `DDL_V11`–`DDL_V14`；SDK `modules/core/storage/client/src/ear_storage_client/remote.py`；测试 `modules/core/storage/tests/test_history*.py`、`test_recovery_fixes.py` |
| 插件目录与调用预检 | SDK `modules/core/storage/client/src/ear_storage_client/preflight.py`（`LLMCallPreflight`、`LLMPreflightClient`、`validate_preflight`）、`remote.py`（`list_plugin_directory`、`call_id_occupied`、`preflight_llm_call`）、`engine.py` / `memory.py`（内存版 `call_id_occupied`、`preflight_llm_call`，仅测试用）；服务 `modules/core/storage/src/ear_storage/service.py`、`http.py`；测试 `modules/core/storage/client/tests/test_plugin_directory.py`、`modules/core/storage/tests/test_llm_preflight.py`、`modules/core/storage/tests/test_api_gateway_integration.py` |
| 行为测试 | `modules/core/storage/client/tests/test_memory.py`；P0a 回归 `test_memory_regressions.py`；P0b `test_p0_sdk_models.py`、`test_p0_memory_dependencies.py`（同目录）；契约模型 `modules/core/framework/contracts/tests/test_p0_contract_models.py` |

业务模块使用 `StorageClient` 公开接口。PostgreSQL 服务的基础路由、表、Relay 与限制见[工程指南](persistent-service-plan.md)；业务模块通过存储 HTTP 代理使用远程持久消费者。数据库表和 NATS 连接由服务管理。

## 2. 最小可运行示例（合成数据）

```python
from ear_contracts import DataChanged, Event
from ear_storage_client import AppendRaw, Context, MarkProcessed, MemoryStorage
from ear_storage_client.testing import make_sequential

storage = MemoryStorage(duplicate_delivery=True)
adapter = storage.client("adapter")
consumer = storage.client("recording_attribution")
seen = []

def on_event(event: Event) -> None:
    if not isinstance(event, DataChanged) or event.data_type != "voiceprint":
        return
    current = consumer.get(event.data_id)
    assert current is not None
    result = consumer.write(
        [MarkProcessed("recording_attribution.demo", event.event_id)], Context.of(event)
    )
    if result.conflict is not None and result.conflict.reason == "already_processed":
        return
    result.check()
    seen.append(current.id)

consumer.subscribe("recording_attribution.demo", on_event)
record = make_sequential("voiceprint", {"sample": "synthetic"}, start="2026-10-29T06:05:12Z")
adapter.write([AppendRaw(record)], Context.system()).check()
storage.run_until_idle()
assert seen == [record.id]
```

示例演示内存消费标记。真实消费方应把业务写入和 `MarkProcessed` 放在同一批；批次原子性覆盖存储写入，外部副作用须由执行方另行保证幂等和恢复。

## 3. 写入调用

入口为 `client.write(ops, context)`。常用操作包括 `AppendRaw`、`Create`、`Update`、`Supersede`、`RegisterDependencies`、`PutSystemRecord`、`PublishReevaluation`、`MarkProcessed`；完整操作集与签名见[操作定义](../../../../modules/core/storage/client/src/ear_storage_client/ops.py)。

- `AppendRaw` 写入前按登记项 `is_sequential_record` 检查封装。预处理器提交 `NewSequentialRecord`；直接反馈等仍提交 `NewRawRecord`。时序记录的渠道、处理版本、显示文本及去重范围见[时序记录契约](../../../../docs/modules/sequential-records.md)。
- `Context.system()`：系统行为；`Context.feedback(id)`：反馈执行；`Context.of(event)`：沿用触发上下文；仅依赖分析构造请求时用 `.deeper()`。
- `skip_history` 在每个 Create/Update/Supersede 上设置，不放 Context。
- 新对象 ID 由 `ear_contracts.new_id()` 生成。重试计划不要无意改变本应稳定的 ID 或去重键。
- `client.write([EditTranscriptText(id, expected_version, text)], Context.system())` 仅供有 `transcript_segment` 读授权的 `api` 主体；服务端在重放前也复核权限，不授予普通写权。文字必须非空白、最多 8192 个字符、无 NUL；旧记录缺少字符串 `payload.text` 或 `text_truncated=true` 时拒绝修改。先校验版本，再比较原文；相同返回 `unchanged`，否则原 ID 下追加版本并推进集合修订。`display_text` 若以非空原文结尾则仅替换该后缀，否则直接用新文字。返回 `written`，不产生事件。错误类型或不存在为 `not_found`，版本不符为 `version_mismatch`（`details.current_version`），不要盲目重试覆盖其他人的修改。首次 `AppendRaw` 去重回执仍指版本 1。
- `Update` 传完整 payload 和必填 expected_version；`PutSystemRecord` 用 expected_revision。遇到可重试版本冲突时须按当前状态重算。
- `WriteResult.results` 按操作对应；outcome 为 written/unchanged/deduplicated。`conflict` 表示整批拒绝；`.check()` 才会把冲突转成异常。
- 常见冲突：version_mismatch、object_superseded、not_found、dedup_key_exists、unique_field_taken、member_taken、stale_dependency、revision_mismatch、id_exists、already_processed、dependency_cycle（不可重试：需改变依赖关系本身）。以 `results.py` 的 retryable 定义为准；不认识的原因按不可重试处理。
- `write_with_retry` 做快照读取、重新计算、有限重试，**最终仍可能返回 conflict**。消费 handler 不得忽略结果后正常退出，否则内存总线会当成成功。
- 权限/请求错误为 `PermissionDenied` / `InvalidRequest`；先修正授权或请求再提交。

## 4. 读取与查询

`get`、`get_version`、`history` 读取对象；`get_many` 批量读取，缺失项不在字典中；系统记录用 `get_system_record`。`history` 对原始数据返回空列表，用 `get_version(id, 1)` 读取原始版本，已纠正的转写可用 `get_version(id, n)` 逐版读取。

`Query` 支持 time、where、contains、unreferenced_by、source_user、collection_channel_id、include_superseded、order、limit、cursor。`source_user` 仅适用于非时序的直接原始记录；对时序记录可用 `collection_channel_id` 按具体渠道过滤，先过滤再分页。批量分页使用 offset，每次实时查询可看到不同状态；需要稳定的跨页读取时使用 snapshot。

| 调用表达式 | 用途 |
|---|---|
| `Query("voiceprint", unreferenced_by=("person_attribution", "subject_id"))` | 待归属声纹 |
| `Query("gps_point", time=rng, unreferenced_by=("place_attribution", "subject_id"))` | 配合 count 做提取前置检查 |
| `Query("place_attribution", time=rng)` | 时间内的地点归属关系 |
| `Query("person_attribution", where={"target_id": pid})` | 归属某个人物的数据 |
| `Query("person", contains={"references": vid})` | 声纹是哪位人物的参考 |
| `Query("extraction_run", where={"status": "succeeded"})` | 成功提取记录 |

归属关系的事件时间由存储从 `subject_id` 指向的原始数据复制，调用方不要显式填写；活动、产物等有时间的对象由写入方填写。

当前内存实现的写入提交后立即可读，事件在提交后入队；消费者读取时可能已看到更新的版本，复核事件版本应使用 get_version。get_many 的各项基于同一时刻，snapshot 内的多次读取基于同一视图；远程快照的租约和授权边界见第 0 节。

**集合守护**：需要确认某类型集合在提交时仍匹配所读版本时，在同一 snapshot 内执行 `Query` 和 `type_revision(data_type)`，再在批中加入 `AssertTypeRevision(data_type, expected_revision)`。仅在提交期于批开始与批末做原子校验；守护本身只读。修订不匹配返回可重试冲突 `collection_changed`，应在新 snapshot 中重查重算。只有实际业务写入与终止版本增加修订；unchanged、去重、刷新依赖登记、重放与回滚保留原值。需该类型的读权限，未知类型和无权类型返回相同错误。守护只检查当前集合修订；需要重判历史时另按管理流程发起。revision 8 的旧快照缺少 revision 元数据时 `type_revision` 明确失败。验证见 SDK 与服务侧的 `test_type_revisions.py`。

表中 rng/pid/vid 为调用方变量。完整 payload schema 及字段需与归属和活动提取确认。

`unreferenced_by` 的引用方现在也支持 `raw_record`，例如 `Query("gps_point", unreferenced_by=("gps_geocode", "gps_point_id"))`。扫描引用方的 payload 顶层字符串字段；原始记录全部有效，有版本数据仅当前未替代版有效，系统记录仍不支持。引用方与被查类型均须有读权限；query/count/snapshot 语义一致。不需要将引用字段登记为 unique_fields；gps_geocode 允许不同 provider 的追加结果。依据[已采纳 GPS 提案](../../../../docs/proposals/gps-reverse-geocoding.md)。已有数据库需显式可信 bootstrap 登记新增核心类型，再补发读授权。

## 5. 依赖登记：当前实现的调用注意事项

- 每次 `RegisterDependencies` **整体替换该依赖方版本的完整依赖集合**，必须提交全部依赖；漏传旧依赖会移除它们及其反向索引。
- `depends_on` 接受 `VersionRef` 与 `DependencyInput(ref, fields)` 的混合序列。`VersionRef` 等同 `DependencyInput(ref)`，依赖整个对象。带 `fields` 额外字段的 `VersionRef` 以 `InvalidRequest` 拒绝（以前被静默丢弃），字段依赖必须用 `DependencyInput`。
- `fields` 是被依赖方 payload 的顶层键集合，任意字符串（含空串），自动去重排序；空集合、单个字符串、非字符串元素拒绝。同一对象同版本多次出现时合并（任一项为整个对象则按整个对象，否则取并集）；版本或类型不同拒绝。
- 默认 dependent_version 为同批前面操作执行后的当前版本。可显式传入预期依赖方版本。
- 普通 Create/Update 可省略来源登记；`requires_dependencies` 作为兼容元数据保留，即使为 true 也不强制普通写入登记。新版本不继承旧登记，历史版本仍可按权限读取；unchanged 沿用当前版本，已登记来源仍需读授权和新鲜度检查。为确保原子性，建议写入与显式登记同批提交。兼容协议 `FinishReevaluation` 成功完成有效目标时仍要求同批登记。
- 批末检查：本批登记或重算、且最终仍为当前有效版本的依赖按最终状态复查新鲜度（`stale_dependency`）；当前有效对象图成环返回 `dependency_cycle`（`details.path` 给出环路径）；核心类型依赖插件类型为 `InvalidRequest`。其他对象已有的过时依赖不影响提交。内存实现的核心/插件来源由构造时的登记表决定（`extend` 为插件、`extend_core` 为受信核心）；持久化服务按数据库里的可信核心来源和运行时插件登记区分。
- 内容无变化时也可刷新依赖登记，不产生新的业务版本或 data_changed。
- 整个对象模式只允许登记未整体替代的当前输入版本；字段模式允许登记较旧版本，只要所选字段的值（`canonical_json` 比较，`1`≠`1.0`、缺失≠null）与当前版本相同且未终止。规则选择与失效的业务语义见[设计 §7.4](../../../../docs/design/design-v1.2.md#74-规则与重判mvp)，不由存储执行。
- `dependency_set(id, version=None)` 返回完整依赖集：从未登记为 None，显式空集为 `empty=True`；同集重复登记为 unchanged，不改 `registered_at`。`dependencies_of` 查输入（无法区分空集与未登记）；`dependents_of` 查反向依赖；`stale_dependencies` 查过时依赖（整个对象按版本、字段模式按字段值，整体替代始终过时），默认只看有效的当前依赖方，结果带 `fields`。

## 6. 事件与测试工具

两种事件的模型位于 [ear_contracts/events.py](../../../../modules/core/framework/contracts/src/ear_contracts/events.py)；未知事件由 parse_event 返回 None，调用方忽略。不要新增未经决策的第三种事件。

`subscribe(consumer, handler, event_types=None, from_beginning=False)` 的 consumer 必须为本模块名或以“模块名.”开头。handler 抛异常触发重投，超过次数进入 dead_letters。以上是内存实现；远程订阅的规则见第 0 节。

便携提取可用 `RemoteStorageClient.manual_feedback_event(feedback_id)`（`POST /v1/extraction/manual-feedback-event`，请求体只含 `feedback_id`）核对一次显式手动 `extract` 的原始事件。调用者须为该账号现有 `extraction.jobs` 消费者所属身份，具备当前读、订阅和起因权限。响应为 `{"codec":1,"event":…}`；查不到匹配的 API 回执及已投递事件则 `event:null`，不另造任务号。查询不发消息、不领取/确认队列、不改变处理标记；用户本次授权与原业务写入仍分别检查。

handler 内写入的固定处理方式（见第 2 节示例）：`already_processed` 表示之前已提交，可正常 return；其余情况调用 `result.check()`，把冲突转成异常以触发重投。可重试冲突按当前快照重算；与本 consumer 无关的事件可以直接 return。总线把 handler 正常退出视为成功。

内存测试工具有 `duplicate_delivery=True`、`max_attempts`、`run_until_idle()`、`dead_letters`、`storage.events` 和 from_beginning 重放。测试范围为进程内；跨进程持久化和外部动作幂等分别验证。`run_until_idle` 中同一 consumer 同时只处理一个事件：其他 runner 或 handler 内嵌套调用跳过该 consumer，由持有者继续投递。超过 `max_deliveries` 时抛出 RuntimeError，剩余事件保留在队列中；handler 抛出 `BaseException` 时释放在途标记，该次投递可能丢失。

### 重判完成与多起因

**重判完成记录**：存储通过权威索引验证请求和所属方；只有登记表显式声明 `reevaluation_result` 能力的类型受完成协议保护，旧同名类型保持兼容。活动提取的入队 marker 确认入队，业务完成查所属方的完成记录。调用签名以 `ear_storage_client/completion.py` 为准；测试见 `test_completion*.py`。

**多起因**：`cause` / `root` / `depth` 保持主起因含义；额外来源放在 `additional_causes`，每项（`TracedCause`）只有 `cause`、`root_feedback_id`、`depth` 三个字段，没有 `request_event_id` 或 `trigger_request_event_id`。请求关联在别处：`request_event_id` 位于 Context、语义记录与 `DataChanged`；`ReevaluationRequested.trigger_request_event_id` 指向上游请求。关联须是真实已提交的请求，不能指向自身。处理中新增的来源须先在 Context 预合并，并与 Finish 一致，后续事件才会带上。存储逐 origin 复核读权限（含历史、结果、消费者投递与旧消费者代的待确认消息）。测试见 `test_multi_causality*.py`、`test_causality_context_guard.py`。

### 调用记录 `llm_call`

签名以 `calls.py`、`ops.py` 为准。登记固定为 `llm_call`（`system_record`，writer 为 `llm_gateway`，`llm_call_metadata=true`）；正文由独立的 `ModelBodyPolicy` 控制。只有模型网关能用 `PutSystemRecord` 为每个逻辑调用写一次不可替换的终态（`success` / `failed`）`LLMCallRecord`，envelope id 即 call_id，通过查询读取系统记录。`caller_module` / `model` 保存网关的断言；身份认证以各自的凭据及服务端授权为准。带 `request_event_id` 时须指向真实已提交请求，存储保存该请求的全部起因，并在每次读取时复核全部起因类型的读权限。按调用方或根反馈查询用现有 `Query("llm_call", where={"caller_module": ..., "root_feedback_id": ...})` 与 `count`。

**正文策略**：默认只存 metadata。`request_text` / `response_text`（严格字符串，null 或省略视为未提供，空串算提供）只在部署方显式开启 `ModelBodyPolicy` 且调用方在范围内时可写（默认关闭、两项累计 UTF-8 上限 64 KiB、`allowed_callers=None` 全部允许、`()` 全部拒绝），写请求本身不能开启。`serve` 的 `EAR_MODEL_BODY_ENABLED` 只认小写 `true` / `false`，`EAR_MODEL_BODY_MAX_BYTES` 是正十进制整数，`EAR_MODEL_BODY_ALLOWED_CALLERS` 为逗号分隔的精确模块名（未设为全部，空串为无）；非法配置拒绝启动。只放调用方显式提供的文本，不得含凭据或 API key。关闭后拒绝新正文写入；已提交的同一请求 ID 仍可按当前授权重放，回执不含正文。旧正文仍按类型/起因 ACL 可读，不删除、无 TTL；读取没有逐字段 ACL。缺此类型的库需显式可信登记；`migrate` 不会补登记。字段见[调用记录契约](../../../../contracts/records/llm-call-record.schema.json)。

### 管理反馈与订阅重配置

`POST /v1/management/requests`（202）要求 `api` 的可信管理员；`manage-worker` 消费 `plugin_management_feedback`，存储单写 `plugin_management_result`。动作以 [`management_input.py`](../src/ear_storage/management_input.py) 为准。`retry_task` 用新的请求 ID 加原 `target_feedback_id`，复核管理员和原 consumer 的归属。`status` 报告存储生命周期；运行状态通过对应进程探针查看。

- `rotate_credentials` 先作废旧 token；`revoke_credentials` 停用对应身份并使待领取项失效。`POST /v1/management/credentials/{feedback_id}/claim` 只允许仍为活跃可信管理员的原提交者，在 300 秒内、任务成功且模块资源和身份修订仍匹配时领取一次（`Cache-Control: no-store`）。数据库只存摘要，响应遗失须提交新的轮换反馈；轮换不自动恢复授权或启用模块。
- 收缩权限先关闭授权闸门，broker 准备失败也不放开。重配置在事务外准备多个 consumer 资源，在数据库内原子切换；新增类型从切换 watermark 之后接收，原有积压保留。owner、授权或凭据 epoch 变化会使准备失效；已停用或撤销身份不会因切换复活。退役代 ack 在权限不足时记为 `retired_ack_cleanup_pending`，不挡当前已授权的投递；普通 ack 仍复核当前授权。已有受管 consumer 时，降为无订阅可能报 `consumer_reconfiguration_required`（以 `management.py` 为准）。

### 插件目录、调用预检与 call_id 占用检查

签名以 `preflight.py`、`remote.py`、`http.py`、`service.py` 为准。

- **管理目录** `RemoteStorageClient.list_plugin_directory(*, limit=50, after="")`，对应 `GET /v1/management/plugins?limit=&after=`（SDK 的 `limit` 为 1–100，`after` 为上一页最后一个模块名）。仅限模块 `api` 且主体带可信管理员角色，存储每次调用都重新鉴权。该控制面路径仅做 SELECT，业务读取走另行授权的登记表。返回 `{"items": [...], "next_after": 模块名|None}`（HTTP 外层另有 `"codec": 1`）；每项只含 `module`、`types`（`name`、`kind`、`supports_reevaluation`、`requires_dependencies`）、`enabled`、`online`、`status_source`，以及可选的 `revision`、`resources_ready`、`ever_enabled`、`need_recovery_decision`、`read_types`、`subscribe_types`。`online` **恒为 `None`**，`status_source` 恒为 `"storage_management"`。SDK 对响应严格校验（多余字段、伪造的 online、乱序、坏游标或超限均报 `ProtocolError`）；服务端单页类型/权限/体积超限会拒绝（`ProjectionLimit`），应请求更小的页。
- **调用预检** `preflight_llm_call(LLMCallPreflight) -> LLMCallPreflight`，对应 `POST /v1/llm/preflight`，任何已认证模块都能调用，`caller_module` 必须等于认证出的模块。模型网关对带 `request_event_id` 的调用使用调用方自己的令牌。请求只含因果元数据：`caller_module`、`request_event_id`、`root_feedback_id`、`depth`、`started_at`、`additional_causes`。存储在持有共享准入锁期间先对声明的全部起因类型（以及非 `system` 根所需的 `feedback`）复核读权限，通过后才披露请求细节。请求必须是真实已提交的重判请求，目标类型的 writer 必须是调用方，`started_at` 限请求时刻至当前时刻。起因必须指向真实带类型的版本，根必须是 `feedback` 记录。响应仅返回规范化起因（保留请求的全部起因）。预检在当前授权下检查当时的状态，每次尝试前须重新调用；使用实时客户端的可选能力 `LLMPreflightClient`。
- **call_id 占用检查** `call_id_occupied(call_id) -> bool`，对应 `POST /v1/llm/call-id-check`（请求体恰为 `{"call_id": ...}`，响应恰为 `{"occupied": bool}`）。**仅 `llm_gateway` 可调用**，检查当时该全局 ID 是否已被任一类别占用，取值独立于 ACL 隐藏及普通读取。旧存储缺该入口时 SDK 调用失败，调用方须停止本次请求。
- 内存版 `MemoryStorage` 只在测试里提供 `call_id_occupied`、`preflight_llm_call`（无凭据，TEST-ONLY）；目录只有远程客户端。

### 插件历史恢复

签名以 `remote.py`、`http.py` 为准。恢复与补处理仅由可信管理员经管理反馈发起（`resume_choice` + `expected_revision`，或 `history_backfill` + `rangeStart` / `rangeEnd` + `input_types`）。范围是非空半开区间，类型须在读授权内，否则 `history_input_not_authorized`；恢复版本过期为 `stale_recovery_revision`。

- 插件所属方用 `history_job(job_id)`（`GET /v1/history/jobs/{job_id}`）查状态；`claim_history_job(job_id)`（`POST /v1/history/jobs/{job_id}/claim`，无参数）领取一个候选，带 snapshot、租约与 claim token/fence（数据库只存 claim token 的摘要）；`commit_history_job(job_id, claim_token, fence, ops, context, *, request_id, outcome="completed", error_code=None)`（`POST /v1/history/jobs/{job_id}/commit`）使业务写入与进度原子提交，租约或 fence 失效即拒绝，须重新领取。
- 候选来自对象当前状态。选择 skip 时保留旧结果和依赖，仅记录恢复选择。切换后按模块/类型保留 watermark 之后的交接，即使此前没有 consumer；同模块未完成的恢复决定阻止重叠恢复。
- 供依赖分析：`list_history_reevaluations(job_id=None, *, limit=50, cursor=None)`（`POST /v1/history/reevaluations/list`）、`attach_history_request(job_id, item_id, request_event_id)`（`POST /v1/history/jobs/{job_id}/requests`，须为真实已提交请求，复核权限与起因覆盖）；所属方再用 `claim_history_assignment(job_id, *, consumer)`（`POST /v1/history/jobs/{job_id}/assignments/claim`；consumer 须已登记或预留给本 principal）领取分配并自行 Finish，至少一次交接，以完成索引与同批 `MarkProcessed` 判重。完成索引与历史依赖按 `commit_seq` 验新鲜；作业终态后冻结（`history_job_final`）。这些历史分配接口仅为兼容保留，不再配套自动调度进程；测试见 `test_history*.py`。

### 调度读取 `scheduler_state()` 与 strict 轮廓

此接口保留旧调度协议的授权校验，不会自动启动调度；业务读取继续走按 ACL 过滤的普通接口。签名以 `remote.py`、`http.py`、`scheduler_access.py` 为准。

- **SDK**：`RemoteStorageClient.scheduler_state()` 对应 `GET /v1/scheduler/state`，无参数、无请求体；只有认证出的 `dependency` 模块能调用，其他模块 `PermissionDenied`。SDK 严格校验响应为 `{codec: 1, coverage_complete: true, coverage_revision, owners}`。`owners` 里每个模块只有 `enabled`、`can_receive`、`revision`、`online`；`online` 恒为 `None`。`can_receive` 表示该所属方的全部重判目标类型被某个活跃身份同时获准读与订阅；发布时再复核每个实际起因的授权。`coverage_revision` 标识登记与有效显式授权，数据新鲜度另查对象及依赖。
- **strict 如何选择**：演示版 `bootstrap-core` 在新空库登记完整、可信的分域轮廓后，严格调度适用于该库全部 `dependency` 身份。不能用调用方自报的模块名或权限不足的登记表推断旧轮廓，不能用部分授权冒充完整的依赖覆盖。
- **覆盖要求**：`dependency` 身份须对每个会发事件的业务类型（排除 `plugin_management_feedback`、`plugin_management_result`、`llm_call`、`source_evidence`）、它们所属方的完成类型、`propagation_record`、两侧的归属反馈回执有读授权，并对业务类型有订阅授权，且每个可重判的所属方有受保护的 `<writer>_completion` 类型。任一缺失，状态、图读取（`dependency_set`、`dependents_of`、`stale_dependencies`）、快照、消费者注册与 `PublishReevaluation` 一律 `PermissionDenied`，不给部分图，也不回显缺哪个类型。已有消费者的过滤不可变，新增授权不会自动扩展它。
- **快照**：strict 的快照带覆盖指纹。登记、授权或轮廓变化时，旧 strict 租约报 `SnapshotUnavailable`；须在有效轮廓下重新创建快照。
- **写入与发布闸门**：`StorageService.write` 在变更与回执重放之前，对每一个写 `propagation_record` 的批次调用 `authorize_propagation_write`，strict 路径要求完整实时覆盖，撤权后拒绝写入和回执重放。`PublishReevaluation` 另经 `authorize_publication` 核对声明的起因类型与实际对象类型一致，要求同一个活跃的所属方身份对主起因和全部额外起因逐一通过事件授权。
- **验证与信任范围**：回归见 `test_scheduler_access.py`、`test_scheduler_compat.py`、`test_scheduler_security.py`。历史追赶、consumer 就绪、模型正确性与数据新鲜度须分别验证。插件类型继续使用显式授权（提案 A2 未决）。闸门覆盖 Storage 服务调用；直接访问后端仅限可信部署管理员，既有记录的完整性须单独审计。
- **初始化**：通过 CLI 运行 `bootstrap-core`、`init-core-identities`；顺序与恢复材料见[存储部署指南第 9 节](deployment.md)。默认登记、公共契约与 schema 分别以 `DEFAULT_REGISTRY`、`contracts/`、`schema.py` 为准。

## 7. 验证与已知边界

```bash
uv run pytest modules/core/storage/client/tests/test_memory.py modules/core/storage/client/tests/test_memory_regressions.py
uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest && uv run python tools/check_docs.py
```

真实 PostgreSQL/NATS 测试需同时设 `EAR_RUN_POSTGRES_TESTS=1` 与 `EAR_RUN_NATS_TESTS=1`，夹具只起本机临时 Docker 容器（loopback 随机端口）；设置 `EAR_POSTGRES_TEST_DSN` 或 `EAR_NATS_TEST_DSN` 会被拒绝，不要指向任何外部库。

当前实现以排序键的 `json.dumps` 文本比较 payload。修改比较算法时注意数值、数组、字符串及事件时间的一致性。

`test_memory_regressions.py` 覆盖投递上限、同一 consumer 串行、空时间查询区间和系统记录更新时间校验。`test_memory.py::test_concurrent_writers` 只测顺序提交的版本冲突；独立进程竞争见 `modules/core/storage/tests/test_p1a_regressions.py`。

### 写入依赖校验的读取范围

SQL 写入事务持全局读写闸的独占锁；完全只读操作持共享锁，带状态修复的读取保持独占，见[逐项分类](persistent-service-plan.md#操作与锁分类)。依赖投影只读取本批可能修改或重用的当前依赖组，以及从本批拟登记的语义目标按当前版本可达的已有路径；旧依赖边指向对象身份，沿路径使用当前版本。任何新环至少含一条本批登记边，最后用纯校验器检查批末图。保留缺版本、权限、旧组比较、唯一约束、批末新鲜度和回执检查。`max_graph_edges` 约束本次相关投影与批末局部校验；语义对象集合仍受原投影预算。


## 可选渠道证据入库

以下步骤由受信部署管理员执行；输入程序仅持其专用接口凭据：

1. 完成普通部署初始化。若使用严格 MVP 核心部署，先完成 `bootstrap-core` 和 `init-core-identities`；基础轮廓的精确核验应在添加可选类型前完成。
2. 执行 `ear-storage bootstrap-source-evidence` 登记 `source_evidence` 及来源模块命名空间。原生录音使用 `uploaded_recording`；自定义独立适配器可附加 `--source-module custom_adapter`（可重复）。命名空间登记不是采集器安装或授权。schema 迁移、凭据签发和权限配置各走独立流程。
3. 部署方为实际来源签发专用凭据，例如 `AuthOperator(dsn).issue_principal("uploaded_recording")`。给 `serve` 设置 `EAR_SOURCE_EVIDENCE_PRINCIPALS=uploaded_recording:<principal_id>`，或向 `StorageService`/`create_app_from_dsn` 传入 `SourceEvidencePolicy(((module, principal_id), ...))`。填写主体 UUID；仅明确列出的「模块名、主体 ID」组合可提交。紧急禁用用 `AuthOperator.revoke`，删除启动配置中的配对后重启。令牌轮换保留主体 ID，旧令牌随即失效。
4. 单条调用：`from ear_contracts.source_evidence import EvidenceSubmission, SOURCE_EVIDENCE`；将 `EvidenceSubmission(...).model_dump(mode="json")` 作为 bearer-authenticated `POST /v1/source-evidence` 的 JSON 请求体。时间在 wire 上是 UTC `...Z`（至多六位小数），允许点或半开区间；版本缺省 `revision=1`。不上传媒体、渠道或记录封装元数据，遵守服务已有请求大小限制。

| HTTP | 含义 |
|---|---|
| `201` | `{"id":"<UUIDv7>","outcome":"written"}`；记录、集合修订和普通 `data_changed` Outbox 行同一事务提交 |
| `200` | `{"id":"<same UUIDv7>","outcome":"deduplicated"}`；不写记录、不更新集合修订、不发事件 |
| `409` | `evidence_revision_conflict`；同一个渠道、来源 ID、修订号的完整载荷（含 `context`）或时间不同，或同来源跨修订改动时间范围；不落库 |
| `401` / `403` / `422` | 凭据无效 / 未开通或未获准 / 请求不符合契约 |

读者须显式获授 `source_evidence` 类型读权限，订阅另行批准；具备读权即可读取该类型所有渠道的正文。基础 strict 调度器的覆盖检查排除 `source_evidence`。此入口保留全部提交修订；已存旧数据迁移、最新修订选择和提取各由其流程处理。

固定同一 `(channel, source_id)` 的事件时间范围，使读者在区间内仍能选择最新修订，即使修订乱序到达。需要纠正事件时间时走显式的数据迁移或记录流程，保留已有修订的追溯。

## Dedicated RecordingIntake publisher (opt-in)

`ear-storage serve` accepts `EAR_RECORDING_PUBLISH_PRINCIPAL_ID` (one UUIDv7)
and `EAR_RECORDING_PUBLISH_PROFILE` (an optional bare suffix). An unset or
empty value is absent. The scoped identity requires a principal ID; a
nonempty profile by itself is invalid. With an ID, the exact logical version
is `ear-native/0.1.0` or `ear-native/0.1.0+<profile>`. Embedded servers must pass
`RecordingPublishPolicy(principal_id, profile)` explicitly as
`recording_publish_policy` to `StorageService` or `create_app_from_dsn`.

1. Use the already initialized core Storage database and create a dedicated
   `adapter` principal. In a trusted administrative process with the Storage
   DSN, call `op = AuthOperator(dsn)` and
   `p = op.issue_principal("adapter", read_types=(), subscribe_types=(), admin=False)`.
   Retain only `p.principal_id` and discard the initial token. Keep existing
   adapter credentials in their own lanes. Use `op.revoke(p.principal_id)`
   to revoke the dedicated identity. The existing core schema and types suffice.
2. Put the ID and intended profile in the **Storage server process** environment
   on every instance serving the publisher. In Compose, explicitly pass them
   through `services.storage.environment`. Treat the pin as server-local
   configuration. Verify the scoped build and pin on every serving instance
   before releasing the token.
3. Call `op.rotate(principal_id)` and deliver the token to the publisher through
   private configuration only. Reserve the DSN for trusted administrative
   processes and keep logs secret-free. Set `adapter_version` to the pinned
   logical version. The existing preprocessing CLI requires a `+profile`, so
   set a suffix for that producer. The publisher uses HTTP(S) Storage upload and
   keeps this identity dedicated to publication with empty grants and without
   consumer reservations or source-evidence registration. Revoke it **before**
   removing the pin, changing its ID, or rolling back any serving instance.
   Rotate with the same ID for routine replacement. Intake and worker activation
   are separate deployment operations.

The publisher can check its identity with `GET /v1/recording-publish/identity`
and submit `POST /v1/batches` with `Context.system()`, one `audio_ref` (alone for silence),
and any related `transcript_segment`, `local_speaker`, `voiceprint`, or
`ambient_sound`. Native identity derivation uses the `recording_intake` namespace,
`default` user and a digest of the verified collection channel. The anchor's
capture/record/group upstream IDs must equal its request ID. File references
are metadata only. Ordinary uploads require `blobs/<sha256>.<ext>`. Only a
placement-enabled `local-<sha256>` release may also publish a standalone anchor
for an issued phone or desktop channel with `materials/<receipt>/content.<ext>`
(canonical lowercase UUIDv4; `wav` or `m4a` matching the media type). Account
intake verifies the receipt, source, size and digest against the original; Storage
never resolves a path. The exact reference participates in native key/ID validation.
Separate stages must prove the same publisher's committed anchor and stay within
its channel, version and time bounds. Any existing row that would
cause generic row-level dedup aborts a new publication atomically. Exact receipt
replay uses the same ID and batch and rechecks live authorization and scope.

For a lost reply, use the read-only `POST /v1/recording-publish/receipt`, not a
second batch submission. Send only `request_id` and `fingerprint` (lowercase SHA-256
of the canonical encoded batch including context). The service rechecks the live
publisher and looks up the exact request in that principal's recording scope.
A successful all-written receipt returns `{"codec":1,"proof":...}`: the SHA-256
hex digest of canonical JSON `[request_id,fingerprint,[[index,id,data_type],...]]`
in operation order. Missing or mismatched requests return a null proof. Only a
match against the locally frozen operations confirms publication; errors never
authorize replay. No rows, events or generic read access are exposed.
Calls outside these three endpoints, including generic `/v1/identity`, are denied
for this identity. See
[producer and payload notes](../../../preprocessing/recording/ai-docs/recording-preprocess.md).

## 字段索引声明

现有 `DataTypeSpec` / `Registry` 是类型规格接口，`storage.registry` 是运行时权威。
核心配置为 `contracts/registry/data-types.json` 与一致性测试约束的 `DEFAULT_REGISTRY`；
模块 manifest 不新增平行登记。插件 `register_plugin.types[]` 可带 `indexed_fields`，
走同一 `validate_indexed_fields`：JSON 数组、最多 4 个、无重复、每项匹配
`^[a-z][a-z0-9_]*$`，只能是顶层字段，不能是 JSON 路径。省略等于空声明。

例如 `{"name":"sample_record","kind":"system_record","indexed_fields":["status"]}`。
登记不含同步 DDL，原有管理结果只表示登记完成。`where` 的未声明键保留参数化行为；
已声明键用安全 SQL 字面量，值仍参数化。`contains` 仍展开数组，不能据此宣称获得 字段等值索引加速。
null 与缺失继续分别对应 JSON null 和 SQL NULL，数组/对象继续比较 canonical JSON 文本。

已有类型的声明由部署方显式修改（不改变 writer、kind、授权、核心来源或数据版本）：

```sh
ear-storage index-fields --data-type propagation_record --field status
ear-storage index-maintain
# 撤销全部字段声明；后台会删除相应索引
ear-storage index-fields --data-type propagation_record
```

这些是受信本机运维命令，读取显式 `EAR_STORAGE_DSN`；不是普通模块 HTTP CRUD。
新库 bootstrap 默认声明 status；已有库仍拒绝不一致 bootstrap，不能用它覆盖登记。
`index-fields` 返回 accepted、indexes_ready=false；`index-maintain` 单次返回
created/dropped/failed 计数，有失败退出 1。索引就绪应核对 `pg_index.indisvalid`。
服务后台的失败只记安全错误码并重试；详见[维护实现](persistent-service-plan.md#声明式字段索引)。
