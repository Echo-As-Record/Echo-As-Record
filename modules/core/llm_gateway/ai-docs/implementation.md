---
audience: ai
doc-type: guide
based-on: 设计 v1.2 §9、信号补充、插件 MVP；ear_llm_gateway、存储预检与占用检查及对应测试；deploy/api_gateway_runtime.py 和 Compose 覆盖文件
---

# 模型网关 网关实现与验证

## 0. 状态与使用

面向人的使用和配置入口见[模型网关 README](../README.md)。本页描述当前代码，不是完整 MVP 或生产验收。合成回放不核验真实模型或运行中的 Octopus；单 worker 本地 journal 不等于上游恰好一次。

## 1. 代码导航（`modules/core/llm_gateway/src/ear_llm_gateway/`）

| 文件 | 内容 |
|---|---|
| `models.py` | `CallRequest`（封闭模型；构造时用 `LLMCallRecord` 复核起因字段）、`ProviderResult(output, usage)`、`ProviderFailure(safe_to_retry)`、`Provider` 与 `RequestVerifier` 协议、`GatewayError(status, code)` |
| `service.py` | `Gateway`（`complete`、`reconcile`、`stats`、`recover_batch`、`recover_pending`）、`RecoveryBatch(processed, saved, quarantined)`；构造参数默认：`global_rpm=60`、`caller_rpm=20`、`concurrency=4`、`attempts=2`（1–3）、`timeout=60`（模型网关通用上限 600 秒；Octopus 适配器仍为 120 秒）、`max_response_bytes=1 MiB`、`body_policy` 缺省为关闭、`verifier` 缺省用存储SDK 预检 |
| `journal.py` | `Journal`：SQLite（WAL）单 owner 持久栅栏；表 `calls(id, module, phase, request_id, record)` 与 `buckets(name, at, count)`；`reserve`、`pending`、`get`、`pending_ids`、`saved`、`quarantine`、`quarantined_count`、`close` |
| `http.py` | `create_app(gateway, *, max_body_bytes=256 KiB, body_timeout=5)`：`BodyLimit` 中间件（413/415/408/400）、`GET /health/live`、`POST /v1/complete`、`POST /v1/calls/{id}/reconcile`、`GET /v1/stats`；无文档/OpenAPI；不回显请求体或异常 |
| `client.py` | `GatewayClient(base_url, token, *, model, system, timeout=90, max_response_bytes=2 MiB)`：`complete`（只返回 `output`）、`reconcile`、`stats`；不读代理环境、不跟随重定向、不自动重试；`endpoint()` 校验根地址 |
| `cli.py` | `ear-llm-gateway`：`--storage-url`、`--journal`、`--provider-factory`（默认 Octopus）、`--aliases`、`--provider-timeout-seconds`、`--host`、`--port`；启动先 `recover_batch` 直到无可处理项，再 `uvicorn workers=1` |
| `octopus.py` | `OctopusProvider`、`create_provider`（读 `EAR_OCTOPUS_ORIGIN`/`TOKEN`/`MODELS`/`SERVICE`）、`SOURCE_COMMIT` |
| `openai_compatible.py` | `OpenAICompatibleProvider`：固定 HTTPS New API Chat Completions，单次发送、严格响应/用量解析与整个 I/O 的截止时间，不回退 |
| `output_json.py` | `strict_json`、`encode`、`OutputSchema`（受限子集，见第 4 节） |

测试在 `modules/core/llm_gateway/tests/`：`test_gateway.py`、`test_journal_hardening.py`、`test_octopus.py`、`test_openai_compatible.py`、`test_final_fixes.py`。部署相关：`deploy/Dockerfile.gateway`、`deploy/compose.api-gateway.yaml`、`deploy/compose.gateway-octopus.yaml`、`deploy/compose.gateway-provider.yaml`、`deploy/compose.gateway-newapi.yaml`、`deploy/api_gateway_runtime.py`（文件挂载的容器入口，不初始化身份或 schema），部署烟测 `tests/test_api_gateway_deployment.py`。

依赖：`ear-contracts`、`ear-storage-client`、`fastapi`、`uvicorn`、`httpx`（不依赖活动提取、API或存储服务包）。活动提取现直接依赖此 workspace 包并注入 `GatewayClient(..., system=SYSTEM)`，保留自身 `ModelGateway` Protocol；调用追溯与恢复的工程入口见 活动提取 的 `model_io.py`、`orchestration.py`（`reconcile_run`）；对账只返回审计状态，不找回回复。

## 2. `complete` 的执行顺序（以 `service.py` 为准）

