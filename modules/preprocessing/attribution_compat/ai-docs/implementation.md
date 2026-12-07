---
audience: ai
doc-type: reference
generated-by: Claude (AI)
generated-at: 2026-11-11
based-on: 基线 05354d3 及录音、位置归属拆分；归属测试、Storage core 轮廓与 tools/mvp_worker.py；设计 v1.2 §6、信号补充 §3.2 / §4 与渠道扩展设计；事件框架的原始来源 617fbc5
---

# 归属结果：实现说明

- **职责与接入**：[共用归属运行库入口](../README.md)；目标见[归属设计](../../../../docs/design/design-v1.2.md#61-新数据mvp)和[完成协议](../../../../docs/design/signals-supplement.md#4-重判完成上游等待与持续输入)。
- **维护**：从 [`service.py`](../src/ear_attribution/service.py) 和 [`planning.py`](../src/ear_attribution/planning.py) 进入；部署接线从 [`tools/mvp_worker.py`](../../../../tools/mvp_worker.py) 进入。

## 1. 范围与状态

候选匹配、`create_place`、专用回执、重判完成及私有恢复日志仍在同一个归属写入边界内；拆分只改变代码归属。运行时须显式采用符合下文要求的登记表（如 core 轮廓），并配置阈值；线上准确率需在目标环境另行验证。

## 2. 代码导航

共用运行库 `ear-attribution` 保留 `ear_attribution.*` 的导入路径。它依赖录音包 `ear-preprocess-recording` 和位置包 `ear-preprocess-location`；两侧业务包均不反向依赖运行库。录音的向量校验、评分、匹配和未命名人物计划位于 [`ear_recording_attribution`](../../recording/src/ear_recording_attribution/voice_matching.py)；位置的坐标校验、距离匹配和显式建地点计划位于 [`ear_location_attribution`](../../location/src/ear_location_attribution/gps_matching.py)。业务计划不自行写入：共用运行库读同一快照、登记依赖、推进围栏和提交。显式建地点经注入的共用 payload 读取与构造接口生成操作，围栏及回执仍由运行库管理。

下表源码相对 `modules/preprocessing/attribution_compat/src/ear_attribution/`，`tests/` 相对 `modules/preprocessing/attribution_compat/`。

| 文件 | 内容 |
|---|---|
| `__init__.py` | 导出 `AttributionService`、`BusinessPlanner`、`CommitJournal`、`MatchConfig`、`Planner` |
| `service.py` | `AttributionService`（事件路由、快照内规划、原子提交；`subscribe()` 先启动恢复再订阅）、`Planner` 协议、`business()` 工厂（先检查登记表） |
| `planning.py` | `BusinessPlanner.new_record / feedback / reevaluation`；`_match` 组合两侧计划、围栏初始化操作及依赖 |
| `matching.py` | `MatchConfig`（显式阈值）、两侧匹配分发、共用候选与参考读取、`reference_dependency`；保留 `vector`、`coordinates`、`distance_m` 的导入路径 |
| `scoring.py` | 兼容导出录音包的 `voice_scoring.py` |
| `payloads.py` | `PAIRS`、`DomainError`、`raw_subject`、`entity`、`references`、`current_attribution`、`read_attribution`、`attribution_payload` |
| `state.py` | `STATE_ID`、`derived_id`、`Fence`、`read_fence`：单例候选集合栅栏 |
| `feedback.py` | `SUPPORTED`、`feedback_result_id`、`plan_feedback`：命令分发与持久回执 |
| `create_place.py` | 委托位置包 `selected_place.py` 规划显式建地点，并接入共用围栏 |
| `preprocessing.py` | 对新声纹和 GPS 事件分别校验输入；公用写入基础设施 |
| `completion.py` | `finish()`：构造 `FinishReevaluation` |
| `transactions.py` | `CommitJournal`（私有 SQLite 日志；`pending`、`pending_ids`、`prepare`、`complete`；文件与目录安全委托给 `JournalFiles`，第 15 节）、`Transactions`（读-规划-提交循环与有界重试；`recover_pending` 启动恢复；每次远程写入前 `journal.validate()`） |
| `secure_files.py` | `JournalFiles`（祖先与身份校验、目录与 DB fd 钉住、`worker.lock` 与 DB 双 `flock`、`/proc/self/fd` 的 SQLite URI、WAL 与旁文件拒绝），仅 Linux，第 15 节 |
| `tests/support.py` | 测试用登记表（`registry()`）与夹具；默认登记表不含所需归属系统类型 |
| `tests/test_service.py` | 来源分支的 11 项框架测试（部分已改为真实持久化的请求与 Finish） |
| `tests/test_business.py`、`test_business_edges.py`、`test_recovery_and_integration.py` | 业务、边界、恢复与跨模块形状 |
| `tests/test_journal_safety.py` | journal 的祖先、权限、旁文件、WAL、替换与初始化失败等合成文件系统攻击，不用私有数据与外部服务；覆盖清单见第 15 节 |
| `modules/core/storage/tests/test_attribution_runtime.py`（仓库根相对路径，模块外） | 真实 PostgreSQL、NATS、存储 HTTP 的门控测试；含 journal 启动恢复 |
| `tests/e2e/test_core_memory_loop.py`（仓库根相对路径，模块外） | 预处理、归属、活动提取、依赖分析 真实类在 `MemoryStorage` 上的纠正闭环 2 项 |

## 3. 事件处理流程

`AttributionService.handle(event)`（`service.py`）：

| 事件 | 路由 |
|---|---|
| `DataChanged` 且 `operation == "created"`、类型为 `voiceprint` 或 `gps_point` | `new_record`，上下文 `Context.of(event)` |
| `DataChanged`、`created`、类型 `feedback` | `feedback`，上下文 `Context.feedback(反馈 id)`（根源是该反馈自身，depth 0） |
| `ReevaluationRequested` 且 `target_type == "attribution"` | `reevaluation`，上下文 `Context.of(event)`（原样带 root、depth、`request_event_id`、额外起因） |
| 其余 | 忽略，不记已处理 |

每次处理都在一个快照里完成：先 `is_processed("attribution", event_id)`，再按事件里的 id 读当前记录（不存在则抛 `LookupError`，让总线重试或进死信，不静默确认）；原始数据事件要求当前记录类型与事件类型一致；重判目标必须是未被整体替代的归属，否则按第 7 节直接完成为"不适用"。规划返回的操作序列后面再追加 `MarkProcessed`，与业务写入同批原子提交。重判规划如果没有包含 `request_event_id` 等于本事件的 `FinishReevaluation`，服务抛错，拒绝提交该批次。

`Transactions.run` 在可重试冲突时重读重算，默认最多 5 次（`attempts`）。规划函数会被重复调用，因此只读、不写库、不发外部请求。规划返回 `None` 表示事件与本模块无关（例如其他模块的反馈）；返回空序列表示已处理但无写入，同样记已处理。

**启动恢复**：`AttributionService.subscribe()` 在注册订阅之前先调用 `Transactions.recover_pending(limit=1000)`。对私有 journal 里每条未决项（按插入顺序，`CommitJournal.pending_ids`），用保存的 `request_id`、操作和上下文调用 `write(..., request_id=...)`，**不重新规划**；调用返回后删除该条（返回冲突结果也删除，之后靠事件重投重新规划）；调用抛异常（结果未知、鉴权、传输）则保留条目，异常传出 `subscribe()`，不订阅。`limit` 须是 1–10000 的整数，未决项超过 `limit` 抛 `ValueError("journal recovery bound exceeded; explicit recovery required")`，**目前没有提供显式恢复入口**。返回已处理的回执数（含冲突），没有 journal 时返回 0。原因：提交已成功而回执丢失时，服务端已有 `MarkProcessed`，重投的事件不会再进入处理函数，只靠重投清不掉这条日志。`modules/core/storage/tests/test_attribution_runtime.py` 的 `test_subscription_restart_resolves_pending_without_handler_redelivery` 覆盖回执在提交前丢失、提交后丢失两种路径；该集成测试在进程内重开 journal 并换用新的 `RemoteStorageClient`；OS 强杀须另测。journal 文件的安全约束，以及每次远程写入前的重新验证（验证失败则不发送），见第 15 节。

**两类预处理输入**：`RECORDING` 只接新 `voiceprint`，`LOCATION` 只接新 `gps_point`；校验事件与当前记录的类型、ID。一条输入不调用另一条的规划，也不读取 `gps_geocode` 作为地点。`process_recording` / `process_location` 返回 `False` 时表示未受理，待交付事件必须保留且暂缓 ACK；宿主暂停某类输入时须独立保留这类事件。当前统一 worker 独立于 Web 收件开关，以 `subscribe` 注册同一个消费者并共享同一个归属写者和围栏。

## 4. 匹配

同一事件用同一授权快照读取候选与参考。参考记录用 SDK `get_many`，每批至多 32 条；批读拒绝时在同一快照内按原顺序逐条校验，不掩盖更早的坏输入；快照失效不回退。不会跨事件复用参考。独立 worker 使用归属专用快照，不复制已存依赖图，并在原有受围栏的提交中登记完整新依赖。

- **已是参考者优先**：数据 id 已出现在某个人物或地点的 `references` 里，直接归该对象，不看相似度。一个 id 出现在两个对象的参考里，抛 `reference_owner_conflict`。
- **声纹**：`payload.model_version`（非空字符串）和 `payload.embedding.values/shape`（一维、有限、非零）。向量先按最大绝对值缩放再归一化，只与同模型、同维度参考比较。旧配置逐条比较归一化向量的点积，按最高合格分数、再按人物 ID 决胜。完整配置才由录音包 `voice_scoring.py` 按人聚合（`max` 或 top-k 平均），参考不会先平均成模板。`normalized` 与 `support_bonus` 只供离线评估，不进入运行时匹配。
- **离线评分**：`normalized` 使用查询向量与该人的参考相似度分布作为 genuine、其他人的参考作为 impostor，公式为 `(s-μ_self)/(σ_self+1e-6) - (s-μ_other)/(σ_other+1e-6)`；只要任一候选少于两条参考或没有对照候选，整个排名退回 raw，并在诊断记录模式和原因。`support_bonus` 只按余弦达到显式 `support_min_score` 的参考数计数，raw/normalized 均一致。两者不进入 worker 配置。
- **新版阈值与分差**：未命名和已命名人物分别使用 `cosine_threshold`/`unnamed_margin` 与 `named_threshold`/`named_margin`；第二名按不同人物计算，唯一候选不要求分差。已命名第一名分差不足会新建未命名人物；未命名第一名按 `safe_anonymous_reuse` 安全复用。所有新增 worker 配置项只能显式传入，非有限、越界值报错；阈值尚未校准。
- **worker 配置形状**：attribution JSON 必须显式提供 `cosine_threshold`、`gps_threshold_m`；只给这两项时保留旧算法。选择新版时必须同时显式给出 `unnamed_margin`、`named_threshold`、`named_margin`、`aggregation`、`top_k`、`safe_anonymous_reuse` 六项，少给任何一项都报错。仅 `aggregation=max` 时 `top_k` 必须为 null；`top_k_mean` 时 worker 要求 1–100 的整数，其余项均不接受 null。活动提取、依赖分析 的 worker 配置拒绝这些字段的非 null 值；序列化默认值产生的 null 不启用归属设置。
- **同段互斥暂不启用**：自动归属使用独立输入，以满足 C20 的无环约束。纠正/确认及之后的受保护重判只登记所选人物的 `references`，不登记其他归属；但独立 worker 的身份不能读取 `local_speaker`，且归属专用快照无法读取已存依赖边给旧记录做核对。因此没有同段读取或归属间依赖，也不扩大权限或放宽 DAG 检查。
- **GPS**：`payload.latitude/longitude`（度，WGS84）。用 haversine 球面距离（平均地球半径 6371008.8 m），`<= gps_threshold_m` 才算候选。
- **认不出时**：声纹新建未命名人物（`name: null`、`references: [数据 id]`、单调递增的 `display_number`），并同批写归属；GPS 归全局唯一的未知地点（无参考、`is_unknown: true`，不参与匹配）。自动匹配本身不增加参考；只有新建未命名人物时把这条声纹设为其首个参考。
- 输入畸形（向量非法、坐标越界等）抛 `DomainError`，拒绝处理该输入。

<a id="5-实际-payload-形状不是共享-schema"></a>

## 5. 模块内 payload 形状

| 对象 | 字段 |
|---|---|
| `attribution` | `subject_type`、`subject_id`、`target_type`、`target_id`、`user_protected`（布尔；缺失表示旧数据）、`protection_feedback_id`；更新时保留未知扩展字段 |
| `person` | `name`、`display_number`、`references` |
| `place` | `name`、`references`、`is_unknown` |
| `attribution_state`（系统记录，单例） | `schema_version=1`、`unknown_place_id`、`next_person_number`、`reference_revision` |
| `attribution_feedback_result`（系统记录） | `schema_version=1`、`feedback_id`、`command_kind`、`status`（`succeeded`/`rejected`）、`error_code`、`completed_at`，以及按命令变化的字段（如 `subject_id`、`previous_target_id`、`new_target_id`、`attribution_id`、`before_version`、`after_version`；`create_place` 另见下节） |

`attribution_state` 的 id 由 `derived_id("state:v1", …)` 固定推出（带锚点时间戳的 UUIDv7）；回执 id 由反馈 id 按 `feedback_result:v1` 域分隔推出，重复投递同一反馈得到同一回执 id。

## 6. 反馈命令

模块局部格式，字段来自 API 的请求模型（`modules/core/api/src/ear_api/models.py` 的 `PENDING_FIELDS`）；这里读取的是存储里**已保存**的反馈，因此可选字段的 `null` 默认值是合法的。反馈 `payload.module != "attribution"` 的直接忽略。

| kind | 字段 | 行为 |
|---|---|---|
| `correct_attribution` | `subject_id`、`previous_target_id`、`new_target_id`，可选 `expected_version` | 从原对象参考移除该数据、加入新对象参考、更新归属并设 `user_protected=true`；`previous_target_id` 与当前归属不符则拒绝 |
| `confirm_attribution` | `subject_id`、`target_id`，可选 `expected_version` | 加入当前对象参考，设保护；目标须等于当前归属；重复确认不产生新版本 |
| `add_reference` / `remove_reference` | `subject_id`、`target_id`，可选 `rejudge_history`（布尔，默认 false）、`expected_version` | 只改对象参考；不重算归属、不刷新旧匹配依赖；`rejudge_history` 为 false 时参考修改带 `skip_history` |
| `rename` | `target_id`、`name`（非空、≤256 字符），可选 `expected_version` | 只改名字，走正常传播；未知地点不可改名 |
| `create_place` | `name`（非空、≤256 字符）、`gps_ids`（1–100 个、无重复、UUIDv7，须为 `gps_point` 原始数据且坐标有效）；`expected_version` 须为空（非空返回 `invalid_expected_version`） | 在**一个受围栏的批次**里：对涉及的旧地点逐个 `Update` 移除这些参考（先移除、再建新参考所有者，存储强制互斥），新建一个 `place`（`references` 为所选 GPS，`is_unknown=false`），逐个把所选 GPS 的归属改指向它（沿用已有归属对象的 ID，没有则新建）并登记依赖——只依赖新地点的 `references`、`is_unknown`，**不继承旧候选或 `name` 依赖**。所选数据的当前归属受保护返回 `protected_attribution_conflict`、保护字段缺失返回 `legacy_protection_unknown`；同一个所选 GPS 同时出现在多个地点的参考里返回 `reference_owner_conflict`，地点数据畸形返回 `invalid_candidate`、`invalid_unknown_place`；`name`、`gps_ids` 畸形分别是 `invalid_name`、`invalid_gps_ids`、`duplicate_gps_ids`、`subject_type_mismatch`。成功回执的元数据为 `new_target_id`、`subject_ids`、`attribution_ids`（顺序与 `gps_ids` 一致）。围栏被推进，已规划的自动候选匹配随之失效。计划位于位置包 `selected_place.py`；由共用 `feedback.py` 分发，经 `create_place.py` 接入围栏 |
| `reattribute_range` | — | **未实现**：写一条 `rejected`、`error_code=unsupported_command` 的回执，且不排后台任务 |

- 纠正与确认伴随的参考修改带 `skip_history=true`（不触发对历史的自动扫描），归属本身的变化仍可传播给下游。
- 保护：纠正或确认写 `user_protected=true`，并保留**首次**的 `protection_feedback_id`；保护**不因后来移除参考而消失**，见第 13 节。
- 回执与业务写入、`MarkProcessed` 同批原子提交。失败的命令也写 `rejected` 回执（含 `error_code`），不会无限重试。主要错误码：`invalid_command`、`invalid_expected_version`、`expected_version_conflict`、`attribution_pending`（该数据还没有归属）、`previous_target_conflict`、`attribution_target_conflict`、`reference_owner_conflict`、`reference_type_mismatch`、`target_unavailable`、`invalid_name`、`unknown_place_cannot_be_renamed`、`unknown_place_cannot_be_reference_target`、`invalid_history_choice`、`unsupported_command`；完整集合以 `DomainError(` 的出现处为准。
- `expected_version` 须匹配命令实际修改的对象版本：纠正／确认匹配当前归属，参考维护与改名匹配目标对象。

## 7. 重判与完成协议

`BusinessPlanner.reevaluation` 对每个请求都提交 `FinishReevaluation`（沿用存储已有的结果协议，`completed_at` 取现在与请求时间的较大者，额外起因原样带回）：

| 情况 | 结果 |
|---|---|
| 目标归属已被整体替代 | `not_applicable`，`reason_code=target_terminated`，`disposition=terminated` |
| 旧数据没有 `user_protected` 字段 | `not_applicable`，`reason_code=legacy_protection_unknown`，`disposition=kept_protected`；**不从当前参考关系推断保护，不自动迁移** |
| 受保护，且当前目标仍可用 | 不运行匹配；`Update` 原 payload（无新版本）、依赖刷新为当前目标，`unchanged` |
| 受保护，但目标对象已不可用 | `not_applicable`，`protected_target_unavailable`，`disposition=kept_protected` |
| 未保护 | 重新匹配；目标变了则 `changed`，否则 `unchanged`；依赖按实际读到的候选重新登记 |
| 业务输入畸形（`DomainError`） | `failed`，`error_code` 为有界错误码；传输/授权错误则抛出，不写成业务失败 |

`unchanged` 同样刷新完整依赖、写完成结果与 `MarkProcessed`，不新增业务版本，不发业务事件。

## 8. 依赖登记与栅栏

- **依赖按实际读到的输入登记**：匹配时读过的每个候选（包括没有参考和不匹配的候选）都登记为依赖，字段为 `("references",)`，地点另加 `is_unknown`。新版声纹评分仅对至少有一条同模型、同维度参考而实际进入评分的人物另登记 `name`；改名可使这类归属过期，直接参考、旧算法、GPS、无合格参考的候选均不受影响。用户纠正/确认的归属只依赖所选目标的参考相关字段（以及提交后的版本）。
- **候选集合栅栏**：`attribution_state` 单例带版本（`expected_revision`）。凡是新建候选对象、修改参考或分配 `display_number` 的批次都要同批写栅栏；并发的另一个批次会因栅栏版本冲突而重读重算。`reference_revision` 只在参考关系真的变化时加一，改名不加。仅维护参考的反馈对 `attribution` 类型做只读的 `AssertTypeRevision`，不修改该类型。
- **未知地点单例**：首次需要时与栅栏同批创建，去重键 `attribution:unknown_place:v1`；单例创建竞争（`id_exists`）重读而不绕过。已存在栅栏但对象缺失、或未知地点带参考，按 `invalid_attribution_state` / `invalid_unknown_place` 拒绝，不修复。

## 9. 核心登记表与根配置要求

`AttributionService.business()` 校验 `attribution_state`、`attribution_feedback_result` 的系统类型和单一写者，并要求 `attribution` 同时支持重判与必需依赖。随 SDK 的 [`DEFAULT_REGISTRY`](../../../../contracts/registry/data-types.json) 不满足这些条件，默认 `MemoryStorage` 不会自动补登记。测试用 `tests/support.py` 有专用登记表。

真实存储的 [`core_mvp_registry()`](../../../core/storage/src/ear_storage/core_deployment.py) 明确补充上述系统类型和能力；初始化新空库用 `bootstrap-core`，专用身份用 `init-core-identities`。见[存储部署指南](../../../core/storage/ai-docs/deployment.md)的 core 轮廓；不要对已有库重新 bootstrap 以求升级。worker 除读取自有系统记录，还需 `voiceprint`、`gps_point`、`person`、`place`、`attribution`、`feedback`；专用 `attribution` consumer 的订阅范围为 `voiceprint`、`gps_point`、`feedback`、`attribution`。不会为 worker 扩充 `local_speaker` 等权限。

可在工作区通过 `uv run pyright modules/preprocessing/attribution_compat modules/preprocessing/recording/src/ear_recording_attribution modules/preprocessing/location/src/ear_location_attribution` 定向检查类型。

## 10. 来源（provenance）

事件路由与可注入 Planner 源于 `617fbc5` 的 `attribution/initial-implementation`；当前运行库在此基础上加入业务规划、归属重判完成、持久 journal 与安全检查。职责以本页链接的已采纳文档为准。

## 11. 测试与验证记录

仓库根目录的定向入口：

```bash
uv run pytest modules/preprocessing/attribution_compat/tests tests/e2e/test_core_memory_loop.py
EAR_RUN_POSTGRES_TESTS=1 EAR_RUN_NATS_TESTS=1 \
  uv run pytest modules/core/storage/tests/test_attribution_runtime.py
```

运行库测试覆盖匹配、`create_place`、双输入隔离、重判完成与 journal；内存闭环使用合成输入和模型替身。门控测试使用临时 PostgreSQL/NATS、真实回环存储和夹具登记表，覆盖重复投递与提交结果未知；启动恢复用的是进程内重开 journal 和更换客户端。局部文件系统测试涵盖 SQLite 热回滚。完整八步、worker 强杀、断电与跨主机持久性，以及目标环境的身份、部署、声纹校准和 D2 须分别验收。

## 12. 未实现

- `reattribute_range`、按时间段补扫缺失归属、空的未命名人物整体替代及“#N 还有 M 段声音”提示数据。
- 待重放项的运维枚举/清理、超限的显式恢复入口、既有不合规 journal 的自动修复或 WAL 迁移工具。

## 13. 实现选择与待确认项

公共契约的变更走仓库审核。保护规则本身以[设计 v1.2 §6.2](../../../../docs/design/design-v1.2.md#62-参考与用户确认mvp)为准：移除参考时保留保护。缺字段的旧数据保留原样并标为 `legacy_protection_unknown`（第 7 节）。解除保护尚无配置入口。

## 14. 运行约束

在 Linux 上以专用身份运行。配置使用绝对路径的单链接 `0600` JSON；填 `module: "attribution"`、`consumer: "attribution"`、`storage_url`、`storage_token`、`journal_namespace`、已存在的私有 `state_dir`（`0700`）及第 4 节的显式阈值。仅对已经核对存储轮廓与授权的目标运行：

```bash
uv run python tools/mvp_worker.py --config /absolute/private/attribution.json
uv run python tools/mvp_worker.py --config /absolute/private/attribution.json --healthcheck
```

后者只检查本地 worker 元数据；业务完成状态和上游健康须分别核实。worker 先恢复 journal，再以 `from_beginning=False` 注册并轮询。可选 [Compose worker 覆盖文件](../../../../deploy/compose.mvp-workers.yaml)以 UID 10001 读取私有配置；迁移和签发由运维显式处理，历史补扫尚未接线。保持相同身份、部署命名空间和卷，单宿主独占 consumer。

- **所有 归属 的候选创建、参考修改、归属终止路径必须使用同一个栅栏。** 演示或其他以 `attribution` 身份写入的代码会绕过这个模块内栅栏，不要和业务 worker 同时用同一写身份运行它们。
- 改名不改 `reference_revision`；仅维护参考的反馈守护 `attribution` 的类型版本，且有意不刷新旧匹配依赖。
- 已有栅栏或未知地点须经显式核对后采纳或迁移；缺栅栏且保留的未知地点去重键已占用时保持阻塞。
- 持久日志是**单个 POSIX 进程**，使用一个私有目录和一个部署命名空间；重启必须复用同一目录；`subscribe()` 先重放未决回执，被释放的事件再靠总线重投重新规划（第 3 节）；未决项超过 1000 条会使 `subscribe()` 报错，须显式恢复，目前没有对应入口。远程客户端没有日志时构造即被拒绝。日志里待重放的操作可含业务名称和 id，必须放在私有存储，不含凭据与原始向量；目录 0700、文件 0600 与祖先身份要求由 `secure_files.py` 强制检查（仅 Linux；不符即拒绝，不自动修复；已有 WAL 拒绝，不转换、不删除，第 15 节）。
- GPS 距离是球面近似；阈值与 D2 都未验证。
- 畸形的来源或参考输入一律失败关闭；不支持的命令以 `unsupported_command` 拒绝。

## 15. journal 文件安全（仅 Linux）

`secure_files.py` 的 `JournalFiles` 固定祖先、目录与实际 DB 文件的身份，`transactions.py` 在状态读取和远程发送前复核。加固针对本地不可信共享路径；部署方须信任 root 与同 UID 进程，并保持单宿主运行。

### 15.1 起因与边界

目录及旁文件须保留在可信本地卷；仅有 `worker.lock` 不能使路径替换安全，因此同时锁实际 DB，路径身份变化时停止。遇到旧格式或不符合权限的既有日志，保留 DB 和旁文件再由运维核对，不自动转换或删改。

### 15.2 行为（以源码为准）

| 要求 | 实现 | 位置 |
|---|---|---|
| 平台 | SQLite 经 `file:/proc/self/fd/<目录 fd>/commits.sqlite3?mode=rw`（`uri=True`）打开；依赖 `/proc/self/fd`、本地 POSIX 属主与权限、`flock`；没有 `/proc` 的系统不可用 | `JournalFiles.uri` |
| 路径 | 相对路径以 `Path.cwd()` 补全，**不解析符号链接**；含 `..` 报 `unsafe journal path`。从 `/` 起逐级 `os.open(…, O_NOFOLLOW｜O_DIRECTORY, dir_fd=…)`，任一级是符号链接即失败 | `JournalFiles.__init__`、`_directory` |
| 祖先目录 | 属主须为 root 或当前 euid；mode 含 group/world 写位（`0o022`）即拒绝，唯一例外是 root 所有的 sticky 目录（如 `/tmp`），用户自有的 sticky 目录也拒绝；错误 `untrusted journal ancestor` | `_trusted_directory` |
| 终点目录 | 须 euid 所有且权限恰为 **0700**，错误 `journal directory must be private and owned (0700)`；不存在的各级目录（含缺失的中间级）以 `mkdir(mode=0o700)` 创建，已存在的只检查，**不 chmod** | `_trusted_directory`、`_directory` |
| 文件 | `commits.sqlite3`、`worker.lock` 以 `O_NOFOLLOW`、`O_NONBLOCK` 打开并请求 0600；打开后 `fstat` 须为常规文件、euid 所有、权限恰为 **0600**、硬链接数 1；`-journal` 旁文件同一标准；错误 `journal file must be private, regular, owned and singly linked (0600)`。**不符一律拒绝，不修复、不改 umask、不删除**；创建时请求的 0700/0600 仍受进程 umask 约束，更严的 umask 导致权限不符时拒绝启动 | `private_file`、`JournalFiles.__init__` |
| 锁 | 对 `worker.lock`（与旧 worker 互斥）和实际 DB 文件都 `flock(LOCK_EX｜LOCK_NB)`，拿不到抛 `BlockingIOError`；替换或别名 `worker.lock` 绕不过 DB 上的锁 | `JournalFiles.__init__` |
| 身份 | 记录祖先链每一级与终点目录的 `(st_dev, st_ino)`，持有目录 fd 与两个文件 fd。`validate()` 重新沿路径遍历并比对整条链，目录 fd 仍为 0700，每个文件 fd 与按名 `stat(follow_symlinks=False)` 的身份一致且仍私有，并检查 `-journal`、`-wal`、`-shm` 与 DB 头部；fork 出的子进程使用该实例被拒绝。错误：`journal directory identity changed`、`journal file identity changed`、`journal sidecar identity changed`、`journal closed or inherited across fork` | `JournalFiles.validate` |
| 验证时机 | `pending`、`pending_ids`、`prepare`、`complete` 前后各验证一次；事务在 `BEGIN IMMEDIATE` 之后、提交前、提交后验证；连接后、任何 SQL 之前立即验证；`Transactions` 的正常路径与 `recover_pending` 在解码保存的请求之后、**每次远程 `write` 之前**验证，**验证失败则不发送** | `CommitJournal._checked`、`_transaction`、`Transactions._run`、`recover_pending` |
| 失败处理 | 任何验证或 SQLite 异常都会关闭连接与持有的 fd；`close()` 幂等；该实例此后不可用，须重新构造。初始化中途失败（连接、命名空间、建表、DB 消失）同样释放 fd、连接与锁，之后可重开 | `CommitJournal.close`、`__init__` |
| SQLite 设置 | 要求 `journal_mode=delete`（否则 `journal requires rollback DELETE; explicit recovery required`）、`synchronous=FULL`、`trusted_schema=OFF`；以 `mode=rw` 打开现有库，文件消失时报错；命名空间不符报 `journal deployment namespace mismatch` | `CommitJournal.__init__` |
| 回滚旁文件 | `-journal` 的身份被跟踪；见到后再消失报 `journal sidecar missing`，只在热回滚恢复后、`BEGIN IMMEDIATE` 之后与提交之后的验证里允许消失（`journal_removed=True`），其余验证里消失即报错 | `JournalFiles.validate` |
| 已有 WAL | DB 头部的读写版本字节为 WAL（2），或存在 `-wal`、`-shm`，在 `sqlite3.connect` 之前就报 `WAL journal unsupported; preserve files for explicit recovery`。**不转换日志模式、不 checkpoint、不删除任何旁文件**；DB 与旁文件字节级保留（测试对比），由运维人员受控恢复或迁移 | `JournalFiles.validate` |

不变的部分：部署命名空间校验、保存的请求 ID 与请求体的原样重放、`recover_pending`、业务规划与冲突语义（`id_exists` 单例竞争与回执竞争仍按第 8 节重读重算）。

### 15.3 未知结果只允许原样幂等重放

- 归属 的远程写入结果未知（传输、协议异常）：journal 条目保留，不删除、不重新规划，之后只用保存的**同一 request_id 与请求体**原样重放（`recover_pending` 或事件重投时），保持幂等。
- 发送前验证失败（例如目录被替换）：**不发送**，条目留在 journal，实例被关闭，重启后再走上面的重放。
- 这一节只管 归属 的 journal。活动提取 的模型调用结果未知时停止、不换新 `call_id`、不自动重发，见 [活动提取 实现说明](../../../extraction/activity/ai-docs/implementation.md)。

### 15.4 测试覆盖（`tests/test_journal_safety.py`；合成文件系统故障注入，不用私有数据与外部服务）

| 场景 | 测试函数 | 项数 |
|---|---|---|
| 0777 共享祖先、`sqlite3.connect` 时目录被替换，都不会在目录外创建或写入 | `test_connect_directory_swap_never_writes_outside` | 2 |
| 祖先与终点目录是符号链接 | `test_directory_symlinks_rejected` | 2 |
| 0777、0775、用户自有 sticky 祖先在创建前即拒绝 | `test_untrusted_ancestor_rejected_before_creation` | 3 |
| DB、`worker.lock`、`-journal`、`-wal`、`-shm` 为符号链接、硬链接、公开权限、FIFO、目录时拒绝，不调用 SQLite、不修复 | `test_unsafe_files_rejected_without_sqlite_or_repair` | 25 |
| 终点目录 0755、0750、0770、1700 被拒绝且权限不被改 | `test_private_final_directory_required_without_repair` | 4 |
| 错误属主（合成 stat 结果，没有跨 UID 进程） | `test_wrong_owners_rejected` | 1 |
| `worker.lock` 被替换仍绕不过 DB 锁；旧 worker 的锁仍互斥 | `test_worker_lock_replacement_cannot_bypass_database_lock`、`test_legacy_worker_lock_still_excludes` | 2 |
| 重开、命名空间不符、私有权限、相对路径、重复 close、相同待重放项原样重放 | `test_reopen_namespace_private_modes_and_relative_path` | 1 |
| 事务之间替换目录、DB、`worker.lock`、权限、祖先（4 个方法 × 5 类） | `test_replacement_between_transactions_fails_closed` | 20 |
| 事务期间替换目录、DB、旁文件，或删除旁文件，阻止提交 | `test_change_during_transaction_blocks_commit` | 4 |
| 事务前注入的旁文件不被跟随 | `test_sidecar_injected_before_transaction_not_followed` | 3 |
| 解码后、正常与恢复路径的远程写入前替换目录，阻止发送 | `test_directory_change_before_remote_send_blocks_write` | 2 |
| 连接、命名空间、建表、DB 消失导致初始化失败，释放 fd、连接与锁并可重开 | `test_initialization_failures_release_fds_connections_and_locks` | 4 |
| WAL 头与未 checkpoint 的真实 WAL：拒绝、不调用 `connect`、目录字节级不变，独立检查原状态仍在 | `test_wal_rejected_without_losing_state` | 2 |
| 真实子进程非干净退出后，热回滚恢复保留待重放项且完整性检查通过 | `test_hot_rollback_recovery_preserves_pending` | 1 |

### 15.5 限制与升级影响

- **运行范围：单进程、Linux 本地文件系统**。断电持久性须在目标环境另行验证；NFS 和多机协调不受支持。
- 部署方须信任 root 与同 UID 进程。替换测试覆盖确定性故障注入，属主检查使用合成 stat 结果；实际并发和跨 UID 对抗须另测。
- 热回滚恢复只覆盖真实子进程非干净退出一次；没有 worker 强杀端到端、断电或文件系统持久性测试。
- **对已有 journal 的影响**：目录权限须恰为 0700、文件须恰为 0600；权限或属主不符，存在硬链接、WAL、路径符号链接或组／其他用户可写的祖先目录（受信 root sticky 例外）时，拒绝启动。运维须先原样备份 DB 与全部旁文件，再决定是否修权限、恢复或迁移。
- 仍没有：日志枚举与清理、超出 1000 条的显式恢复入口、WAL 的受控恢复或迁移工具、既有 journal 的权限修复工具。
