---
audience: human
doc-type: reference
based-on: 设计 v1.2 §9、信号补充、插件 MVP；ear_llm_gateway、存储调用记录与预检接口、deploy/api_gateway_runtime.py 及 Compose 覆盖文件
---

# 大模型入口

所有模块和插件调用大模型的统一入口：集中换模型、限流和重试。每次调用必须带调用方模块和 `root_feedback_id`（重判调用另带请求 ID）；缺少调用方时拒绝请求。网关经存储单写 `llm_call` 审计记录，默认只保存 metadata（用途、用量、耗时、关联信息）；提示词和回复正文仅在部署方显式开启时保存，业务产物由调用方另存。设计上基于 Octopus 已有接入部分独立为 Docker 服务，后端对接反代平台。

- [设计 v1.2](../../../docs/design/design-v1.2.md)（第 9 节）、[模块间信号](../../../docs/design/signals-supplement.md)、[动态插件 MVP](../../../docs/design/plugins-mvp.md)（第 8 节）
- [工作分解 v1.2](../../../docs/design/work-breakdown-v1.2.md)（模型网关一节，含验收标准）
- [实现说明与测试](ai-docs/implementation.md)；[存储 SDK、调用记录与预检](../storage/ai-docs/interface.md)；[API入口](../api/README.md)
- [Codex 本地 fallback 提案](../../../docs/proposals/llm-gateway-codex-provider.md)（`proposed`）：仅当正式渠道确知未执行时，本地部署才拟转交本机 Codex；涵盖容器访问宿主机、用量、超时与串行。

## 1. 状态

网关提供 HTTP 服务、Python 客户端、CLI 和可选 Compose 部署。它用存储签发的调用方凭据鉴权，经独立 `llm_gateway` 身份写终态审计记录。默认适配器对接 Octopus Manager，也支持自定义 provider 和显式启用的直连 New API。

- **本地去重和恢复**：每套部署使用单 worker 的私有 journal；跨重启防重发依赖同一份持久状态。
- **未知用量**：Octopus Manager 的估算 usage 被丢弃；直连 New API 缺少 usage 时也记为 `unknown_calls`。
- 验证覆盖源码、合成回复和隔离测试。真实模型、Octopus 线协议和生产部署各自验收。

## 2. 边界

- 调用方身份以可信凭据验证：网关拿调用方在 `Authorization` 里的存储令牌建存储客户端，`module` 以存储认证结果为准，请求体里的 `module` 必须与之相同，否则 403 `caller_mismatch`。网关自己写记录用另一把 `llm_gateway` 令牌。
- 默认仅保存 metadata。只有部署方显式启用正文策略的接线才能保存正文；CLI/容器启动的网关仅保留 metadata。凭据或 API key 只用于认证，须留在私有配置中。
- 调用方保存业务产物，依赖分析保存传播记录；网关通过 `llm_call` 系统记录提供审计。
- CI 使用录制或合成回复。
- 待定：正文保留期与作用域、逐次尝试日志粒度。
- Octopus 在独立仓库维护。适配器按固定源码提交中的 Manager 接口实现（路径 `/api/v1/llm/chat/v1/chat/completions`）；常量与测试固定的是提交号字符串。生产对接前须核对运行实例的版本和接口。

## 3. 实际用法

### Portable：默认无外发

原生完整包（含受限实例）与 Compose 的账号网关随宿主启动，**不需要另装模型服务**。管理员在「设置 → 模型访问策略」选择关闭、精确清单或允许自选公网 HTTPS，检查地址后点「保存并立即生效」。不必重启容器、账号服务或录音模型；已打开的个人设置页需重新读取。首次升级仍须更换匹配的宿主和账号程序。此入口不会授予模块能力，也不替用户选择模型、密钥或授权发送转写。