1. 别名不在 `aliases` → 422 `unknown_model_alias`（不回退模型）。
2. `callers(token)` 用调用方令牌建存储客户端（每次请求新建、用后关闭，不缓存）。
3. `_check`：存储认证的 `module` 必须等于请求的 `module`（`caller_mismatch`）；带 `request_event_id` 时调用方客户端的 `preflight_llm_call(LLMCallPreflight(...))`（缺该能力 → 503 `request_preflight_unavailable`；存储返回 `InvalidRequest` → 403 `invalid_call_context`）并取回规范化后的全部起因；若部署注入了 `verifier` 则改走它并由网关自行复核根/深度/全部继承起因；不带请求时 `depth` 必须为 0（`request_context_required`）；所有根必须是真实 `feedback`，起因版本必须是真实带类型的版本。
4. `OutputSchema(call.output_schema)` 编译失败 → 422 `invalid_schema`；provider 的 `admit`（Octopus 只做 `_prepare`：确定性的体积/配置检查）失败 → 422 `invalid_provider_request`。这两步在调用方鉴权/上下文检查之后、占用检查、配额和 provider I/O 之前。
5. 本地 journal 已有该 `call_id` → 409 `duplicate_call_id`（不泄露他人记录）。
6. 写者客户端的 `call_id_occupied(call_id)`：缺该能力或结果不是字面 `bool` 或抛异常 → 503 `call_id_check_unavailable`（**绝不回退到可能被 ACL 隐藏的普通读取**）；`True` → 409。这是时间点检查，不是跨 provider 的原子预占，之后冲突的 id 走隔离。
7. 非阻塞获取并发槽，失败 → 429 `concurrency_limited`。
8. `_execute`：`journal.reserve`（id 唯一、全局/调用方每分钟窗口计数，超限 429 `rate_limited`；写入 `active`）→ 至多 `attempts` 次尝试，**每次尝试前重新 `_check`**（撤权 → 记录为 `caller_access_revoked`；预检不可用 → `caller_preflight_unavailable`）→ `provider.complete`：输出必须是对象、序列化后 ≤ `max_response_bytes`、`usage` 必须是 `LLMUsage` 或 `None`；`ProviderFailure(safe_to_retry=True)` 才重试，其余按 `provider_outcome_unknown` 停止，不重试。
9. 构造终态 `LLMCallRecord`（`success`/`failed`、耗时、用量；正文仅当部署策略开启且调用方在范围内，按字节截断）→ `journal.pending` → `_persist`（以稳定 request_id 经写者客户端 `PutSystemRecord` 写存储）→ **释放结果前再 `_check` 一次**。失败返回 502 与记录里的 `error_code`；成功返回 `{"call_id","output","usage","record_saved":true}`。

写存储失败：返回 503 `record_pending`，待写记录留在 journal，用**同一 request_id 与载荷**补写，不再调用模型。`reconcile` 只处理本模块自己的调用，补写后返回状态；回复不缓存（`response_recoverable: false`）。

## 3. journal 与恢复

- 一个服务拥有一个 journal：独占 `flock`，`workers=1`，副本数 1；路径必须绝对、不含 `..`，目录/文件须私有（拒绝符号链接、他人所有、权限过宽的目录/数据库/辅助文件）。丢失或替换它就丢失发送前去重；没有自动过期、删除、重放模型调用或回复缓存。
- 阶段：`active` →（终态记录构造后）`pending` → `saved`；永久冲突为 `quarantined`。崩溃后 `active` 变为“结果未知”的待写审计记录，**不重发**（真实子进程 `os._exit` 的私有 WAL 恢复测试覆盖）。
- SQLite 初始化后绑定 `-wal`/`-shm` 的设备号与 inode；活跃辅助文件缺失或被替换 → 拒绝（检查覆盖读取、BEGIN 前、COMMIT 前后），不自动修复；干净重开会重新绑定，不假设跨重启 inode 不变。
- `recover_batch(limit=100)` 返回 `RecoveryBatch(processed, saved, quarantined)`；`recover_pending` 兼容旧接口只返回 `saved`；CLI 按 `processed` 循环，空批终止，存储暂不可用则中止启动。
- 隔离规则：存储报告永久 `id_exists` 或内容不一致的 `llm_call` → 隔离；权限被拒/请求无效的待写记录，只有占用检查返回**字面 `True`** 才隔离，`False`、`None`、`1`、异常都保持 `pending` 并 503 `record_pending`。隔离保留完整原记录和 request_id，不计为已保存，需要运维调查，没有自动处置工具。
- journal 与存储不是一个事务；限流窗口按墙钟，回拨不会重置配额，重启后限额预占仍在。

## 4. 输出 schema 子集（`output_json.py`）

只支持受限子集：无环的本地 `$defs` 引用、`anyOf`、对象/数组/标量约束；固定的 UUIDv7 模式和 `uuid`/`date-time` 格式（带日历校验；不接受闰秒）；调用方给的正则**从不编译或执行**；外部/递归引用、未知关键字/格式/模式一律在占用检查与 provider I/O 前失败（422 `invalid_schema`），不占用 id、配额或尝试。它不是完整 JSON Schema，也不替业务校验（如区间有序）负责。已有回归：未改动的 活动提取 `Segmentation`、`Selection`、`Generated` 的 `model_json_schema` 经 `Call → GatewayClient → HTTP → 合成 Octopus` 的有效/无效 UUID 与日期用例。

