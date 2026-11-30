---
audience: ai
doc-type: reference
generated-by: Codex (AI)
generated-at: 2026-11-05
based-on: 设计 v1.2 §7–9、信号补充 §3.3 与 §4；重构基线 10f8d0d 的 ear_extraction、ear_llm_gateway、ear_storage、ear_api 与 tools/mvp_worker.py
---

# 活动提取 MVP 使用与接入

产品语义见[设计 v1.2](../../../../docs/design/design-v1.2.md)第 7 节；[模块入口](../README.md)说明模式与限制。本页说明仓库代码，不代表部署或验收。跨模块参见[工程状态](../../../../ai-docs/status.md)与[验证边界](../../../../ai-docs/verification.md)。

## 运行演示

在仓库根目录运行：

```bash
uv sync --locked
uv run ear-extraction-demo
```

演示以API身份写入规则和提取反馈，由活动提取消费，输出活动、Markdown 产物、提醒建议和任务状态。它用合成转写、声纹、人物和归属、固定模型回复及存储内存存储，不访问网络或创建真实提醒。网页模拟和 VS Code 转发见[网页演示指南](web-demo.md)。

## 集成入口

```python
from ear_extraction import ExtractionService
from ear_extraction.model_io import SYSTEM
from ear_extraction.worker import Schedule, serve
from ear_llm_gateway.client import GatewayClient

with GatewayClient(gateway_url, extraction_token, system=SYSTEM) as gateway:
    service = ExtractionService(storage.client("extraction"), gateway)
    # 宿主注入 UTC 起始时间和停止信号；一个部署只运行一个活动提取 worker。
    serve(service, stop_event, schedule=Schedule(start=start_utc))
```

- 日常远程接线见[统一 worker](../../../../tools/mvp_worker.py)与[可选 Compose 覆盖](../../../../deploy/compose.mvp-workers.yaml)。宿主显式注入存储客户端和凭据，不使用管理员身份代替活动提取；存储负责投递。`serve` 负责订阅；独立接入时 `service.subscribe()` 只调用一次。内存宿主显式驱动 `storage.run_until_idle()`；远程 `tick()` 在客户端支持 `poll_once` 时从 `extraction.jobs` 拉取一条投递。`extraction.completion` 是保留的完成标记身份，不是第二个任务订阅。
- HTTP 使用模型网关维护的 `GatewayClient`，不直连模型供应商；模型网关若使用 Octopus，通过 Manager 接入，详见[模型网关入口](../../../core/llm_gateway/README.md)。`gateway_url` 为网关根地址，`extraction_token` 为活动提取自己的存储令牌（43 个字符，由宿主注入），`system=SYSTEM` 不能省略。客户端 POST `/v1/complete`，在收到同一 call ID 的已保存成功回执后才返回 `output`；不跟随重定向、不自动重试。关闭连接由宿主负责。仍可通过 `ModelGateway` 注入测试替身。
- `extract`、`reextract` 在模型调用前检查 `rule_selection` 登记：活动提取单写、按 `activity_id` 唯一、强制依赖且支持重判。`artifact` 也须按可信登记启用重判和强制依赖。缺少选择结果登记时以 `rule_selection_registration_required` 阻塞，不回落到旧逻辑。存储的 `core_mvp_registry()` 在新空库的 core profile 提供这些能力（见[存储部署指南](../../../core/storage/ai-docs/deployment.md)第 9 节）；不会迁移旧库或改写 `DEFAULT_REGISTRY`。演示用 `demo.fixture_registry()` 显式模拟登记。
- `service.runs()` 查询状态；`service.retry(run_id)` 只重排无恢复阻塞、无终态重判结果的失败或阻塞任务，不等于重新发模型请求。此模块不单设用户 HTTP API。
- 仅转写、课堂与自动时间线须按[模块入口](../README.md)区分普通宿主、统一 worker 与专用重提取的范围、策略和权限。配置方法和调用边界另见[自动时间线](automatic-timeline.md)、[离线边界预览](timeline-preview.md)与[重提取元数据预检](reextract-preflight.md)。

## 代码导航

路径相对 `src/ear_extraction/`。业务语义概要见 [活动提取 README](../README.md)。

