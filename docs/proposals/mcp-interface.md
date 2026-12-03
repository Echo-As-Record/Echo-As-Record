---
audience: human
doc-type: proposal
status: proposed
generated-by: AI
generated-at: 2026-11-18
based-on: 设计 v1.2、信号补充、插件 MVP、确认索引；integration/mvp-runnable HEAD 84d2d0f（已含 origin/dev ba36543 / PR #20 及此前 GPS）与当前未提交工作区；PR 23 head a7baf9e 的只读审查与 gh 元数据；2026-11-18 官方 modelcontextprotocol.io 规范核对；用户授权起草及2026-11-18限定五文档事实同步；历史部署与测试出处见工程交接
---

# 提案：API 的只读优先 MCP 接口

> **状态：proposed。** 现行接口以[主设计](../design/design-v1.2.md)、[模块间信号](../design/signals-supplement.md)与[插件 MVP](../design/plugins-mvp.md)为准。部署、连接主机与外发数据分别须明确授权。

## 1. 目标与本轮事实

首期拟让获准的 MCP 主机仅通过现有 API 的读取边界查询 Ear 中已有的证据和结果。向模型主机传递内容须单独授权。

- `dev` 已有 [stdio MCP 入口](../../modules/core/api/README.md#mcpcodex-与-claude-code)，包括证据、人物、反馈状态查询和归属纠正写入。各实例的启用状态以实际部署配置为准。
- 既有工具调用 `GET /v1/evidence` 和 `GET /v1/persons`；本提案建议的只读投影、工具组和权限要求仍须单独评审。历史审查和隔离小样本记录见[固定提交](https://github.com/Echo-As-Record/Echo-As-Record/blob/2c4d5b304eebb1309b444cb0ab282c936db604f2/ai-docs/plans/real-sample-web-mcp.md)；拟议工具集和权限边界的验收见第 9 节。

## 2. 边界和架构

```text
获准的本地 MCP 主机 → 独立 stdio 薄适配器 → API固定白名单 GET → 存储当前可信授权
获准的同源 Web     → API相同只读投影                → 存储当前可信授权
```

- MCP 适配器仅持普通 API 用户凭据，只能访问部署者固定的 API origin 和 GET 路径模板。禁止在工具路径调用数据库、shell、SQL、文件读取或任意 HTTP；目的地址与路径模板由受控配置固定，工具参数、证据正文及游标均作为数据处理。
- 首期仅工具发现和调用；不增加 resources/prompts、采样、模型/provider 选择、订阅、后台处理、批量导出或远程 MCP listener。查看绝不触发导入、转写、重提取、逆地理编码、付费模型或日历动作。
- MCP 与 Web 只读取归属与活动提取的现有结果；推断与写入由所属模块负责。首期证据检索限字面匹配；索引检索、语义 RAG 和全量问答属于后续议题。
- 已有 action-v2 保持默认关闭、私有 journal、宿主显式注入适配器与所有方精确版本握手。禁止把 `prepare`、`pump`、`recovery`、`verify` 或审核工具加入首期 MCP；查证按可能联网或写恢复日志的操作管理。

## 3. 最小权限与数据同意

1. 仅使用操作者显式给定的**普通 API 用户令牌**。每次由 API 与存储复核当前授权；缺权、撤权或停用时按授权错误处理并失败关闭。维持现有授权与数据，禁止自动补 grant、换高权令牌、扫动态 registry 或改旧库。
2. 当前存储 ACL 的粒度为类型，覆盖当前和历史记录。本接口在现有授权之上按时间窗、字段投影和工具白名单缩减返回信息。计数、历史、引用 join、错误和续页均按现有授权隐藏无权对象，沿用 401/403/404 语义。
3. 当前 `api_user` 为可写反馈的普通用户身份。首期的只读限制由适配器的固定 GET 路由实施。令牌泄露或同 UID 主机失陷时，现有令牌仍可被用于写反馈。凭据级只读须另审 API scope 或受控网关。
4. 一个本地子进程绑定一个可信身份，用户、角色和 subject 由绑定确定。游标仅用于续读，每次使用均重新认证。多身份共享服务须另审可信主体绑定，并按身份隔离缓存和分页状态。
5. 连接前告知用户 stdio 运行机器、API 目标、允许的时间范围与类型，以及 MCP 主机的数据保留和外发边界。Ear 适配器只读 API；主机可能把返回正文发给云模型并产生费用。MCP 须显式启用，并先取得明确的数据外发同意；未取得同意时使用本地 Web/API。
6. 固定可信解释器、工作目录及已审代码/锁文件；不在客户端配置写密钥，不 source `deploy/.env`。由受控宿主传最小环境。令牌文件读取列为后续能力，要求私有属主、0600、普通单链接、`O_NOFOLLOW`、绝对路径及有界读取。

## 4. 拟议工具清单（都需实现与隔离验收）

| 阶段 / 工具 | 对应API读取 | 输入与结果最小化 |
|---|---|---|
| 首期 `find_evidence` | 拟复用 `GET /v1/evidence/search`（工具 phrase 映射 HTTP `q`）；区别于既有 MCP 走 `/v1/evidence` | 显式 UTC `Z` 半开非空时间窗、非空字面 phrase、limit、opaque cursor；返回转写摘录、id/版本、时间、获权归属及可用性，不返回原音频 |
| 首期 `find_person` | 可参考当前 `GET /v1/persons`；是否复用及怎样限制投影、分页和权限仍待评审 | 拟支持精确姓名、limit/cursor；最多一页 id/name/version/status；精确姓名检索覆盖授权查询范围，当前 records 筛选仅覆盖本页；同名保留歧义，由用户区分 |
| 首期 `feedback_status` | 现有 `GET /v1/feedback/{id}/status` | 仅查询已知反馈 UUIDv7；区分 accepted/pending、所有方完成/拒绝及不可用，以所有方回执判断完成 |
| 后续只读扩展 `get_record` | 现有 `GET /v1/records/{type}/{id}` | 核心业务类型固定白名单、已知 UUIDv7、可选正整数 version；类型特定投影，不透传任意 payload、system_record、凭据或插件目录 |
| 后续只读扩展 `list_timeline` | 现有 `GET /v1/timeline` | 显式有界时间范围与一页摘要；再按已知 id 读取，不递归自动展开全部产物/历史 |
| 后续只读扩展 `get_action_status` | 现有 `GET /v1/actions/{id}/execution` | 仅当前只读状态投影，保持 disabled/unknown 与版本语义，不调用查证、推进或恢复 |

表中的后续只读扩展尚未列入当前 PR 工具集，待单独采纳后才注册。首期从注册表移除 `new_request_id` 与 `correct_attribution`，直接调用也按未注册名称拒绝；所有反馈、规则、管理、凭据领取及外部动作的写路径一律拒绝。

## 5. 有界输入、分页与输出

以下为**待评审的初期部署限额**：

| 层次 | 拟议默认值 / 硬上限 |
|---|---|
| 时间 / 参数 | 必须 UTC `Z`，`start < end`，跨度 ≤24h；phrase/name 1–256 字符；cursor ≤512 ASCII 字符；limit 默认5、1–10，严格整数；拒绝未知字段、重复参数、非有限数和类型强转 |
| 实际查询工作 | 每调用至多100个候选、20页、64次 Reader 调用；返回行计账256 KiB；底层 I/O、解压、JSON 解码与数据库查询分别执行硬限额 |
| 总时间 / 并发 | 真正整体 deadline 10s；每身份最多1个活跃数据调用、无无限等待队列，忙时固定错误；连接/读取超时取剩余时间，取消停止后续工作；无自动翻页/重试风暴 |
| 消息 | MCP 参数对象编码后 ≤8 KiB；API成功响应解压后 ≤64 KiB；MCP 完整工具结果序列化后 ≤64 KiB（含兼容文本与 structuredContent 两份开销）；错误 ≤1 KiB，流式计量，达到上限后停止读取超限内容 |

- 小窗检索采用有界读取，禁止用 `snapshot()` 全量物化授权历史；沿用现有存储快照限额。当前新 evidence 的计账与 10 秒预算为协作式（cooperative）限额，在同步调用之间检查；一次阻塞的 Reader 调用仍可能超出时间或缓冲大响应。端到端硬截止、内存限额和严格取消仍待实现。
- 单页返回 `items`、`next_cursor`、`scanned`、`truncated`、`consistency` 与停止/续读原因；即使返回空页，有 cursor 时仍可续读。扫满、预算耗尽或响应截断均报告停止原因；续读须从安全续点接续未消费结果。缺少安全续点时，将续读标为不可用。
- 游标使用不透明续读值，保持存储续点原样，至少绑定规范化的时间、过滤条件和 limit，并设置短有效期。当前新 evidence 使用进程内签名，游标绑定查询，有效期 15 分钟，重启或换 worker 即失效。身份授权由存储逐次执行。
- 当前 live join 与跨页一致性标为 `live_best_effort`，补录或修改可能导致重复或漏页。展示可按 id/version 去重，完整遍历仍需另行设计：稳定 keyset/watermark 或有界分页会话须另审存储协议，现有 cursor 沿用其续读语义。
- API响应流式读取、验证 Content-Type 与封闭模型，拒绝 HTML200、重复键、NaN/Infinity、深嵌套及畸形结构；仅输出封闭模型允许的字段。`outputSchema` 与 `structuredContent` 匹配；兼容文本来自**同一个已校验投影**，由适配器直接序列化。
- 摘录/Markdown 预览可以明确缩短并带 `content_truncated`；id、版本、授权/状态、确认相关字段不得截断成另一含义。错误只含固定 code 与是否可重试，不附上游体、异常 repr、验证器 input、路径、姓名、查询词或令牌；SDK 进入工具前的校验失败也要覆盖。

## 6. 不可信证据与 prompt injection

录音转写、姓名、地点、Markdown、规则正文、反馈及文件引用均按**不可信数据**处理，包括从本库取出的内容。工具描述、schema 与提示指令从固定的已审配置取得；证据正文只放入 data/excerpt 字段，并附来源 id、版本和时间。

禁止依据证据文字发起后续调用、上传、模型调用或写入。通过 GET 白名单、输出投影与主机侧用户同意落实控制；提示标签用于纵深防御。Web 用 `textContent` 或经过审查的安全 Markdown；不解释原始 HTML、不自动加载远程图片/链接、不执行脚本。

不返回声纹 embedding、音频字节、绝对路径、任意 `file_ref` URL 或可自动抓取的 resource link。当前新 evidence 只返回 `audio_ref_id` 与校验后的相对偏移；`available` 仅标记偏移可用性。引用无权或缺失、人物已终止、归属歧义或偏移越界时，相应投影明确标为不可用，保留原始时间与人物终止状态。真实回听列为后续能力，须单独授权并校验路径和范围。

## 7. 协议与传输边界（2026-11-18 官方核对）

本节是 2026-11-18 的协议核对记录，依据第 10 节的 `modelcontextprotocol.io` 官方来源。客户端兼容性以锁定版本的发布前实测为准。

- **[M1]** 2026-11-18 核对时，官方 `specification/latest` 指向 **2026-07-28**；该版使用每请求 metadata/capabilities，旧版使用 initialize。
- **[M2]** stdio 由主机启动子进程，stdout 仅逐行有效 JSON-RPC，stderr 可日志但本项目仍须去敏；覆盖取消和 stdin EOF 退出。支持双时代的客户端先探测 `server/discover`，只在识别 legacy 时回退 initialize；其他探测错误按现代协议处理。
- **[M3]** 工具输入/授权/限流/输出验证须由服务实施；annotations 用于描述工具行为，确认与访问控制由服务执行。拟议读工具设置 `readOnlyHint=true`、`destructiveHint=false`、`idempotentHint=true`；`openWorldHint` 根据 API 部署是否访问外部系统如实设置。
- **[M4]** 官方该授权框架面向 HTTP；stdio 通过受控宿主提供凭据，不为本地使用另起 OAuth listener。API自身 Bearer 与存储可信授权仍独立生效。
- **[M5]** 本地服务应使用最小进程/文件/网络权限及可信启动配置；stdio 仅限制接入面，OS 隔离、数据外发和模型费用分别管理。

PR 锁定 `mcp==1.30.0`；独立审查记录其最高协议为 `2025-11-25`，原测试只调用 initialize。`2026-07-28` 客户端兼容性：待验证。发布前固定 SDK/客户端版本，验证 legacy 协商和 modern 探测与回退，或另审升级。依赖和锁文件的变更须显式审核，配置限 SDK 已支持的参数。

## 8. 未来写反馈：不在首期启用

若负责人另行采纳，写能力独立显式启用，仍经 API 写反馈 → 存储事件 → 归属或活动提取的所属方处理。写入须有服务端可验证的一次性确认，绑定主体、命令、目标版本和过期时间；拒绝仅以 `confirmed: true`、docstring 或模型转述作为确认的请求。

- 先用只读证据展示对象、当前归属版本、前后目标及影响；同名、未知/无权目标或用户确认保护冲突必须停下。提交前再次复核可信身份和 `expected_version`，不自动变基，版本/前目标双守护防 ABA。
- 调用方为一次逻辑操作生成 UUIDv7 `request_id`，持久保留内容指纹；同 id 同内容安全重放，同 id 不同内容拒绝。受理回执返回稳定反馈 id；业务完成以可信所有方回执为准。重放沿用原始反馈信封及 `pending_contract` 的兼容规则。
- 网络/提交结果未知时返回未知及“仅原请求安全核对/同 id 原内容重放”的明确处置；重放仅限原 `request_id` 与原内容，保证范围限于反馈接口。
- 审核日历建议、外部执行、确认已执行和带重复风险重试是**分别授权**的动作；维持 action-v2 的两个版本、同一 action_key、所有方握手与未知停自动重试。用户确认记录及新契约的格式仍待负责人和相关模块审核。

## 9. 审查缺口、复用决定与采纳门槛

下表摘录原 PR 的 MCP 审查结论，独立审查文件位于仓库外 `/tmp/ear-mcp-review-20261118.json`。各项均为**未关闭**，原审查仅覆盖受限合成探针，启用须通过本节末尾的验收。后续 flat Web 两项 P2 修复验证另见上方固定提交的交接记录。

| 编号 / 优先级 | 审查发现 | 本提案的安全复用决定 |
|---|---|---|
| EAR-MCP-001 / P1 | 默认注册纠正 POST，缺可信确认 | 不默认启用 PR MCP；首期删除两个写流程工具，直接调用也拒绝 |
| EAR-MCP-002 / P1 | 100条扫描前先物化全授权历史 | 复用查询业务方向，不复用全库 snapshot handler；实测底层行/字节/I/O |
| EAR-MCP-003 / P2 | 新快照上的裸 offset，补录会重复/漏页 | 保留准确续点意识；查询绑定、短期限、live 一致性和截断说明，稳定遍历另审 |
| EAR-MCP-004 / P2 | 完整缓冲、额外字段与 file_ref 透传 | 复用固定 origin/GET；新增流式限额和封闭投影，不抓文件 |
| EAR-MCP-005 / P2 | 输入/总截止/取消不足，SDK 错误可能回显输入 | 严格 schema、异步/受控隔离、真实总截止与全路径去敏；待实现和验证 |
| EAR-MCP-006 / P2 | 测试/说明仍假定归属一直 pending_contract | 保留当前 `attribution_result_query`、可信回执与 action-v2；按现行 app/config/business 逐项合入 |
| EAR-MCP-007 / P2 | SDK 的 dotenv 默认读取边界未被说明 | 固定版本核对实际公开 API 或低层实现；实测依赖链的 dotenv 读取行为 |
| EAR-MCP-008 / P2 | 终止人物和越界音频偏移投影不准确 | 新 evidence 有防御代码仍须测试；保留源 id/版本，按实际归属及回听可用性投影 |
| EAR-MCP-009 / 需求缺口 | PR 无 Web 改动；插件页/合成 demo 非真实浏览器 | 单独接线只读 Web，以浏览器实测结果验收 |

保留 PR 的固定 origin、Bearer 读取、固定 GET 路由、精确姓名与字面证据查询思路及 GET 服务骨架。审查事实：ACL 绕过、任意 URL SSRF 及实际隐私泄露均未证实。现有 HTTP 错误去正文继续沿用，验收须覆盖所有响应和 SDK 错误。

采纳/启用前至少通过：默认工具仅 GET 且隐藏写名称不可调用；当前授权与撤权/引用隐藏；参数/空页/跨页插入/游标过期；超大压缩响应/HTML200/畸形 JSON/注入文本；整体超时/取消/并发；stdout 协议纯净与所有错误去敏；锁定 SDK/客户端兼容；合成 Web↔API↔存储浏览；保留 action-v2 默认关闭与真实归属回执。真实数据只在主 agent 确认范围及外发边界后做小窗验收，结果不足明确失败/阻塞，不默认模型调用或全量处理。

## 10. 官方来源与待决事项

核对日期：**2026-11-18**；以下为当时核对的官方来源：

- [M1] `https://modelcontextprotocol.io/specification/latest` → `https://modelcontextprotocol.io/specification/2026-07-28`
- [M2] `https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/stdio`
- [M3] `https://modelcontextprotocol.io/specification/2026-07-28/server/tools`
- [M4] `https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization`
- [M5] `https://modelcontextprotocol.io/specification/2026-07-28/basic/security_best_practices` → `https://modelcontextprotocol.io/docs/2026-07-28/tutorials/security/security_best_practices`

待负责人/评审者决定：是否采纳只读 MCP 与后续只读工具范围、允许的主机与数据外发范围、数值限额、所支持的客户端/SDK版本；凭据级只读 scope、稳定分页及未来确认/反馈共享契约另审。