## 5. Octopus 适配器（`octopus.py`）

- 固定到 Octopus 源码提交 `b3c7cd5dd950a79e94533b114619082a542eac66`（读过的文件：`octopus/main.py`、`octopus/llm/{router,router_models,chat_service,llm}.py`、`octopus/router/remote_access/{middleware,auth_helpers}.py`、`octopus/llm/provider/{openai_provider,litellm_provider}.py`）。`SOURCE_COMMIT` 常量与 `test_octopus.py` 只断言这个字符串；**运行时不核对对端版本，也没有对运行中的 Octopus 验证**。
- 请求：`POST /api/v1/llm/chat/v1/chat/completions`；`Authorization` 是 Manager owner 访问令牌，不是上游模型 API key；`models` 把网关解析后的模型 ID 映射到 Octopus 的 provider **类型枚举**（线协议无法按名字选 provider）；不转发调用方头/URL/密钥；HTTP 仅允许回环地址，其余必须 HTTPS；`service` 形如 `owner/service`，只用于归属。
- 限额（构造参数）：响应 ≤ 1 MiB（上限 4 MiB）、请求 ≤ 256 KiB（上限 1 MiB）、`max_tokens` 4096（上限 32768）。
- **用量**：Manager 合成 usage（prompt 恒 0、completion 为估算）。适配器校验形状（非负整数；`prompt_tokens == 0` 且 `total_tokens == completion_tokens`，偏离即视为协议漂移），然后**丢弃**，返回 `usage=None`；`llm_call.usage` 因此为未知，`stats` 把这些调用计入各字段的 `unknown_calls`，不当实测用量。
- Manager 会剥掉上游的 finish/refusal 信息，我们的 JSON/schema 检查无法恢复这些信号；Manager 内部 SDK 重试与出口/代理配置不受本适配器控制。
- 自定义 provider：`--provider-factory` 或容器 JSON 的 `provider_factory`；`octopus` 与自定义工厂不能同时给。

### 直连 New API 适配器（`openai_compatible.py`）

启用方法与私有配置见[模块入口](../README.md#直连-new-api可选)。固定非流式 JSON，默认 transport 不读环境代理、不跟重定向、不重试；连接、响应头和完整响应体都受单次 I/O 截止时间约束。请求上限 256 KiB、响应上限 1 MiB、`max_completion_tokens=4096`。只接受正常停止的一条 assistant 消息和符合调用方 schema 的 JSON 对象，不保留推理正文。用量只采信经校验的三项标准计数（总数须等于输入加输出）；缺失为未知。超时、不合格响应及其他不能证明未执行的失败不重发。

## 6. 验证

```bash
uv run pytest modules/core/llm_gateway/tests
uv run pytest modules/core/storage/tests/test_llm_preflight.py modules/core/storage/tests/test_api_gateway_integration.py
```

- 单元与合成传输：`test_octopus.py`、`test_openai_compatible.py`（请求形状、响应校验、用量、慢响应/超时）、`test_final_fixes.py`（输出 schema 不占用 ID 或配额、冲突隔离和有界恢复）、`test_journal_hardening.py`（私有路径、WAL/SHM 替换拒绝、崩溃恢复）。
- 真实认证集成需启用 `EAR_RUN_POSTGRES_TESTS=1` 与 `EAR_RUN_NATS_TESTS=1`，依[存储规则](../../storage/ai-docs/interface.md#7-验证与已知边界)只用临时容器；`test_api_gateway_integration.py` 仍用合成 provider。部署烟测入口为 `tests/test_api_gateway_deployment.py`；它不验证付费模型或生产 Octopus。
- 当前代码及历史测试都不能证明多副本去重、真实模型可用性、供应商线协议或成本；合成回复不得作为上述事项的上线证明。

## 7. 存储侧依赖

网关要求存储提供：`POST /v1/llm/call-id-check`（仅 `llm_gateway`，全类别占用检查）与 `POST /v1/llm/preflight`（调用方令牌，点时检查，不创建租约、不触发管理 reconcile）。语义与签名见[存储接口说明第 6 节](../../storage/ai-docs/interface.md)。网关在缺任一入口的旧存储上 fail-closed。

## 9. 待决（需要对应负责人确认，不含普通工程选择）

- 正文保留期与作用域（存储也无 TTL）；Octopus 复用边界与生产对接版本；各业务模块接入网关的方式（会改变其行为的部分）；限额与尝试次数是否需要独立部署入口（provider 超时已有配置）。
- 契约：对外调用接口目前只是本模块的本地契约，不声称等同 Octopus 线协议；若要写入 `contracts/`，须存储负责人与 I 审核（只增不删）。

## 10. 不得做

不调用真实模型进入 CI；不把凭据、API key、未开启的正文写入记录或日志；不发事件；不改写已提交的 `llm_call`；不绕过存储直接保存；不在占用检查缺失时回退普通读取；不自动重试结果未知的调用；不自动换 `call_id` 重发；不删除或重置 journal 来“恢复”；真实数据与凭据不进仓库。