| 位置 | 职责 |
|---|---|
| `orchestration.py`、`persistence.py` | 反馈入队、消费标记、run 版本围栏、租约、等待／阻塞、业务与 Finish 提交 |
| `call_safety.py`、`model_io.py` | 模型端口、输入预算、规范化请求的指纹、发送／返回意图、自动时间线窗口并发的已派发调用收尾 |
| `segmentation.py`、`planning.py`、`long_input.py` | 原始证据读取与就绪检查、划分及业务批次；不截断转写行的长输入拆分、合并与引用校验 |
| `selection.py`、`rules.py` | 规则管理与版本化选择；`AssertTypeRevision` 同批校验候选集合，避免漏掉计算期间的候选变化 |
| `artifacts.py`、`reevaluation.py` | 生成、证据与 `payload.name` 字段依赖、当前规则版本与额外起因、规则失效处置；拒绝新输出的旧式实体标记 |
| `suggestions.py`、`domain.py` | Command 校验，审核与 action-v2 执行状态机（活动提取校验并写状态，API拥有执行方握手） |
| `scheduler.py`、`worker.py` | 规划未成功覆盖的时间段、推进任务及拉取订阅 |

## 调用安全与故障处置

`DurableCalls` 在发送前以 `expected_revision` CAS 写入 `extraction_run.gateway_calls`（`call_id`、`purpose`、`request_fingerprint` 和 `state: sending`）；只在写入确认后用该 call ID 发送，收到有效网关回执后记录 `returned`。围栏丢失或发送意图未确认时不发送。网关超时、断连、非 200、发送后崩溃等不能证明未执行；租约恢复仍受同一围栏保护。不要直接用无固定 call ID 的 `GatewayClient.complete()` 代替此编排。

| 阻塞原因 | 处置边界 |
|---|---|
| `gateway_outcome_unknown` | 仍有调用状态为 `sending`；不重发、不换 ID。并发窗口审阅停止派发，收尾已派发的调用。 |
| `gateway_result_not_committed` | 已有返回但未能确认业务提交；保留旧业务结果的版本保护，不投递新的逻辑调用，不凭本地返回补写成功或 failed Finish。先查存储权威状态。 |
| `legacy_gateway_outcome_untracked` / `legacy_completion_id_collision` | 旧模型任务可能已发送但没有意图，或旧 run 占用了重判请求 ID；未完成的阻塞，终态不改写、不迁移。 |
| `reevaluation_request_required` | 重判缺真实请求上下文，不能用普通 feedback 冒充。 |

