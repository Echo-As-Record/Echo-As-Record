---
audience: ai
doc-type: guide
based-on: 重构基线 10f8d0d 的 modules/core/api、Storage SDK、部署接线和测试；设计 v1.2、插件 MVP 与渠道扩展设计
---

# API：实现与验证

- **使用 API、配置与静态路径**：[模块入口](../README.md)。
- **核对职责与目标**：[设计与信号](../../../../docs/design/design-v1.2.md)、[动态插件](../../../../docs/design/plugins-mvp.md)、[Web 宿主与模块清单](../../../../docs/design/channel-extensions.md#web-宿主与应用)。
- **维护接线**：从 [`app.py`](../src/ear_api/app.py) 和 [`config.py`](../src/ear_api/config.py) 开始。下述内容是代码基线，不推断运行实例、生产状态或提案已获采纳。

## 代码导航

路径相对 `modules/core/api/src/ear_api/`。

| 入口 | 查什么 |
|---|---|
| `cli.py`、`config.py`、`boundary.py` | `ear-api serve\|check\|health`；受保护 JSON、绑定、请求限制和同源；`serve` 单 worker、不注入动作适配器、关闭访问日志 |
| `app.py`、`upstream.py`、`business.py` | 路由与生命周期；当前身份复核、按绑定调用存储；业务类型、反馈写入和投影 |
| `models.py`、`attribution_results.py` | 有界严格 JSON、反馈请求模型；归属单写回执的只读投影 |
| `evidence.py`、`transcript_search.py`、`mcp.py` | 通用字面证据检索、MCP 使用的转写检索和精确人名查询、stdio 工具 |
| `source_timeline.py`、`effective_time.py` | 单事件类型有界摘录；可信宿主才能注入的有效时间投影 |
| `recording_upload.py`、`recording_result.py`、`location_upload.py` | 录音 spool 收件及已发布结果；去存储专用收件能力的 GPS 桥接 |
| `module_manifests.py`、`module_center.py`、`module_settings.py`、`model_settings.py` | 可信安装目录、宿主开关状态、模块/模型设置（分别授权，不共享控制面） |
| `execution.py`、`execution_journal.py`、`execution_http.py` | 旧离线执行、v2 `ExecutionPump`、私有 SQLite 恢复日志及 HTTP 投影 |
| `static/`、`installed_modules/`、`recording_page/`、`location_page/` | flat 的工作台与插件页、Ear Web 宿主、安装清单与模块资产 |

`ear-api` 依赖同工作区的存储/活动提取包校验各自的 `ManagementInput`、`Command` 等输入。修改这些模型前检查API边界；这不是API可以跨所有权写数据的授权。

## 请求、权限与数据投影

- `load_settings` 只读受保护文件（无符号链接、当前 UID、普通单链接、无组/其他权限、≤64 KiB、拒绝重复键并核对读取前后元数据）。默认只收一份 Authorization Bearer；`Boundary` 限制请求总量、时长与 Origin，免登录模式再校验 Host、`Sec-Fetch-Site` 以及写请求的显式同源 Origin。不要把回环免登录监听转发给不受信任的用户；回环配置校验不是网络隔离。
- `authenticated(..., admin=False, session=False)` 在回环管理员测试模式固定选择普通业务、管理或会话绑定；不根据请求自报或 403 回退。`Upstream._verify` 复核存储的身份并阻止两绑定解析到同一存储主体；真正读写仍由存储按其当前授权决定。插件目录只调存储的管理目录，不回退到业务登记表。公开 `/v1/session` 不返回凭据、角色或绑定。
- `submit_feedback` 用主体和 `request_id` 导出反馈 ID，通过 `Context.feedback` 写 `AppendRaw`；回执不可信时重放同一请求，不生成新 ID。活动提取查 `extraction_run`；归属查 `attribution_feedback_result` 而非消费标记。旧持久信封仍用 `pending_contract` 以保持重放；对外投影可为 `attribution_result_query`。依赖分析的 `reevaluate_related` 在这个入口仍只记录。跨模块共享字段须按仓库规则审核。
- `evidence.py` 走 `Reader.query/get`、候选/页/对象计账与响应限额；签名短期游标绑定查询，不授予权限；换进程失效。`live_best_effort` 可截断，10 秒是同步调用间的合作检查，不是硬取消或底层 I/O 的内存上界。`transcript_search.py` 则在单次快照内查转写及引用，MCP 分页请求间不承诺同一快照。MCP 仅用客户端注入的 `EAR_API_URL`、`EAR_API_TOKEN`，不加载 dotenv；实际包含用户确认后的写反馈工具，[只读优先提案](../../../../docs/proposals/mcp-interface.md)尚未采纳。
- 通用记录 API 返回获准 payload，UI 的字段裁剪不等于服务端字段级 ACL。专用投影不返回源文件内容或路径（MCP 的音频片段定位例外，返回受权记录中的相对文件引用）。聊天证据、通用证据有独立开关；仅被活动引用不构成读取授权。

## 安装目录与收件

- `create_app` 发现一次可信 `manifest.json`，Web 展示、模块资源和 `ModuleCenter` 使用同一目录快照。公开 `/v1/web-views`、`/v1/settings/navigation` 只返回展示信息；资源路由仅从清单加载已声明的同包 JS/CSS。无运行控制接线的应用没有启停；`RetiredResultsStatus` 只验证并丢弃旧宿主返回的 `results` 状态，既不是网页路由也不是可写开关。宿主代理及权限见 [宿主代理模板](../../../../deploy/systemd/ear-module-broker.service) 和 [`tools/ear_module_broker.py`](../../../../tools/ear_module_broker.py)。
- 录音 Web 入口只受理并查状态，不调用识别、不直接写原始记录。身份、同源、策略、上传槽位在读取大请求体前检查，真正提交前还要复核。共享 spool 与兼容通路见[录音收件](../../../preprocessing/adapters/ai-docs/recording-intake.md)和[手机客户端协议](../../../../docs/modules/phone-client-protocol.md)。
- GPS 的 `LocationConnection` 使用独立凭据访问存储的专用 `/v1/location-intake`，不是给普通绑定授予通用写入权。预览不写；确认采用专用同源头并再次核对准入。关闭收件不删除回执，也不暂停归属已有订阅。归属处理边界见[归属的实现](../../../preprocessing/attribution/ai-docs/implementation.md)。

## 外部动作与恢复

完整请求和启用条件见[使用说明](../README.md#36-外部动作旧离线切片与可选的-action-v2协议加-http)。默认与 CLI 只查询；旧切片的 `verify` 需宿主注入可信适配器和私有 journal，只查证，不执行。action-v2 需要开关和宿主显式注入，journal 由配置提供并由 `create_app` 生命周期持有；旧的 `ExecutionService.process()` 不作 v2 worker。

- `ExecutionPump.prepare` 冻结批准版本并写 start 反馈；`_sync` 核对活动提取的版本、状态、回执与动作哈希。每个 `pump` 是一个有界回合：待反馈未确认、阻塞或已终态就不执行；残留 `executing` 先只查证；仅明确未执行或通过新握手且显式确认风险的重试可执行。先持久化意图，再调用适配器。
- `_evidence` 严格校验适配器结果，匹配 `action_key`、哈希及成功外部标识。不合格或异常都归 `unknown`，不当作确定未执行。未知不自动重发，人工确认/带风险重试还须核对双方版本；同一 `action_key` 保留。不要清空私有 journal 或用空日志接管已有 `executing`。
- `execution_http.py` 在同一把锁内复核两个版本和当前建议，再推进或恢复；过期返回 409，不变基。任何本地状态都在用本次请求的存储凭据验证读权限后投影；拒读时不泄露建议是否存在。没有真实外部适配器、后台执行 worker 或通用 exactly-once 保证。此 HTTP 接线不等于 活动提取/API 局部 payload 已冻结为公共契约。

## 验证

从仓库根运行，可按改动选择测试。默认测试使用合成数据；缺少门控依赖时的跳过不算已测。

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

`test_no_auth.py` 验证固定绑定与同源；`test_installed_module_directory.py`、`test_module_center.py` 验证独立挂载及开关；`test_recording_upload.py`、`test_location_upload.py` 验证不同收件边界；`test_execution_protocol.py`、`test_execution_http_v2.py` 覆盖恢复、授权、严格证据和并发。最小链路见 `tests/test_mvp_eight_steps_runtime.py`。浏览器对模拟 API、临时真实存储的接口测试、真实样本的历史只读查看是三种不同证据，均不能替代目标环境的生产验证；跨主机转发与重启也需在目标部署另验。旧样本与历次运行记录可从 Git 查阅（本轮清理前的文档基线为 `2c4d5b3`），不作为这里的测试结果。提交前检查见[根 README](../../../../README.md#本地开发与验证)。
