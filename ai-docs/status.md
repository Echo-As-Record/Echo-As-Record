---
audience: ai
doc-type: status
based-on: 源材料收件基线 10f8d0d、review/refactor-docs e211491 及账号控制和网关工作区源码、正式发布只读回执与服务状态（2026-12-02 UTC）；C33–C34 架构对照基于 dev ba0f798；撤除依赖调度依据 dev 1c6df78 及本次 MVP 范围确认
---

# 当前实现与设计差距

**源码范围：服务端重构及审阅分支的模块拆分。** 详细用法见[模块入口](../docs/README.md#按模块阅读)；部署状态按实例核对。

| 范围 | 当前实现 | 待办或运行条件 |
|---|---|---|
| 采集与核心收件 | [核心收件](../modules/core/materials/README.md)持久保存材料及去向后回执；可显式开启配对设备直连或加密中继。另有可选 [EarLink PC 收件端](../modules/core/ingest/README.md#earlink-传输可选)，经原生队列取得录音及 Context 持久回执。 | 本版不提供 LibreChat 采集或旧 Ear 导入。各端联调、客户端第三方采集插件安装与运行需独立验收。 |
| 预处理 | [录音](../modules/preprocessing/recording/README.md)转写、环境音、声纹；[位置](../modules/preprocessing/location/README.md)转换与地点归属。 | 收件、投递、业务入库各有状态。历史来源记录不因移除运行模块而删除。 |
| 存储与事件 | 内存与 PostgreSQL 后端、远程 SDK、Outbox/Relay、持久订阅、类型级权限、管理反馈、凭据及存储侧历史恢复。见[存储接口](../modules/core/storage/ai-docs/interface.md)。 | 新空库可显式初始化分域 core 轮廓；旧归属库不受支持，保持原样。备份回环在隔离环境验证。 |
| 归属与调度 | 声纹和 GPS 的分域写者分别维护人物与地点关系。纠正由所属写者处理，不再运行依赖分析或自动派发重判。显式登记仍校验来源，原有历史不清除。 | 旧实例升级前须先停用旧调度进程并核对未决请求，不能靠删除新版服务定义终止旧容器；不重放或清空历史队列。 |
| 活动提取与模型网关 | 提取模块处理活动划分、选规则、纯 Markdown 和建议；模型经网关调用，有 Octopus 与兼容 New API 的入口。见[提取](../modules/applications/activity_notes/activity/README.md)和[网关](../modules/core/llm_gateway/README.md)。 | 真实识别、模型效果和真实外部动作各自验收；未知结果走显式恢复流程。 |
| API、Web 与外部动作 | Web 宿主挂载「活动与笔记」和「时序记录」，API 提供收件、业务反馈和管理入口。见[API](../modules/core/api/README.md)。 | action-v2 由宿主显式接入可信适配器；运维分别检查管理状态和进程就绪状态。 |
| 多用户 | [正式双账号入口](../deploy/account-runtime/production-cutover.md)已认证切换；双账号合成验证和审阅工作区的账号设置见下节。 | 真实双账号录音与提取、运行编排和新版设置正式接线未验。 |
| 第三方模块 | [统一清单与 SDK](../docs/modules/third-party-module.md)、受信外部包目录、权限状态和运行心跳；模块中心按清单分类。 | 进程由部署方管理；客户端第三方插件运行与安装待设计。隔离验收使用仓库外的合成模块。 |
| MCP 与实验功能 | [MCP 入口](../modules/core/api/README.md#mcpcodex-与-claude-code)提供证据／人物查询和归属纠正；[人物记忆](../modules/applications/habit/README.md)为实验功能。 | [只读优先 MCP](../docs/proposals/mcp-interface.md)待评审。 |

## 官方独立应用

普通原生精简发行与[可选的受限分离发行](../deploy/portable/native/README.md#受限实例独立安装时序记录)将[经审核的发行策略](../modules/core/api/src/ear_api/release-applications.json)与独立制品分开。除时序记录外，普通及受限完整发行可选择[独立活动与笔记](../deploy/portable/native/README.md#单独安装活动与笔记)，保留既有捆绑发行及受管第三方扩展。`activity_notes` 用格式 2 封装查询、Web 和可选 `activity` 工作程序；时序记录保留格式 1。启用槽的随机标识参与手动回执指纹，同一实例重启不轮换，停用或移除后失效。受限实例通过停机管理员入口管理，应用降权加载；不等于已在 ARM64、私有 SDK 或昇腾环境验收。见[架构目标](../docs/design/module-lifecycle.md)、[安装](../deploy/portable/native/README.md#最小发行与模块安装)和[验收](verification.md#官方应用独立安装)。

## 录音预处理独立交付

普通及受限原生完整发行可[独立交付录音](../deploy/portable/native/README.md#单独安装录音预处理)。`--separate-recording` 移出录音适配器、页面和可选本地运行时，保留轻量契约、收件与策略。当前是一个审核绑定的处理器槽，不是任意第三方程序加载器。更新版本需另审发行策略，受限模式仍由宿主管理隔离媒体服务。默认捆绑版、其他部署路径和客户端协议不变。[实物验收](verification.md#录音预处理独立安装)分别检查不带模型的装卸和合成代理，不能代替目标硬件实测。

## C33–C34 架构对照

源码基线为远端 `dev` 的 `ba0f798`。目标见[数据流与模块边界](../docs/design/channel-extensions.md)和[决策 C33–C34](../docs/decisions/mvp-confirmed-decisions.md#后续确认)。本节核对基线源码和清单，并区分本工作区的改动。部署状态需按实例查证。

| 差距 | 源码依据与影响 |
|---|---|
| 「活动与笔记」的开关 | 工作区已将[后台提取](../modules/applications/activity_notes/activity/README.md)归入应用。在安装应用的实例上，提取工具继承应用的账号开关与全局策略，应用开关变更后旧确认票据失效。历史共享读取继续由 Storage 授权决定。旧提取设置链接跳转到应用管理。 |
| 「收件记录」与「我的设备」 | 工作区已将[收件记录](../modules/client_support/raw_materials/README.md)登记为 `client_support`，用户设备 HTTP 接口位于 [API 的客户端辅助服务](../modules/core/api/src/ear_api/client_support/devices.py)。兼容既有回执与配对 URL，回执与设备绑定仍由核心服务维护。 |
| 录音处理器 | 工作区的内置录音运行时已将转写与说话人、环境音接为独立任务。录音只收件一次，先发布共享 `audio_ref`，两项处理分别发布和重试。旧批次和既有外置识别器沿用旧协议。见下节的启用边界。 |
| 待办：第三方应用自定义查询接入 | [第三方指南](../docs/modules/third-party-module.md)已有外部清单、SDK、数据授权、受管小材料与结果读取，以及 Web 视图挂载。[应用独立查询挂载](../modules/core/api/src/ear_api/application_queries.py)跳过外部包，并使用审核过的内置查询投影。外部应用自定义 HTTP 路由由自身提供。平台目标与租户数据授权已有基础，此项仅记录，扩展授权和挂载契约另行设计。 |

[时序记录契约](../docs/modules/sequential-records.md)已包含记录类型、来源渠道、处理器与版本、事件时间、`payload` 和 `display_text`。[时序记录应用清单](../modules/applications/sequential_records/web/manifest.json)声明读取 `sequential_record`，实际通过[只读投影](../modules/core/api/src/ear_api/application_queries.py)查询登记类型，Storage 继续核对当前权限。这条路径符合应用按授权消费记录的定义。代码里的 `preprocessing`、`sequential_record` 等公共标识保留兼容含义。

### 录音独立处理的实现边界

内置录音运行时在首次执行时固定存量水位，既有任务沿原路径排空。水位后的录音先验证文件及时界并发布一份 `audio_ref`。确认发布时，[收件队列](../modules/preprocessing/recording/src/ear_adapter/recording_intake.py)在同一事务登记转写和环境音两项任务。说话人和声纹使用转写分段。环境音进程只消费同一音频的 PCM，运行不依赖转写。

每项任务保存独立的状态、尝试次数和发布结果。阶段提交使用绑定录音与阶段的请求 ID，[Storage](../modules/core/storage/src/ear_storage/recording_publish.py)要求同一写入凭据已成功发布所引用的录音，并校验阶段可写入的记录类型、渠道、时界和版本。未知提交只查原请求的回执。外置旧识别器仍使用既有批次契约。

测试覆盖转写先可读、环境音独立重试、重启恢复、一份收件回执和单阶段授权范围。完整 Linux 发行及实际多用户部署验收继续待办。

### 客户端辅助入口归属

复查范围包括内置模块清单、核心 API 路由、Ear Web 导航、模块自带的上传入口和 MCP。按[客户端辅助服务](../docs/design/channel-extensions.md#客户端辅助服务)检查接口用途与数据所有权。

| 实现 | 归属审计 |
|---|---|
| 我的设备、设备邀请和解绑 | [用户路由](../modules/core/api/src/ear_api/client_support/devices.py)已归入客户端辅助服务。邀请兑换、设备身份绑定和材料接收由设备交换实现。 |
| 录音与位置上传页 | 提交继续走原上传入口，状态查询改走 [`client_support` 路径](../modules/core/api/src/ear_api/client_support/paths.py)，录音结果仍走授权的记录投影。旧查询 URL 保留。 |
| 高级查看工作台 `/workspace/` | [连接诊断](../modules/core/api/src/ear_api/static/workspace.js)单独展示，并通过客户端辅助接口查询状态。其余只读标签页使用通用记录接口查证据、历史、活动和笔记。活动生成、手动提取与规则执行由「活动与笔记」负责。 |
| 模块中心、账号管理、多端同步管理员设置 | [模块中心](../modules/core/api/README.md#模块目录与设置导航)、[账号开通](../docs/design/multiuser.md#账号生命周期与自主初始化)和[设备交换管理员 API](../modules/core/api/src/ear_api/device_admin.py)属于平台管理。它们已有宿主控制、账号生命周期或设备端点配置的所有者。 |
| MCP | [现有 MCP 入口](../modules/core/api/README.md#mcpcodex-与-claude-code)是 Agent 的协议适配，复用获准的证据、人物查询和归属反馈。查询数据和归属写入各走原边界。当前单独的[只读优先提案](../docs/proposals/mcp-interface.md)仍待评审。 |
| 人物记忆 | [实验性插件](../modules/applications/habit/README.md)消费转写、活动与归属记录，产出可重新计算的统计与索引，符合基于记录的应用边界。当前交付为 Python 服务和消费者。 |

## 便携发行：账号模块契约

源码中已接入[版本化服务声明](../contracts/modules/service-bindings-v1.schema.json)、独立发行授权、账号私有状态及单次任务上下文。录音继续使用原发布身份和回执；活动提取通过本账号 Storage 和模型端口处理已确认的手动请求，默认无外发、无补扫。三个应用使用只读投影。受信发行包与外部静态扩展的信任边界不同，不动态载入站点目录中的 Python。见[接入说明](../docs/modules/third-party-module.md)和[分层验证](verification.md#便携发行的账号能力绑定)；不据此推断正式实例已经换版。

## 多用户证据与限制

以下为所述版本的历史验收及限制；其中的模块名单不代表当前发行。

- **正式环境，只读核对（2026-12-02 UTC，API `9280e40`）。** `vm-octopus` 正式入口由 `e211491` 原位更新 API，未更换后台。两户认证及各自 Storage 就绪；匿名身份请求返回 401，原户既有业务可读、第二户业务视图为空并拒绝读取原户记录。上传仅做只读回查，未提交真实录音。正式配置有两套 Storage，录音 spool 和 GPS 入站凭据只绑定原账号；账号开关和个人模型配置两项 opt-in 均未打开。旧 `ear-formal-recording-watch.service` 已屏蔽，原账号的 `ear-native-recording.service` 仍运行；这只证明该旧单元的状态，不证明旧调度路径已全面替换，或两户已具备运行编排。合成预览曾部署 Recording Demo；此次预览入口未监听，不能当作在线正式能力。
- **C31 账号配置，正式环境未启用。** 正式模式可独立开启两项配置。`account_module_settings_directory` 启用 `/v1/settings/module-controls`：仅限七个预装采集／预处理／应用模块；管理员读写全局允许上限（默认允许），普通账号读写本账号期望状态（默认关闭），按模块、按作用域做修订检查。`effective_enabled` 是两层策略的交集，不等于 `ready`，也不是进程状态。API 据此过滤应用入口，拒绝停用应用的专属列表请求（含游标翻页），并控制网页录音／GPS 新提交和 LibreChat 证据读取。通用记录与历史版本继续以 Storage 授权为准，原上传回执保留。录音就绪看 worker 租约，若准入已配置，worker 未就绪仍可能入队。GPS 仅显示准入已配置，应用仅显示视图可用；LibreChat／旧 Ear 等没有通用进程状态读回。开关不启停进程、不删除积压，也不接管手机／旧渠道或直连 Storage。录音采用单槽入口时，停用后不再放行新作业。
- **模块参数保存，不是应用。** 清单用 `settings`（或同结构的 `settings_file`）声明普通参数，每个字段指定 `system` 或 `account`；两类字段按作用域校验与保存，和开关共用修订。内置录音目前只声明全局 `moss_device`、`ecapa_device`、`panns_device`，对应 MOSS 转写、ECAPA 声纹、PaNNs 环境声；可保存 `cpu` 或 `cuda`，清单默认依次为 `cuda`、`cpu`、`cpu`。保存的是期望配置，`effective_revision: null`。受管录音单槽在准入时检查启用策略并固定本次任务的设备和修订（`scheduled_placement`）；原生识别路径支持 MOSS 使用 CPU/CUDA、ECAPA 和 PaNNs 使用 CPU，未支持的组合拒绝执行。这不代表正式环境已部署或完成真实硬件验收。预览工作台的模块设置与任务仍是另一套接口。
- **个人模型配置。** `account_model_profile_files` 与 `approved_model_base_urls` 启用映射账号的 `/v1/settings/account-model`：URL、模型及密钥存入私有文件；读回只含获准的 URL、模型、修订及配置／密钥存在状态等，不回显密钥；创建或换 URL 必须提供新密钥；清除会保留并推进修订，同时移除活动配置中的密钥。清除不取消已领用旧快照的调用，也不在提供者侧撤销密钥。管理员仍走独立的全局设置入口，不能读个人配置。网关有账号 profile provider，但必须另行按账号组成，使用私有 journal、该户 Storage 写入身份和同一受信 HTTPS 白名单；每次逻辑调用固定一份 URL／密钥／模型快照，缺失或不允许则拒绝，不回退到全局配置。隔离验收中，提取进程已连接各户网关。配置成功不代表提供者实际可用；正式提取接线和共享 GPU 未变。
- **已验证的合成链路。** 两户从网页上传合成 WAV，经[宿主单槽](../deploy/account-runtime/README.md#录音宿主单槽调度未接入正式服务)调用原生录音 CLI，写入各自的真实 PostgreSQL；各户的提取 CLI 从独立 JetStream 领取手动任务，经本户网关生成笔记。Chromium 验证两户各自读回，接口检查跨户拒绝、来源追溯和模型审计归属。单独测试覆盖 A/B/A 轮转、刷新失败拒领、停领、未知回执阻塞与网关密钥轮换。识别和上游模型都用替身；正式录音、定时提取、生产监督器及共享推理仍按[验收指南](verification.md#正式双账号端到端验收)分别取证。

## C32：网页账号管理与自主初始化

- 管理员用自己的登录凭据开通账号、升降权、停用和移除登录，并修改已绑定的系统模型与全局模块设置；不再额外输入运维令牌。管理员不会因此获得他户的数据权限。停用撤销旧凭据，移除保留历史及不可复用的主体；最后一位有效管理员受保护。已发起初始化或绑定历史空间的账号不能由网页管理员直接重发登录凭据。
- 用户从「设置 → 账号」显式发起初始化。已安装的宿主服务按账号创建并核对 Storage、数据库、事件订阅、独立模型配置与录音收件，成功后发布私有绑定，现有 API 无须重启。不确定的资源或凭据状态阻塞，未核验前不接管、不重做。录音单槽和提取在准入时复核账号状态；停用不再发放新许可，已准入的工作可收尾。账号模块仍默认关闭，个人模型需要用户自行配置，网页提取使用本账号已入库的转写；不启动自动排程。旧单槽每次至多 15 分钟；便携模块绑定版一次手动确认可提取最长连续 24 小时，按证据划分多项活动。两者均使用私有内置笔记规则，不执行外部动作。
- 一份受信材料路由可自动给新账号绑定私有收件与配对存储。图片合成测试验证了两个账号复用公用收件契约、各有回执和处理上下文；没有新增队列服务，不等于已接真实手机图片或 OCR。
- **Octopus mapped 候选已实现，未部署、未完成两旧户原位验收。** [固定运行入口与发布缺项](../deploy/account-runtime/mapped_uid_handoff.md)已接目录／布局助手、独立 Storage/Gateway、按户录音与逐阶段提取准入。Gateway 私有 stop/drain 协议已实现：关闭准入、排空 writer/journal 后 ACK，宿主须同时 join launcher；丢失证明仍为 UNKNOWN，不强杀。可选的七个 existing selectors 已接入 assembly，catalog v2 仅传资源指纹并受 8192-byte 预算保护；loader／incremental／migration 发布前共享校验，不丢户、不将超长当空。已有非空录音的真实 stock CLI 执行证据仅为 **local 合成输入／Storage／识别子进程**；target selectors 仍全 RO，缺原路径 RW spool/scratch/worker-policy 挂载和旧队列执行权交接，原提取拒绝 enabled、enabled 真实链路未验。新动态户路径不能冒充两旧户升级；本轮结果与未验证项见[验证记录](verification.md#c32-隔离验收证据)。
- **验证不等于上线。** 目标机四项无模型隔离／协议测试通过，实际 offline wrappers exec 和错误 peer 拒绝已验；完整 release Python 入口、生产 API 视图、两旧户加第三户全链路尚未验收。本地真实模型另有合成输入通过回执，不能替代上述整栈验收。本轮没有修改正式数据、服务或配置，API 仍为 `9280e40`。PR #50 维持草稿并遵守必需审阅。参见[自主初始化与第三账号验收](verification.md#自主初始化与第三账号验收)与[受管账号宿主配置](../deploy/account-runtime/provision_handoff.md)。

## 待对齐事项从哪里查

- **设计是否已确认**：以[决策索引](../docs/decisions/mvp-confirmed-decisions.md)和[现行设计](../docs/design/design-v1.2.md)为准；候选设计走[提案索引](../docs/proposals/README.md)。
- **接口与权限**：用 `contracts/`、模块测试及当前源码核对。调度接口、历史分配和插件动作交接有单独边界；字段冻结、权限扩大或产品行为改变按仓库规范审核。
- **是否验证过**：用[验证与验收指南](verification.md)确定口径。小样本、隔离容器、真实模型和连续运行分别取证。