`reconcile_run(run_id, call_id=…)` 可核对该运行的某次调用；不指定则优先核对最近的 `sending`，否则最后一次调用。返回 `record_saved`、`status`、`error_code` 等审计信息，`response_recoverable` 为 `False`；不会取回回复、重放业务计划或解除重试阻塞。只有存储持久化才能跨进程保留这些证据，`MemoryStorage` 不行。未决的重叠区间不算成功覆盖；也不能用更大的定时范围绕过（`overlapping_unresolved_model_call`）。[专用重提取](../README.md#私有可选按批准的精确范围重提取transcript_course_reextract)要求单独核实的前序证明，不是普通任务的恢复入口。

**留存边界**：调用意图仅存指纹和追踪字段，普通日志不输出请求／回复正文。活动提取默认多模态路径还会在 `extraction_run.model_calls` 留存有效的模型输入与解析后输出；仅转写和 `source_evidence` 路径不留存这些调用正文，业务 Markdown 仍保存。模型网关的正文留存是独立配置，不能用关闭模型网关的正文开关推断活动提取无正文。

## 重判与完成

1. 依赖分析发出 `ReevaluationRequested`，活动提取处理 `artifact` 或 `rule_selection`。先查存储是否已有权威结果，用派生的 run ID 记录任务，保留原 `request_event_id`；接纳和 `MarkProcessed(extraction.jobs, event_id)` 同批。
2. 保留原请求的 root、depth 与额外起因。发现规则已改版或失效时，另记 `execution_additional_causes`，连同原始上下文用于模型网关、业务写入与 Finish；不改原请求。规则类型修订和依赖版本围住提交，评估期间发生候选变更时可能阻塞，不能重发已返回的模型调用来自动重算。
3. `changed`、`unchanged`、`not_applicable` 向存储写 `FinishReevaluation`，与适用的业务写入和依赖刷新、`MarkProcessed(extraction.completion, request_id)`、run 成功同批。内容不变时不新增业务版本；若规则版本已变，即使正文相同也可能需要新版本。明确的非法输出或模型前重试耗尽可写 `failed`；终态请求不可重排，再处理需要新请求。模型或提交结果未知时不伪造完成。普通归属变化不由活动提取直接消费为模型任务。

## 反馈格式

API用其存储客户端写 `feedback` 原始记录，根源采用该反馈自身 ID。下例为模块内 payload，不是另一个公开 HTTP 请求体：

```json
{
  "module": "extraction",
  "command": {
    "kind": "extract",
    "interval": {"start": "2026-01-01T09:00:00Z", "end": "2026-01-01T10:00:00Z"}
  }
}
```

| `kind` | 模块内关键字段（完整校验见 `domain.py`） |
|---|---|
| `extract` | `interval` |
| `reextract` | `interval`、`preview`（API `POST /v1/previews/reextract` 返回的 `versions` 映射） |
| `rule_create` | `rule`（`scope`、`instruction`；可选 `action`、`activity_id`、`enabled`） |
| `rule_update` / `rule_delete` | `target_id`、`expected_version`；更新另需 `rule` |
| `apply_rule` / `extract_once` | `target_id`（活动），分别带 `rule_id` / `rule` |
| `review_suggestion` | `target_id`、`expected_version`、`decision`（`approved` / `rejected`） |
| `action_result` | `target_id`、`expected_version`、`outcome`、`receipt`（去重标识，不是外部条目 ID）；旧终态的 `outcome` 为 `executed` / `failed`，已交接 action-v2 的还必须带配套的 `execution` |

半区间重提取遇到跨界旧活动会拒绝；重新取得覆盖完整活动的范围及其版本预览，不自动扩大替代范围。action-v2 的 `execution.operation` 取 `start` / `result` / `confirm_executed` / `retry`，必须携带严格整数 `expected_version`、动作哈希与批准版本。`executing` 或 `unknown` 没有 `execution` 会以 `execution_protocol_required` 拒绝；API如何启用、查证和处理未知见[外部动作接线](../../../core/api/README.md#36-外部动作旧离线切片与可选的-action-v2协议加-http)。

## 验证范围

按[验证边界](../../../../ai-docs/verification.md)区分测试用证据、模型替身、外部系统和运行平台。下列是定向入口，不是本基线的新运行结果：

- `uv run pytest modules/extraction/activity/tests -q`：内存及测试替身，覆盖调用不重发、真实请求关联、Finish、规则选择与重判、定时、action-v2、仅转写及各自动划分门槛。合成全天数据不证明全天真实录音准确性。
- `modules/core/storage/tests/test_extraction_completion_runtime.py`、`test_extraction_v12_runtime.py`、`test_action_protocol_runtime.py`：隔离 PostgreSQL／回环 HTTP，按用例启用 NATS。使用临时测试环境及合成模型或外部适配器，不连生产 DSN。完成记录的 Docker 测试可定向运行：

  ```bash
  EAR_RUN_POSTGRES_TESTS=1 EAR_RUN_NATS_TESTS=1 \
    uv run pytest modules/core/storage/tests/test_extraction_completion_runtime.py -q
  ```

- `tests/test_mvp_eight_steps_runtime.py` 是整链定时／纠正／动作联调入口，涉及真实 CLI worker 与回环服务，但模型和外部适配器仍是替身。组件或故障注入用例不能代替部署、真实模型、实际外部动作或操作系统强杀验证。

## GPS 地名等待

按[已采纳提案](../../../../docs/proposals/gps-reverse-geocoding.md)，`segmentation.raw_inputs()` 在常规归属就绪检查之后，用同一半开范围查 `gps_point` 的 `unreferenced_by=("gps_geocode", "gps_point_id")`；尚无编码记录则抛 `Waiting("geocode_pending")`，沿用既有前置等待／超时通道（run 状态可见 `waiting_attribution`、错误 `attributions_pending`）。`ok`、`no_result`、`failed` 均为编码终态，结果连同坐标进入原始证据；`building_name`、`building_type`、`building_distance_m` 是预处理提供的地理证据，不是归属的 `place`。仅转写模式不读 GPS 或检查此门槛。

仓库 `core_deployment.RAW_TYPES` 已含 `gps_geocode`，`core_identity_policies()` 的 extraction 读范围包含该集合。旧部署或自定义身份仍须通过存储核实实际登记与读权限（保留 `gps_point`、`attribution` 等原有授权）；缺权会阻止正常读取，不能当作无 GPS 或放行，本文也不授权自动加权限。没有因此新增订阅或强制依赖。回归入口为 `modules/preprocessing/adapters/tests/test_geo.py::test_extraction_wait_and_evidence`（半开范围、等待及三种终态）。
