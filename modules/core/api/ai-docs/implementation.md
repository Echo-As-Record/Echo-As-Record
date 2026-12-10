---
audience: ai
doc-type: guide
based-on: 重构基线 10f8d0d 的 modules/core/api、Storage SDK、部署接线和测试；设计 v1.2、插件 MVP 与渠道扩展设计
---

# API：实现与验证

- **使用 API、配置与静态路径**：[模块入口](../README.md)。
- **核对职责与目标**：[设计与信号](../../../../docs/design/design-v1.2.md)、[动态插件](../../../../docs/design/plugins-mvp.md)、[Web 宿主与模块清单](../../../../docs/design/channel-extensions.md#web-宿主与应用)。
- **维护接线**：从 [`app.py`](../src/ear_api/app.py) 和 [`config.py`](../src/ear_api/config.py) 开始。部署状态以目标实例核查为准，提案状态以决策记录为准。

## 代码导航

路径相对 `modules/core/api/src/ear_api/`。

| 入口 | 查什么 |
|---|---|
| `cli.py`、`config.py`、`boundary.py` | `ear-api serve\|check\|health`；受保护 JSON、绑定、请求限制和同源；`serve` 单 worker、不注入动作适配器、关闭访问日志 |
| `app.py`、`upstream.py`、`business.py` | 路由与生命周期；当前身份复核、按绑定调用存储；业务类型、反馈写入和投影 |
| `models.py`、`attribution_results.py` | 有界严格 JSON、反馈请求模型；归属单写回执的只读投影 |
| `evidence.py`、`transcript_search.py`、`mcp.py` | 通用字面证据检索、MCP 使用的转写检索和精确人名查询、stdio 工具 |
| [时序记录路由](../../../applications/sequential_records/src/ear_sequential_records/http_routes.py)、`effective_time.py` | 单事件类型有界摘录；可信宿主才能注入的有效时间投影 |
| [录音路由](../../../preprocessing/recording/src/ear_adapter/http_routes.py)、`location_upload.py` | 录音 spool 收件及已发布结果；去存储专用收件能力的 GPS 桥接 |
| `module_manifests.py`、`module_center.py`、`module_settings.py`、`model_settings.py` | 可信安装目录、宿主开关状态，以及分别授权的模块设置和模型设置 |
| `execution.py`、`execution_journal.py`、`execution_http.py` | 旧离线执行、v2 `ExecutionPump`、私有 SQLite 恢复日志及 HTTP 投影 |
| `static/`、`installed_modules/`、`location_page/` | flat 的工作台与插件页、Ear Web 宿主、安装清单与模块资产 |

`ear-api` 使用存储的 `ManagementInput` 和[共享命令契约](../../framework/contracts/src/ear_contracts/action_commands.py)，不安装活动提取实现。`builtins.py` 只解析受信发行包的 `ear.builtin.v1` 入口；外部清单不提供 Python 路径。[模块任务接口](../src/ear_api/module_tasks.py)统一处理私有路由、调用方绑定与准入。预览只提供独立交互队列的领取与确认；受管模式另有许可和参数读取，按账号生命周期与策略锁校验短时签名并冻结领取时设置。没有旧协议回退或 Python 别名。修改这些模型前检查 API 边界；经 API 提交的反馈仍由各所属方处理和写入。

## 请求、权限与数据投影

- `load_settings` 只读受保护文件（无符号链接、当前 UID、普通单链接、无组/其他权限、≤64 KiB、拒绝重复键并核对读取前后元数据）。默认只收一份 Authorization Bearer；`Boundary` 限制请求总量、时长与 Origin，免登录模式再校验 Host、`Sec-Fetch-Site` 以及写请求的显式同源 Origin。部署须保持回环隔离并仅允许获准操作者访问转发。
- `authenticated(..., admin=False, session=False)` 在回环管理员测试模式固定选择普通业务、管理或会话绑定；不根据请求自报或 403 回退。`Upstream._verify` 复核存储的身份并阻止两绑定解析到同一存储主体；真正读写仍由存储按其当前授权决定。插件目录只调存储的管理目录，不回退到业务登记表。公开 `/v1/session` 不返回凭据、角色或绑定。
- `submit_feedback` 用主体和 `request_id` 导出反馈 ID，通过 `Context.feedback` 写 `AppendRaw`；回执不可信时重放同一请求并复用 ID。活动提取查 `extraction_run`；归属按真实所属方查 `recording_attribution_feedback_result` 或 `location_attribution_feedback_result`，对外投影为 `attribution_result_query`。依赖分析的 `reevaluate_related` 在这个入口只记录。跨模块共享字段须按仓库规则审核。
- `evidence.py` 走 `Reader.query/get`、候选/页/对象计账与响应限额；签名短期游标绑定查询，仅当前进程有效，每次读取仍须授权。`live_best_effort` 可截断，10 秒检查点位于同步调用之间；单次底层读取可能继续执行并在返回前占用超过计账预算的内存。`transcript_search.py` 在单次请求内使用同一快照，MCP 的后续分页请求重新取快照。MCP 仅用客户端注入的 `EAR_API_URL`、`EAR_API_TOKEN`；写反馈工具须用户确认。[只读优先提案](../../../../docs/proposals/mcp-interface.md)尚未采纳。
- 通用记录 API 按服务端权限返回完整 payload；UI 字段裁剪用于显示。专用投影通常只返回元数据；MCP 音频片段定位可返回获准记录中的相对文件引用。聊天证据、通用证据有独立开关，读取须有对应类型授权。

## 安装目录与收件

- `create_app` 发现一次可信 `manifest.json`，Web 展示、模块资源和 `ModuleCenter` 使用同一目录快照。公开 `/v1/web-views`、`/v1/settings/navigation` 只返回展示信息；资源路由仅加载清单声明的同包 JS/CSS。只有具备运行控制接线的安装项才可启停。`RetiredResultsStatus` 只验证并丢弃旧宿主返回的 `results` 状态。宿主代理及权限见 [宿主代理模板](../../../../deploy/systemd/ear-module-broker.service) 和 [`tools/ear_module_broker.py`](../../../../tools/ear_module_broker.py)。
- 录音 Web 入口受理上传并查状态，另由预处理识别和入库。身份、同源、策略、上传槽位在读取大请求体前检查，真正提交前还要复核。共享 spool 与兼容通路见[录音收件](../../../preprocessing/recording/ai-docs/recording-intake.md)和[手机客户端协议](../../../../docs/modules/phone-client-protocol.md)。
- GPS 的 `LocationConnection` 使用独立凭据访问存储的专用 `/v1/location-intake`。预览只读；确认须带专用同源头，并再次核对准入后才写入。关闭收件阻止新提交，保留回执和归属已有订阅。归属处理边界见[位置模块](../../../preprocessing/location/README.md)。

## 外部动作与恢复

完整请求和启用条件见[使用说明](../README.md#36-外部动作旧离线切片与可选的-action-v2协议加-http)。默认与 CLI 只查询；旧切片的 `verify` 需宿主注入可信适配器和私有 journal，只查证，不执行。action-v2 需要开关和宿主显式注入，journal 由配置提供并由 `create_app` 生命周期持有；旧的 `ExecutionService.process()` 不作 v2 worker。

- `ExecutionPump.prepare` 冻结批准版本并写 start 反馈；`_sync` 核对活动提取的版本、状态、回执与动作哈希。每个 `pump` 是一个有界回合：待反馈未确认、阻塞或已终态就不执行；残留 `executing` 先只查证；仅明确未执行或通过新握手且显式确认风险的重试可执行。先持久化意图，再调用适配器。
- `_evidence` 严格校验适配器结果，匹配 `action_key`、哈希及成功外部标识。不合格或异常都归 `unknown`，进入查证或人工恢复。人工确认或带风险重试须核对双方版本、保留同一 `action_key`，并继续使用原私有 journal。
- `execution_http.py` 在同一把锁内复核两个版本和当前建议，再推进或恢复；过期返回 409，调用方须重读。用本次请求的存储凭据验证读权限后才投影本地状态，建议不存在或拒读均返回 404。HTTP 推进由显式请求驱动；真实外部动作须由部署方接入可信适配器并实现幂等。活动提取与 API 的执行 payload 是两者的局部接口。

## 验证

从仓库根运行，可按改动选择测试。默认使用合成数据；报告区分已执行的用例和因缺少门控依赖而跳过的用例。

```bash
uv run pytest modules/core/api/tests
uv run pytest modules/core/api/tests/test_mcp.py  # stdio 子进程、回环 API、内存存储
node --test modules/core/api/tests/ui/*.test.js  # shell 展开测试文件，不传目录
# 可选：本机有 Playwright Chromium；EAR_CHROME 可指定二进制
EAR_WORKSPACE_BROWSER=1 node --test --test-name-pattern='results browser' modules/core/api/tests/ui/workspace-flat-browser.test.js
# 可选：临时 PostgreSQL、NATS、真实回环 HTTP 和活动提取 consumer，合成动作适配器
EAR_RUN_POSTGRES_TESTS=1 EAR_RUN_NATS_TESTS=1 \
  uv run pytest modules/core/storage/tests/test_action_protocol_runtime.py modules/core/storage/tests/test_api_gateway_integration.py
# 可选部署烟测：先构建三个镜像，并预设各环境变量为实际镜像 tag
EAR_RUN_API_GATEWAY_DEPLOY_TESTS=1 EAR_API_TEST_IMAGE="${EAR_API_TEST_IMAGE:?}" \
  EAR_GATEWAY_TEST_IMAGE="${EAR_GATEWAY_TEST_IMAGE:?}" EAR_STORAGE_TEST_IMAGE="${EAR_STORAGE_TEST_IMAGE:?}" \
  uv run pytest tests/test_api_gateway_deployment.py
```

`test_no_auth.py` 验证固定绑定与同源；`test_installed_module_directory.py`、`test_module_center.py` 验证独立挂载及开关；`test_recording_upload.py`、`test_location_upload.py` 验证不同收件边界；`test_execution_protocol.py`、`test_execution_http_v2.py` 覆盖恢复、授权、严格证据和并发。最小链路见 `tests/test_mvp_eight_steps_runtime.py`。证据分为浏览器模拟 API、临时真实存储的接口测试和历史真实样本的只读查看。目标环境另行验证生产链路、跨主机转发和重启。历史记录见 Git（文档基线 `2c4d5b3`）。提交前检查见[根 README](../../../../README.md#本地开发与验证)。