站点策略影响所有账号。**明确批准的地址可以访问内网**，在公网模式下也保留这项例外；仅把管理权限交给可信的站点管理员。关闭时清空允许名单并禁止公网自选，不删除个人密钥；重新批准后原有个人配置可能重新可用。策略保存不调用模型。发生编辑冲突时先重新读取，不能覆盖其他管理员刚保存的设置。

原生版继续使用私有 `config/model-policy.json`；Compose 保留只读配置挂载，首次升级时将旧清单作为初始值，之后仅使用 `data/personal/model-access/model-policy.json`，详见 [Compose 配置](../../../deploy/portable/compose/README.md#仓库外的站点配置)。目录 `0700`、文件 `0600`，由实例应用账号持有。网页保存为 v2；不要将实例配置提交到 Git。缺少文件视为关闭，解析失败或权限异常时拒绝外发，不能退回上一次许可。需文件维护时，不要和网页并发写入，使用同目录的原子替换。

| 站点策略 | 配置示例 |
|---|---|
| 关闭（默认）；已有账号配置也不能外发 | 无文件，或 `{"version":1,"approved_base_urls":[]}` |
| 仅批准的精确 HTTPS 基址（最多 32 个） | `{"version":1,"approved_base_urls":["https://model.example.invalid/v1"]}`（示例域名不可用） |
| 用户自选公网 HTTPS 服务，无需逐个批准 | `{"version":2,"allow_public_https":true,"approved_base_urls":[]}` |

用户登录后，从「设置 → 个人模型网关」填写自己的服务基址、模型 ID 和 API Key。账号只能修改自己的配置；更换基址必须重新输入 Key。保存不会发起测试请求或授权发送历史转写。对于不在精确清单内的自选基址，宿主在连接时检查实际公网目的地，不跟随重定向，不把用户凭据发送到本机或内网地址。需要受信内网模型时，由管理员另行批准其准确 HTTPS 基址。

账号网关通过本账号的只读就绪接口 `GET /v1/availability`（提取身份认证）返回布尔值。就绪仅说明当前配置、权限和本地端口可用，不会向上游发探测请求，也不保证上游此刻能完成调用。只有经过[活动提取的区间授权](../../applications/activity_notes/activity/README.md#portable手动授权区间)的任务才发送文本。隔离进程仍无 IP 网络。只有发行授权和模块绑定完整时，账号才有独占的本地模型 Unix 套接字；关闭外发不拆掉本地通道。套接字不接受 URL、代理或指定密钥。宿主端在受理与派发时复核账号配置和站点修订，站点授权变化会使已准备的旧请求失效。网络连接就绪后、写出 HTTP 请求头前再次复核站点修订；已进入发送阶段的请求无法撤回。原 journal 和 `llm_call` 单写者不变，未知结果不自动重放。

### 3.1 前置条件

- 存储 在线，且带两个新入口：`POST /v1/llm/call-id-check`（仅 `llm_gateway` 可用）和 `POST /v1/llm/preflight`（见[存储接口说明](../storage/ai-docs/interface.md)）。 旧版存储缺其一时网关拒绝服务相应调用（503 `call_id_check_unavailable` / `request_preflight_unavailable`），不回退到普通读取。
- 存储 已给 `llm_gateway` 签发写入凭据（43 位令牌），并已 `bootstrap` 出 `llm_call` 类型。
- 调用方模块各有自己的存储令牌；调用方需要能读它声明的全部起因类型（预检会复核）。

### 3.2 启动

命令行（仓库根，`uv sync` 之后；bash，Linux）。整段在子 shell 执行，配置和令牌限该子 shell 及网关进程。已 `export` 的变量直接使用，缺少的非机密配置会逐项询问，令牌经 `read -rs` 私密输入：

```bash
(
  umask 077
  for v in EAR_STORAGE_URL EAR_OCTOPUS_ORIGIN EAR_OCTOPUS_SERVICE EAR_MODEL_ID EAR_PROVIDER_KIND EAR_GATEWAY_STATE_DIR; do
    if [ -z "${!v:-}" ]; then read -r -p "$v: " "$v"; fi
    [ -n "${!v}" ] || { echo "缺少 $v" >&2; exit 1; }
  done
  case "$EAR_GATEWAY_STATE_DIR/" in
    */../*) echo "EAR_GATEWAY_STATE_DIR 不得含 .." >&2; exit 1 ;;
    /*) ;;
    *) echo "EAR_GATEWAY_STATE_DIR 须为绝对路径" >&2; exit 1 ;;
  esac
  mkdir -p -- "$EAR_GATEWAY_STATE_DIR"
  [ "$(stat -c '%a %u' -- "$EAR_GATEWAY_STATE_DIR")" = "700 $(id -u)" ] \
    || { echo "状态目录须为当前用户的 0700 目录；本命令不会修改既有目录的权限" >&2; exit 1; }
  read -rs -p "llm_gateway 的存储令牌（43 位，不回显）: " EAR_GATEWAY_STORAGE_TOKEN; echo
  read -rs -p "Octopus Manager owner 访问令牌（输入隐藏）: " EAR_OCTOPUS_TOKEN; echo
  export EAR_MODEL_ID EAR_PROVIDER_KIND
  EAR_OCTOPUS_MODELS=$(uv run --frozen python -c 'import json, os; print(json.dumps({os.environ["EAR_MODEL_ID"]: os.environ["EAR_PROVIDER_KIND"]}))')
  EAR_GATEWAY_ALIASES=$(uv run --frozen python -c 'import json, os; print(json.dumps({"default": os.environ["EAR_MODEL_ID"]}))')
  export EAR_GATEWAY_STORAGE_TOKEN EAR_OCTOPUS_TOKEN EAR_OCTOPUS_ORIGIN EAR_OCTOPUS_SERVICE EAR_OCTOPUS_MODELS
  exec uv run --frozen ear-llm-gateway \
    --storage-url "$EAR_STORAGE_URL" \
    --journal "$EAR_GATEWAY_STATE_DIR/gateway.sqlite3" \
    --aliases "$EAR_GATEWAY_ALIASES" \
    --host 127.0.0.1 --port 8077
)
```

按部署填写下列变量：

| 变量 | 含义 |
|---|---|
| `EAR_STORAGE_URL` | 存储根地址，形如 `http(s)://主机[:端口]`，不带路径、查询或用户信息（`client.endpoint` 会拒绝） |
| `EAR_OCTOPUS_ORIGIN` | Octopus 地址；仅本机回环允许 http |
| `EAR_OCTOPUS_SERVICE` | `owner/service` 归属标识；认证用 `EAR_OCTOPUS_TOKEN` |
| `EAR_MODEL_ID` | Octopus 上的模型 ID；命令把它同时写进 `EAR_OCTOPUS_MODELS` 和别名 `default` |
| `EAR_PROVIDER_KIND` | provider 类型枚举，取值见 `ear_llm_gateway.octopus.create_provider` |
| `EAR_GATEWAY_STATE_DIR` | 网关专用状态目录（绝对路径、不含 `..`），journal 是其下的 `gateway.sqlite3`；命令只会新建 0700 目录，既有目录必须已是当前用户的 0700 |

- `--host 127.0.0.1 --port 8077` 为默认监听，可按需调整。网关使用 HTTP；绑定非回环地址前先评估暴露范围，按部署要求安排隔离和 TLS。
- 启动先连接存储并回放待写审计。模型调用由接收到的 `/v1/complete` 请求触发，按部署配置选择 Octopus 与模型。
- `stat -c` 是 GNU 写法；macOS 把它换成 `stat -f '%Lp %u'`。同一用户可从 `/proc/<pid>/environ` 读到网关进程环境，不要把令牌写进命令行参数。

- `--aliases` 把调用方可用的模型别名映射到模型 ID；未知别名直接返回 422 `unknown_model_alias`。
- `--journal` 必须是绝对路径且不含 `..`；其目录和文件须为当前用户私有，符号链接、他人所有或权限过宽会使启动失败。
- `--provider-factory pkg.module:factory` 可选择自定义 provider（默认 `ear_llm_gateway.octopus:create_provider`）。CLI 的 `--provider-timeout-seconds`（容器 JSON 对应 `provider_timeout_seconds`）接受 1–600 的整数，默认 60 秒；内置 Octopus 适配器另有 120 秒上限。
- 启动时先回放未写入存储的审计记录（每批 100 条，直至待处理批为空）；存储不可用则停止启动。固定单 worker。
- 失败时只输出一行固定提示，不回显配置、令牌或异常文本。

容器：`deploy/Dockerfile.gateway`；`deploy/compose.api-gateway.yaml`（profile `api-gateway`）同时声明 API 和网关。显式提供三份 UID 10001、0600 的受保护文件：`EAR_API_CONFIG_FILE`（见[API入口](../api/README.md)）、`EAR_GATEWAY_CONFIG_FILE`（JSON：`storage_url`、`aliases`，以及二选一的 `octopus={origin, models, service}` 或 `provider_factory`）、`EAR_GATEWAY_STORAGE_TOKEN_FILE`。内置 Octopus 适配器另用 `deploy/compose.gateway-octopus.yaml` 和 `EAR_OCTOPUS_TOKEN_FILE`，Octopus 令牌仅经私有文件注入。自定义 provider 代码用 `deploy/compose.gateway-provider.yaml` 的 `EAR_GATEWAY_PROVIDER_DIR` 只读绑定。网关 8077 只在内部网络，固定一副本使用独占 journal。启动恢复完成后才监听，健康检查探测进程存活；provider 和存储可用性分别检查。新建命名卷复制 UID 10001/0700，既有卷须先核对权限。存储迁移和身份初始化须单独完成。

#### 直连 New API（可选）

在现有 API/网关覆盖之后单独选择 `deploy/compose.gateway-newapi.yaml` 作为 provider 覆盖，与 Octopus 及自定义 provider 覆盖互斥。直连是显式可选路径，使用固定的 HTTPS `newapi.hangjuan.cn/v1/chat/completions` 和非流式 JSON。每次仅向该地址发送，请求采用独立 transport（禁用环境代理、重定向和重试）；结果未知时走对账。只有模型网关接入此覆盖的出站网络，网关端口留在内部。

- 网关 JSON 设置 `openai_compatible: true` 和引导校验值 `aliases: {"default":"gpt-6-luna"}`，不设置 `octopus` 或 `provider_factory`。运行时别名以私有设置目录为准；缺失/非法配置拒绝启动，不回退。
- 预置 `EAR_MODEL_SETTINGS_DIR` 指向 `0700` 目录，内有 `0600` 的 `settings.json`，初始 `{"model":"gpt-6-luna","revision":1}`。挂载整个目录，API 读写、模型网关只读；API 设 `model_settings_file: /run/config/model-settings/settings.json`，使用正常 Bearer 配置。须按容器实际 UID 核对属主。模型网关下次启动读取保存的模型，活动提取继续请求别名 `default`。
- `EAR_NEWAPI_TOKEN_FILE` 只填模型网关挂载使用的私有密钥文件路径；令牌值仅经私有文件注入。真实提取使用 Bearer 授权，包括可触发付费请求的反馈。网关与活动提取仍用各自存储签发的身份。手动提取时，定时任务和动作保持关闭。
- 十分钟用于**单次直连上游请求的整个 I/O 阶段**（包括读取完整响应）。网关 JSON 可显式设置 `"provider_timeout_seconds": 600`（重启生效；默认 60 秒），例如活动提取 worker JSON 设置 `"gateway_timeout": 630`，给鉴权和审计留出余量。`gateway_timeout` 是 GatewayClient HTTP I/O 超时，须为 `(0, 660]` 内有限数值；省略时沿用 `timeout`。`timeout` 用于存储，默认 35 秒、上限 120 秒。`gateway_url` 使用实际内部端口 `8077`。直连仅发送一次，超时按结果未知对账。
- 活动提取使用同步 pump，任务执行期间暂停更新探针。设 `"gateway_timeout": 630` 的仅转写 worker 可配置 `"health_max_age_seconds": 3500`，其任务租约为 3,400 秒，详见[活动提取仅转写说明](../../applications/activity_notes/activity/README.md#部署可选仅转写transcript_only)。默认探针年龄 300 秒，普通提取租约 900 秒；租约从取得时计时，租约届满按租约规则处理在途任务。存储远程快照默认有效 300 秒；仅转写任务在首个模型调用前释放快照，其他路径若持续持有快照可能遇到过期。
- **停机**：Compose 的网关停止宽限为 40 秒，MVP worker 为 5 分钟，独立于请求超时及探针年龄。计划停止或重启时，先停止向活动提取提交新任务并等待在途任务结束，再停止活动提取和模型网关。在有在途任务时停机，由部署方配置足够的停止宽限；强制终止时保留持久状态，按结果未知流程核对。
- 现有合成回归通过真实活动提取与模型网关代码验证请求格式，产生活动与关联 Markdown，动作建议为空。指定实例的可用性、用量和响应形状须单独核对，先用合成短样本。诊断材料只使用合成或脱敏替身。仅转写的运行记录只保留调用意图与摘要指纹；业务产物仍由所属模块按规则保存。

### 3.3 HTTP 接口

认证：`Authorization: Bearer <调用方的存储令牌>`（43 位，只认请求头）。错误体形如 `{"code": "..."}`，不含请求体、凭据或异常文本。

| 方法与路径 | 说明 |
|---|---|
| `GET /health/live` | 存活 |
| `POST /v1/complete` | 发起一次逻辑调用，成功返回 `{"call_id","output","usage","record_saved":true}`；`usage` 未知时为 `null` |
| `POST /v1/calls/{call_id}/reconcile` | 只对本模块自己的调用：把尚未写入存储的审计记录补写，返回 `{"call_id","record_saved","status","error_code","response_recoverable":false}`；回复不缓存，不能取回 |
| `GET /v1/stats?root_feedback_id=` | 本模块的调用数、失败数和各用量字段的 `known_tokens`/`unknown_calls`，按根反馈分组；合并调用对每个涉及的根各计一次 |

请求体（`CallRequest`，未知字段拒绝）：`call_id`（UUIDv7，**由调用方保存**）、`module`、`model`（别名，默认 `default`）、`purpose`（snake_case）、`root_feedback_id`、`depth`、可选 `request_event_id`、`additional_causes`、`run_id`、`system`、`data`（对象）、`output_schema`（见[输出 schema 子集](ai-docs/implementation.md#4-输出-schema-子集output_jsonpy)）。重判调用必须带 `request_event_id`（指向真实已提交的请求）；不带时 `depth` 必须为 0（否则 403 `request_context_required`）。

主要状态码：401 未认证；403 `caller_mismatch`/`invalid_call_context`/`access_denied`；404 `call_not_found`；409 `duplicate_call_id`/`call_in_progress`/`record_conflict`；422 `unknown_model_alias`/`invalid_schema`/`invalid_provider_request`；429 `rate_limited`/`concurrency_limited`；502 provider 失败（`provider_rejected`、`provider_outcome_unknown`、`caller_access_revoked`、`caller_preflight_unavailable`）；503 `record_pending`/`call_id_check_unavailable`/`request_preflight_unavailable`/`gateway_unavailable`。

#### 鉴权与预检（以源码为准：网关 `http.py`/`service.py`，存储的 `http.py`/`service.py`）

- **令牌**：只认恰好一个 `Authorization: Bearer <43 位 [A-Za-z0-9_-]>` 请求头。网关为每个请求用该令牌建一个存储客户端，`module` 取自存储对令牌的认证结果；请求体 `module` 与之不同 → 403 `caller_mismatch`。网关自己写 `llm_call`、查占用用的是另一把 `llm_gateway` 令牌。
- **带 `request_event_id` 的调用（重判）**：命令行/容器组合下，网关用**调用方自己的令牌**调存储的 `POST /v1/llm/preflight`；存储要求 `caller_module` 等于认证出的模块，先复核全部声明起因的读权限，再披露请求细节。存储判请求无效 → 403 `invalid_call_context`；SDK 缺少入口 → 503 `request_preflight_unavailable`。预检查看当时的授权，网关在尝试和释放结果前分别复核。
- **不带 `request_event_id` 的调用**：不调预检；`depth` 必须为 0（否则 403 `request_context_required`）；网关用调用方令牌读非 `system` 的根（须存在且为 `feedback`）和每个 `additional_causes` 的版本（须存在且类型相符），否则 403 `invalid_call_context`。
- **call_id 占用**：每次新调用前，网关用 `llm_gateway` 令牌调 `POST /v1/llm/call-id-check`；存储只允许 `llm_gateway` 调用，只返回各类别中的全局 id 占用状态。缺入口、调用失败或返回值类型错误 → 503 `call_id_check_unavailable`；`True` → 409 `duplicate_call_id`。检查读取当时的状态；本地发送前由 journal 预占，之后出现持久冲突时隔离。

### 3.4 Python 客户端

下面是完整可运行的合成示例（只含虚构数据，不含真实地址、令牌或模型）：

```python
"""合成示例：只含虚构数据。

运行前设置环境变量：
  EAR_GATEWAY_URL    网关根地址（http(s)://主机[:端口]，不带路径）
  EAR_CALLER_MODULE  你持有存储令牌的模块名（必须与令牌所属模块一致）
  EAR_CALL_STORE     你自己的私有状态目录（绝对路径；不存在则以 0700 创建）
调用方的存储令牌运行时用 getpass 输入（不回显，不进环境变量或 shell history）。
注意：运行即向该网关发一次真实请求；网关后面若是真实模型，就会产生一次真实调用。
"""

import getpass
import json
import os
from pathlib import Path

from ear_contracts.base import new_id
from ear_llm_gateway.client import GatewayClient
from ear_llm_gateway.models import GatewayError

STORE = Path(os.environ["EAR_CALL_STORE"])
STORE.mkdir(mode=0o700, parents=True, exist_ok=True)
info = STORE.stat()
if info.st_uid != os.getuid() or info.st_mode & 0o077:
    raise SystemExit("EAR_CALL_STORE 必须是当前用户私有目录（0700）")


def save(name: str, value: dict) -> None:
    """原子写入：临时文件 + fsync + os.replace + fsync 目录。"""
    tmp = STORE / f".{name}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STORE / f"{name}.json")
    dir_fd = os.open(STORE, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def build_request(call_id: str) -> dict:
    return {
        "call_id": call_id,
        "module": os.environ["EAR_CALLER_MODULE"],
        "model": "default",  # 网关 --aliases 里的别名
        "purpose": "demo_segmentation",  # snake_case
        "root_feedback_id": "system",  # 没有用户反馈起因时用 system，且 depth 必须为 0
        "depth": 0,
        "system": "你是只输出 JSON 的测试助手，不要输出其他文字。",
        "data": {
            "segments": [
                {"start_ms": 0, "end_ms": 4000, "text": "合成示例：今天天气不错。"},
                {"start_ms": 4000, "end_ms": 9000, "text": "合成示例：我们去公园散步。"},
                {"start_ms": 9000, "end_ms": 12000, "text": "合成示例：然后回家吃饭。"},
            ]
        },
        "output_schema": {
            "type": "object",
            "properties": {
                "boundaries_ms": {"type": "array", "items": {"type": "integer", "minimum": 0}},
            },
            "required": ["boundaries_ms"],
            "additionalProperties": False,
        },
    }


def main() -> None:
    token = getpass.getpass("调用方的存储令牌（43 位，不回显）: ")
    call_id = new_id()  # 调用方生成；Python 3.12 标准库没有 uuid7
    request = build_request(call_id)
    state = {"call_id": call_id, "business_key": "demo-1", "status": "prepared"}
    with GatewayClient(os.environ["EAR_GATEWAY_URL"], token) as client:
        save(call_id, state)  # 先落盘，再发送
        try:
            output = client.complete(request)
        except GatewayError as exc:
            # 超时、断连或非 200：模型可能已经执行。用同一个 call_id 对账，绝不换新 id 重来。
            save(call_id, {**state, "status": "unknown", "http_status": exc.status})
            try:
                receipt = client.reconcile(call_id)
            except GatewayError as again:
                raise SystemExit(
                    f"对账失败（HTTP {again.status}），稍后用同一 call_id 再对账：{call_id}"
                )
            save(call_id, {**state, "status": "reconciled", "receipt": receipt})
            raise SystemExit(f"结果未知，已对账（回复不可取回）：{receipt}")
    save(f"{call_id}.output", output)  # 演示用“业务存储”；真实流程写你自己的业务存储
    save(call_id, {**state, "status": "done"})
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    main()
```

`complete` 只在成功信封的 `call_id` 匹配此次请求、`record_saved` 为字面 `true` 且 `output` 是对象时返回 `output`。`GatewayClient` 把所有非 200 都折叠成 `gateway_request_failed`（只保留 HTTP 状态），把传输失败折叠成 503 `gateway_outcome_unknown`，所以拿不准时一律先 `reconcile`。`call_id` 的生成与保存建议：

1. **生成**：用 `ear_contracts.base.new_id()`（UUIDv7，小写，格式见 `ID_PATTERN`）。`complete` 在没给 `call_id` 时也会自己 `new_id()`，但那样你拿不到 id，无法对账——可恢复的流程必须自己生成。
2. **一次业务操作一个 id**：把 `call_id` 与你的业务键绑定；重试同一个业务操作要复用它，不要在重试循环里调用 `new_id()`。
3. **发送前原子落盘**（临时文件 + fsync + `os.replace` + fsync 目录，如上），状态 `prepared`；之后按结果改为 `done` / `unknown` / `reconciled`。状态文件只存 id、业务键、状态和时间，不存令牌、提示词正文或模型回复。
4. **回复保存**：先把 `output` 写进自己的业务存储，再标 `done`。如果在写入前崩溃，`reconcile` 仅补审计记录，回复不可取回。确需重新生成时，由业务方明确决定是否创建带新 id 的逻辑调用。
5. **重启后**：遍历状态目录，对 `prepared` / `unknown` 的 id 调 `reconcile`。`prepared` 但从未发出（崩在落盘和发送之间）会得到 404（该网关 journal 里没有这个 id）；若 journal 没有丢失，可以由人决定沿用同一个 id 重发。
6. 对同一个 id 再次 `complete` 会得到 409（`duplicate_call_id` / `call_in_progress`）；对账请用 `reconcile`。

**可恢复的流程必须自己保存 `call_id`**；未给 `call_id` 时每次调用都是新的逻辑调用。传输错误可能意味着模型已执行：用同一个 `call_id` 调 `reconcile`，**绝不自动换一个 id 重来**。

### 3.5 运维须知

- 跨重启保留同一个私有 journal（SQLite，WAL），发送前去重依赖该文件中的记录；将保留与清理作为独立的运维事项处理。
- 崩溃后的在途调用转为“结果未知”的审计记录；恢复仅以同一 request_id 和载荷补写待写记录。
- **隔离只在确认冲突时发生（以 `service.py` 的 `_persist` 为准）**：待写记录补写存储时，存储报告永久 `id_exists`，或存储里已有同 id 的 `llm_call` 且内容不一致（`record_conflict`）→ 隔离。若存储返回的是**权限被拒或请求无效**，不能直接认定冲突（被 ACL 隐藏的同 id 记录也会触发这类错误）：网关再问一次 `call_id_occupied`，**只有返回字面 `True` 才隔离**；返回 `False`、非布尔值、存储缺该入口或调用抛异常，都保持待写（`pending`），对外 503 `record_pending`，下次对账或恢复批次重试。其他错误同样保持待写。
- 隔离保留完整原记录和 request_id；对账返回 409 `record_conflict`。启动恢复将隔离项计入 `processed` 和 `quarantined`，继续处理后续项（见[恢复批次](ai-docs/implementation.md#3-journal-与恢复)）；每个含隔离项的批次记一条 `audit_quarantine_requires_resolution` 错误日志（含数量），交运维调查。
- 运行中的 WAL/SHM 辅助文件被移走或替换会使服务返回 503 并拒绝新调用。

<a id="4-保证与不保证"></a>

## 4. 调用行为与限额

| 事项 | 行为与要求 |
|---|---|
| 授权 | 调用 provider 前拒绝缺调用方、调用方与令牌不符、无请求上下文的重判请求。每次尝试前与释放结果前复核授权；对已发出的请求，撤权在结果释放检查时生效。 |
| 尝试 | 仅 provider 明确声明执行前被拒的失败可重试，默认总计最多 2 次尝试、上限 3；超时、断连、格式错误回复和适配器异常进入结果未知流程。发送去重限同一持久 journal；占用检查读取当时的状态。 |
| 审计 | 每个逻辑调用至多写一条终态 `llm_call`。写存储失败保留待写记录，同一 request_id 重放。部署须保护并保留单 worker 的私有状态卷，所有同 UID 进程均须可信；上游 SDK 行为在目标环境另验。 |
| 输出 | 受限 schema 的无效写法在调用方鉴权后、占用检查与 provider I/O 前返回 422，ID 与配额保持可用；区间有序等业务校验由调用方执行。 |
| 限流 | CLI/容器使用默认限额：全局每分钟 60、每调用方每分钟 20，并发 4。限流预占存于 journal，跨重启保留。 |

## 5. 验证范围

[实现说明的验证入口](ai-docs/implementation.md#6-验证)区分合成 transport、隔离存储集成与容器烟测。活动提取的接入已有合成回归。真实模型可用性和费用须在获准的目标环境分别核查，遵守上述凭据、持久状态和停机要求。

## 6. 未完成与待决

- 待验收或接入：真实模型与生产 wire、对端 Octopus 版本、多副本恢复，以及归属、依赖分析和插件的通用接入。活动提取的审计记录与对账流程见[活动提取说明](../../applications/activity_notes/activity/README.md)。
- 正文保留期、作用域与清理（存储侧也无 TTL）；限额和尝试次数的部署入口（CLI 和容器使用代码默认值，provider 超时可配置）。

## 7. 谁来决定什么

- **普通工程选择，由实现者决定**：调用方鉴权（沿用调用方存储令牌）、journal 的单 worker 私有 SQLite 模型与隔离策略、限流默认值、重试上限。评审按普通代码评审意见调整。
- **仍需对应负责人确认**：正文保留期与作用域；Octopus 复用边界与生产对接版本；各业务模块的接入方式（会改变其行为的部分）。
- **已确定的设计**：所有大模型调用必须经模型网关，并带调用方模块和 `root_feedback_id`；默认只存 metadata。按 `accepted` 设计执行。
