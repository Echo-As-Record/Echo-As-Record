---
audience: human
doc-type: reference
based-on: 重构基线 10f8d0d 的 modules/core/api、测试与部署接线；设计 v1.2、信号补充、插件 MVP 与渠道扩展设计
---

# 客户端与 API

用户与管理员的服务端入口：经存储读取数据，接收用户及插件管理反馈，提供 Ear Web 宿主和轻量插件管理页。业务推断与写入由归属和活动提取负责，插件权限由存储管理。

- **使用与运维**：[配置与命令](#3-实际用法)、[Web 入口](#ear-web-入口)、[MCP](#mcpcodex-与-claude-code)；手机兼容收件使用独立的[手机客户端协议](../../../docs/modules/phone-client-protocol.md)。
- **设计与验收**：[反馈](../../../docs/design/design-v1.2.md#5-写入权限与反馈mvp)、[外部动作](../../../docs/design/design-v1.2.md#76-外部动作建议与未知结果mvp)、[动态插件](../../../docs/design/plugins-mvp.md)、[Web 宿主与应用](../../../docs/design/channel-extensions.md#web-宿主与应用)、[API工作分解](../../../docs/design/work-breakdown-v1.2.md)。
- **开发**：[实现、测试与故障排查](ai-docs/implementation.md)、[存储与身份](../storage/ai-docs/deployment.md)、[模型网关](../llm_gateway/README.md)。

## 多用户预览

`ear-api serve-multiuser` 使用独立私有配置，按普通账号访问令牌将请求绑定到各自的 Storage。合成预览配置、隔离验证和启动命令见[运维手册](../../../deploy/multiuser-preview/README.md)；设计见[多用户与共享推理](../../../docs/design/multiuser.md)。常规 `ear-api serve` 保持现有单用户行为。 启用个人模块后，`/v1/user-modules` 使用原有普通账号凭据提供设置与任务；`/v1/module-tasks/{claim,complete}` 只接受 `interaction_callers` 配置中绑定到固定账号与模块的独立凭据。参见[第三方开发指南](../../../docs/modules/third-party-module.md#多用户的个人设置与任务)。

## 正式多用户：部署批准的扩展包（显式启用）

在 `production` 的多用户私有配置中设置 `managed_modules_directory`（API 只读、受信安装目录）、`managed_module_grants`（批准的模块 ID 列表）及原有 `account_module_settings_directory`。安装目录与授权是两件事：未批准的包不会出现在正式网页；已批准的包也默认没有在任何账号启用。浏览器 JS 与 Ear 同源，必须像 Ear Web 源码一样审核；不得在静态资源中嵌入令牌或私有数据。增删包后受控重启 API；公开静态路由只提供本次快照的已批准资源。包格式见[第三方模块开发指南](../../../docs/modules/third-party-module.md)。

- 清单可用 `requires: ["other_module"]` 声明本户依赖。个人在原有模块设置中启停，部署全局策略仍是上限。`effective_enabled` 要求本模块和递归依赖均已安装、批准且本户开启。缺少依赖时保留本户偏好，设置页列出不可用的依赖；既有数据不因此删除，已处理历史不由 API 重放。停止或移除独立进程、放弃未完成材料、撤销 Storage 授权仍是各自独立的运维操作。
- 若重装同一 ID 后旧参数不再符合新的字段声明，仅隔离该模块以及依赖它的模块；其他模块仍可使用。网页标明账号还是全局参数需要修复，展示新声明的默认值作为**待确认的修复建议**，不会自动覆盖已存值。使用本范围的设置页保存完整合法值；若新声明已无字段，选择「确认清除旧版参数」。也可读取本范围详情后连同当前 `expected_revision`、保留的 `enabled` 和完整 `values`（无字段时 `{}`）提交原控制端点；全局参数须由管理员修复。修订不匹配返回 409，不会覆盖并发变更。
- `managed_materials_directory` 可选，使用独立的 API 所有者 `0700` 数据根。`POST /api/v1/source-materials` 接收本户的小型材料，`GET /v1/module-results/{module_id}` 先验证登录账号的个人绑定，再用部署方为**本户、本应用**单独授予的只读 Storage 凭据查询获准结果，不扩展原有 `api_user` 的读取权限。这不是大录音上传或真实设备配对的替代。账号由登录绑定而非请求字段决定，管理员的个人入口仍只使用自己的普通数据绑定。
- 宿主按受信配置为每个 `(subject,module_id)` 设置两条 `managed_module_callers`：`permit_only: true` 的调度凭据和 `permit_only: false` 的执行凭据，二者皆为独立的 43 字符 URL-safe bearer，不能与其他账号或模块共用。`GET /v1/module-tasks/permit` 只返回固定主体、模块及当前布尔准入。`GET /v1/module-tasks/settings` 只向已启用模块的执行凭据返回非秘密设置。预处理模块的 `POST /v1/module-tasks/claim` 要求执行凭据加对应调度器签发的短时单次票据（签名域 `ear-module-task-claim-v2`）；`complete` 使用本次领取回执。领取返回的 `job.settings.admin` 和 `job.settings.user` 各有 `revision` 和 `values`，仅含本户该模块声明的非秘密参数；传给任务不等于模块已实际应用。领取时复核当前账号、模块开关、全局上限与依赖。停用模块或其依赖只阻止新任务；已领取的这一项仍可用准确的 `id` 与 `claim_token` 正常完成确认，但要求同一账号仍有效就绪、该预处理器仍安装获准、专属执行凭据仍有效。不释放未知任务，不因停用自动确认或重放。配置示例、领单回执与未知状态处理见[受管扩展部署说明](../../../deploy/account-runtime/managed-module-extensions.md)和[材料链路验证说明](../../../ai-docs/managed-module-materials.md)。

任务接口不兼容旧版。升级时须同步更换调用方、配置字段和签名域；旧配置无法通过校验，旧端点不重定向，旧票据不能领取新任务。

### 受信 HTTPS 反代入口（默认关闭）

使用 `production` 和 `managed_accounts_only` 的部署可在私有配置中保留
`server.public_origin` 为原回环来源，并可选设置 `server.external_https_origin`，
例如 `https://ear.example.org` 或 `https://ear.example.org:20001`。外部来源须为小写 DNS 域名，
非标准端口须精确写出，不写默认端口 443、路径或尾随斜杠。它不改变按户绑定、
任务调用方绑定或账号权限，不开放私有任务请求路径。若旧版宿主工具必须继续读取同份
配置，也可只在 API 进程的受信部署环境中设置 `EAR_API_EXTERNAL_HTTPS_ORIGIN`，
保持共享 JSON 不变；这两种设置方式只能选择一种。

反代必须终止 HTTPS，保留真正的浏览器 Host 和 Origin，且只允许受信的入口访问
后端。应用会独立核对 Host 与 Origin 是同一对，外部非只读请求需要匹配的 Origin；
伪造的转发头不能添加来源，也不能代替登录。仅设置来源不会启用外部监听。[原生包直接终止 TLS](../../../deploy/portable/native/README.md#自定义-web-入口)时只允许外部 Host，不同时接受内部回环 Host。

在已装配设备交换模块的受管实例上，管理员从「设置 → 多端同步」启停独立工作进程、管理配对和中继；普通账号仍在「我的设备」操作。`GET/PUT /v1/admin/device-exchange/module` 即使工作进程未启动也能读取或提交启停请求；只接受固定动作和修订号，不接受命令、镜像、路径、端口授权或账号身份。宿主确认与实时连接检查分开展示。Web API 不持有 Docker 控制权，不加载网络 SDK，仍可保持 `network=none`。公共 HTTPS 地址沿用本节的部署设置。旧的进程内和自备侧车仍可用；差异和迁移步骤见[设备交换设置](../../../docs/modules/device-exchange.md#实例管理员多端同步)。

需要同时启用受管 EarLink 与「删除用户并清除在线数据」时，使用已开通的 `account-purge-earlink-v1`。HTTP 确认销户只记录撤权和清理意图；可信宿主经 API 私有通道向工作进程索取本代、本户的清理及复验证据。工作进程停用或暂时离线不能证明没有设备数据。旧 `account-purge-v1` 的无设备证明不能沿用；已有实例见[单向迁移说明](../../../deploy/fresh-host/earlink-migration.md)。已有静态侧车仍使用原来的按户清理流程。

## 原生录音上传（默认关闭）

在受保护的 API JSON 配置中显式设置 `recording_intake_root`（绝对路径）和 `public_origin`。
只有一个绑定且其角色为 `user` 时可省略 `recording_intake_owner`；有多个绑定时必须设置为
唯一获准的普通用户 `subject`。API 每次提交和查状态均复核该绑定在存储的当前身份。
已显式启用的回环 `test_no_auth` 沿用业务端点的固定普通用户绑定；将实例及其转发限制在获准的回环测试环境。

将这个私有本地 spool 配给同一用户的接收端和处理 worker。目录必须由运行 API/worker 的同一 UID 拥有，
权限 `0700`，不可位于静态文件目录中；仅记录根目录最后一层可由 spool 创建，部署负责提供父目录和持久卷。
容器内 API 的 UID 为 `10001`。该配置授权所有者按 ID 查询本 spool 的音频处理状态（包括通过[手机兼容收件](../ingest/README.md)进入的音频）；
每个 spool 绑定唯一普通用户，已有录音时须保留该绑定。
另行运行 worker，从共享 spool 接手识别和入库；API 负责接收和状态查询。

- 手动上传：从结果页的「上传录音」进入 `/recording-upload/`，选择 WAV/M4A，填写实际录音开始日期、时间和当时的 UTC 偏移。也可输入已有任务编号查看状态。
- 自动/兼容上传：`POST /v1/recording-uploads`，请求体直接发送 WAV/M4A 原始字节。`Content-Type` 使用 `audio/wav` 或 `audio/mp4`（兼容常见 WAV/M4A 别名）；`X-Recording-Started-At` 必须是有明确偏移的 RFC 3339 时间，例如 `2026-11-20T18:01:02-07:00`。认证仅通过 `Authorization: Bearer …` 请求头。客户端用部署的 `public_origin` 作为 `Origin`，请求 Host 必须匹配；代理须保留这两个头。端点仅接受同源请求，按请求体字节收件。
- 上传的独立限额是 `recording_upload_max_bytes`（默认/最大 512 MiB）和 `recording_upload_timeout`（默认 300 秒，最大 1800 秒，为接收请求体的总时限）。同一 API 进程一次只收一个上传（忙时 429）。上传先在私有 spool 卷匿名暂存，不占用容器 `/tmp`；入队复制期间同卷须能容纳两份上传大小（另加已有数据及元数据）。其他 API 仍按 `max_body_bytes` 和 `body_timeout` 的普通规则。
- `408` 表示请求体接收超时；`507` 的 `recording_insufficient_storage` 表示私有暂存空间或底层配额不足，`recording_trial_storage_full` 表示下述试用容量检查拒绝。若浏览器等不到回执，收件结果未确认；两个网页都不会自动重传，应先核对已有记录。
- 新文件持久入队返回 `202` 和 `{id, state, duplicate}`；相同字节、相同开始时间的重复提交返回 `200` 和同一 ID；同字节不同开始时间返回 `409`，不会修改原任务。若没有收到回执，先核对列表或已有编号；必要时用同样的字节和时间取回原回执。
- `GET /v1/recording-uploads/{id}` 用相同所有者鉴权，返回且仅返回 `{id, state, attempts, error}`。`queued`/`processing`/`committing` 分别表示已排队、处理中和提交中；`succeeded` 是确认入库，`failed` 是失败，`blocked` 把入库结果未知的任务留待部署者核对，保留原任务、暂停重试与重传。录音列表的 `processing` 反映上传策略已启用且工作进程持有实时就绪租约；单项状态查该项回执。`GET /v1/session` 仅在启用时公开 `recording_upload: true`，绑定和 spool 配置保持私有。

已有生产试用实例升级时，在其受保护的 API JSON 中显式添加 `"recording_upload_trial_capacity": {}`
（容器读取 `EAR_API_CONFIG_FILE` 所指向的文件，修改后须重新加载 API）。省略该项不增加任何试用限额。
启用后，可用空间须至少为 `min_free_bytes`（默认 4 GiB）加预计请求大小的两倍；`blobs/` 中已有条目
的逻辑字节数加预计请求大小不得超过 `max_blob_bytes`（默认 256 MiB），且收件前的条目数须少于
`max_blob_entries`（默认 256，可配置范围 1–4096）。三者均可显式覆写为正整数。计入遗留或暂存条目，
不跟随符号链接。不带 `Content-Length` 时按 `recording_upload_max_bytes` 预估；若其大于试用字节额度，
须使用明确的长度，或在该实例内调低请求上限才能接收无长度上传。
此检查只在原生 API POST 读请求体前运行，包括可能的重复提交；不适用于其他入口，不删除任何数据，
不阻止回执读取。它是单 API 进程上的准入检查，不会实际预分配空间或与其他写入端争用时提供硬性配额。
同一 spool 的根目录、暂存文件与 `blobs/` 须在同一卷上；其他写入者仍可能改变占用。

源码接口和 worker 的故障恢复边界见[原生录音接入说明](../../preprocessing/recording/ai-docs/recording-intake.md)。

## 网页大模型设置（显式部署启用）

在 Ear Web 设置中选「大模型调用」（`/results/?view=settings&item=model-gateway`；`/model-settings/` 仍可进入设置）；配置 `model_settings_file` 后，管理员可查看、修改保存的模型 ID。默认使用管理员 Bearer；回环测试须显式启用管理员模式并设置 `test_no_auth_model_settings: true`，网页才会免 Bearer 连接 `GET/PUT /v1/settings/model`。两种模式都复核存储当前管理权限；免登录写请求仍要求匹配配置的同源 Origin。更新按修订号比较并原子写入；旧修订返回 409，请重新读取。页面显示已保存的模型 ID；由操作者重启模型网关后读取新值。上游地址与 API key 通过独立私有配置管理。配置和验证边界见[模型网关部署说明](../llm_gateway/README.md#直连-new-api可选)。

## 模块设置（受保护的管理 API，可选）

模块设置用于 API 本地配置；存储负责插件登记、授权和凭据发放，可信宿主负责进程生命周期。模块设置通过下列 HTTP 接口访问；模型设置保留独立的 `/v1/settings/model` 和对应页面。

- 显式配置 `module_settings_file`（如 `/absolute/private/modules.json`）才开放 API。使用 Linux
  本地文件系统和专用目录：目录由服务 UID 所有、权限 `0700`，沿路径不使用符号链接，已有设置文件
  必须是同一 UID 的单链接普通文件、权限 `0600`。不自动创建目录；文件不存在时列表为空，首次成功
  注册创建文件。用同一个稳定目录供 API 和可信宿主访问，不要单独挂载、移动、替换或删除设置文件。
  写入持有目录锁并原子替换、同步到磁盘；若写入返回 503，先重新读取确认是否已保存，再决定是否重试。
- 所有 HTTP 操作均需要管理员 API Bearer，并向存储复核当前管理权限；`test_no_auth` 下不开放，即使
  是显式回环管理员。不存在面向模块的 HTTP 注册、读回或确认接口。

| 路由 | 请求与响应 |
|---|---|
| `GET /v1/settings/modules` | 返回 `{modules: [...]}`，每项含 `module_id`、`revision`、`effective_revision`、`restart_required` |
| `GET /v1/settings/modules/{module_id}` | 返回上述状态和 `fields`（声明）、`stored`（保存的值）、`effective`（最后确认应用的值，尚无确认则为 `null`） |
| `PUT /v1/settings/modules/{module_id}` | JSON `{expected_revision, values}`，`values` 必须提供全部声明的键；成功返回同一详情，`effective` 仍为上次确认的配置；未知模块返回 404，旧修订返回 409，类型/边界错误返回 422 |

修订从 1 开始；内容变更才递增。同修订且内容不变时重发为无操作；旧修订即使内容相同也会被拒绝。
`effective_revision` 追踪最后一次确认应用的版本；重启后通过实际应用与运行检查确认当前状态。
`restart_required` 表示至少一个 `apply: restart` 字段与上次确认的值不同，或尚无确认。

### 可信宿主与适配器接线

宿主根据受保护的部署配置，使用同一路径创建 `ear_api.module_settings.ModuleSettingsStore(path)`。
只把 `store.bind(module_id)` 得到的 `ModuleSettingsBinding` 交给对应适配器。宿主从固定部署接线选 ID；适配器仅持绑定对象。
把 store、文件路径和管理员凭据留在宿主，加载的 Python 代码和同 UID 进程须属于同一信任边界。
需要使用此接口时，由宿主配置文件并显式注册内置适配器。

```python
# Host wiring: choose the fixed ID before invoking the adapter wrapper.
binding = store.bind("example_processor")

# In the wrapper, using only its injected binding:
snapshot = binding.register(
    {
        "batch_size": {
            "type": "integer",
            "label": "Batch size",
            "description": "Maximum items per pass",
            "default": 10,
            "min": 1,
            "max": 30,
        },
        "source_token_ref": {
            "type": "credential_ref",
            "label": "Source credential",
            "description": "Name of a pre-provisioned, module-scoped environment variable",
            "default": None,
            "apply": "restart",
        },
    }
)
# The wrapper applies snapshot["stored"] first. Once startup succeeds:
binding.acknowledge(snapshot["revision"], restarted=True)
```

模块 ID 和字段键用小写字母开头，其余仅小写字母、数字、下划线，最长 55 字符，不能用保留键
`expected_revision`、`expected_version`。每个字段必须声明类型、`label`、`description` 与有效 `default`。
类型为 `boolean`、`integer`、`number`、`string` 或 `credential_ref`；无字符串到数字或布尔值的转换。
数值能声明包含端点的 `min` / `max`（整数限于 JSON 可精确表示的范围，`number` 接受有限小数）；
文本能声明 `min_length` / `max_length`（最多 512 字符）；`apply` 默认 `live`。凭据字段只存 `null`
（未配置）或 `env:UPPER_CASE_NAME`，不解析、存储或返回秘密值。普通文本、默认值和说明也不得放入
凭据或带凭据的 URL。模块仅在已有授权内解析宿主允许的环境变量名，解析结果留在模块的私有凭据作用域内。
注册相同声明可重试；改变已登记声明返回 409。

运行中用 `binding.read()` 取自己命名空间的当前快照。仅在**完整应用该修订**后调用
`binding.acknowledge(revision)`；若变化涉及重启字段，则保留旧的有效配置，等操作者明确重启、成功应用后
才传 `restarted=True`。模块不可提交替换值。应用失败不确认；确认时遇到 409 表示修订已过时或仍需重启，
先重读并协调，完整应用后再确认。该接口只跟踪整份快照，模块轮询与进程控制由宿主另行管理。

## 本地测试免登录

`test_no_auth` 是严格布尔配置，默认 `false`；默认使用 Bearer 验证。
开启后，API忽略调用者 Authorization；绑定选择只来自受保护部署配置与端点固定映射。
`test_no_auth_role` 仅允许 `user` / `admin`，默认 `user`；`admin` 仅在 `test_no_auth=true` 时有效。
在免登录配置中，绑定的客户端 `token` 可以省略；`storage_token` 仍必需。正常认证仍要求每个绑定提供客户端令牌。能进入免登录实例的本地进程或 SSH 隧道使用者可使用开放的管理和业务接口；保持回环隔离，不转发给 LAN 或公网。
普通用户模式仍要求唯一user绑定且所有请求使用它，管理端点仍403。管理员测试模式必须
**恰好一个user绑定和一个admin绑定**，缺失或歧义拒绝启动；按本轮用户明确授权暴露两项预配置能力：

| 端点 | 管理员测试模式使用的现有绑定 |
|---|---|
| `/v1/me` | 配置的 admin 会话，向存储复核管理员身份；业务权限由普通绑定另行提供 |
| `/v1/plugins`、所有`/v1/management/*` | 可信admin（存储仍复核管理权限） |
| 所有业务路由（列表/详情/历史/检索/反馈/预览/动作） | 唯一普通user，仍受其当前类型授权约束 |

此端点映射仅用于 localhost 测试服务。每条路由使用固定绑定，由存储按该身份的实际授权处理；所选绑定失败时返回该错误。身份及授权由存储独立管理。
业务反馈的主体、来源与幂等键使用实际普通绑定；管理操作由实际管理员凭据接受存储审计。
默认认证模式按Bearer绑定原样处理，不做双映射。

- 必须设置明确的回环 `public_origin`（127.0.0.1、localhost 或 ::1），实际监听和转发也须限制在回环或获准的隔离网络。
- 请求 Host 须与该 origin 的主机和端口一致，拒绝 DNS 重绑定主机；仅健康检查额外允许
  容器回环 `127.0.0.1:8086`。带 Origin 的请求仍须完全同源；跨站/同站非同源的
  Sec-Fetch-Site 被拒绝。所有非 GET/HEAD/OPTIONS 请求都须携带匹配的 Origin，命令行写请求亦然。
- `GET /v1/session` 公开返回 `test_no_auth` 布尔值和显式开启的可选能力，不返回凭据、绑定或角色。
  `/workspace/`、`/plugins/` 和 Ear Web 自动连接后，根据重新验证的 `/v1/me` 显示角色；无令牌输入或登录提示。
  普通用户不发管理请求；管理员自动读取插件目录/管理结果，管理操作仍需手动提交及既有确认。
- 免登录模式下，本地程序只要能访问回环端口并带正确 Origin，就可调用固定绑定本来获准的读写入口。保持监听和转发隔离。
  工作台只发 GET；管理和动作写入须另行提交并通过对应授权检查。
  存储照常复核内部身份、当前类型授权、管理员角色和撤权状态；业务类型读取使用固定普通用户绑定。
  工作台业务请求明确使用既有普通绑定，管理请求使用既有可信管理员；界面显示
  “管理请求使用管理员，业务数据使用普通用户”，不展示内部凭据。
  所选内部凭据失效时失败关闭，并提示部署方检查当前绑定。
- 测试结束设回 `test_no_auth=false` 时，也须将 `test_no_auth_role` 恢复为 `user` 或删除该字段；
  默认认证重新生效，已配置的管理员绑定仍须使用其独立 API 令牌。

### 可选 LibreChat 证据

`chat_evidence_read` 是独立的严格布尔开关，默认关闭。显式开启后，`GET /v1/source-evidence/{id}` 按 UUIDv7 读取一条聊天记录。响应禁用缓存，字段限 `id`、`kind`、UTC `start`/`end` 和最多 20,000 字符的 `text`（会话标题或已存文本）。每次读取由存储复核当前类型读权限，活动引用仅用于定位记录。

默认需要 Bearer。若同时显式开启 `test_no_auth`，沿用现有回环和 Host/Origin/Sec-Fetch-Site 约束，使用固定普通用户绑定，即使会话角色是管理员也不回退或合并授权。能访问该回环实例的本地进程或转发客户端可按 ID 读取该普通绑定有权读的数据；真实聊天数据应保留 Bearer。`/v1/session` 仅在显式开启时返回 `chat_evidence_read: true`。只读来源时间线通过下面独立的有界列表端点读取聊天事件。另有独立的 `source_evidence_read`（默认关闭），允许同一路由按 ID 读取已获授权的 `source_evidence`，额外返回渠道和修订号；它不启用聊天时间线。

## Ear Web 入口

| URL | 用途 |
|---|---|
| `/`、`/results/` | `/` 跳转到 Ear Web；由清单确定首页，没有首页应用则显示通用首页 |
| `/results/?view=module&item=activity-notes` | 活动与笔记 |
| `/results/?view=module&item=sequential-records` | 时序记录；旧 `/results/?view=timeline` 返回 404 |
| `/results/?view=module&item=recording`、`/recording-upload/` | 已配置录音收件时，进入预处理视图或独立兼容页 |
| `/results/?view=module&item=location` | 已配置位置收件时，进入位置信息预处理 |
| `/results/?view=settings`、`/settings/`、`/model-settings/`、`/modules/` | 设置；后两者分别是模型设置兼容入口与预处理管理入口（`/modules/` 须配置模块中心） |
| `/workspace/`、`/plugins/` | 独立的只读高级工作台、插件管理页 |

页面 URL 保留末尾斜杠。静态页面公开；业务 API 通过业务绑定访问，默认使用 Bearer。

### 只读活动与笔记

「活动与笔记」是默认安装清单中的首页应用。按浏览器本地日期和开始时间查看活动、Markdown 笔记；周一至周日，默认选今天。笔记按活动 ID 关联并按需读取。旧活动和版本深链接可用于追溯，历史活动不混用当前笔记。侧栏「高级查看」进入 `/workspace/`。

日时间轴按活动排列。日期卡蓝轨表示全部可读时间线事件的分布，包含录音、转写、已启用的 LibreChat 会话、消息和附件；红轨表示当前可读活动的覆盖。两轨按浏览器自然日各自切成 5 分钟格，跨日分别裁切，夏令时使用实际日长。只要时段内有事件就点亮，瞬时消息也可见；蓝轨统计固定范围内的事件占用格，独立于阅读区筛选。空白表示无可见事件，权限不足和读取故障分别标记。

卡片用单次 `GET /v1/week-coverage` 获取七天两轨；Storage 在重新核对原授权后，只返回占用格，不传送正文，未选日期不预拉活动列表。`/v1/recording-intervals` 保留独立的录音时间区间兼容读取。默认按原始事件时间计算；显式启用下述有效时间投影时，录音和转写才使用校正时界。两轨都不反映提取进度。

「活动与笔记」阅读视图仅发送同源 GET，并以本地安全渲染呈现笔记。普通认证模式令牌只在当前页内存中保留；显式本地免登录沿用原有绑定。各视图及管理端点分别授权，免登录部署保持回环隔离。

### 客户端辅助查询

`GET /v1/client-support/recording-receipts` 和 `GET /v1/client-support/location-receipts` 提供列表或按 ID 查回执。既有上传提交和结果 URL 沿用原行为，旧 GET 回执 URL 兼容。录音使用独立处理器时，回执可附带各阶段的状态。工作台的「连接诊断」使用 `GET /v1/client-support/diagnostics`，按当前会话查询 API 与存储的连通性。

### 内置预处理视图

Ear Web 宿主管理导航、设置、明暗主题、侧栏和主区。位置信息预处理和录音预处理各自维护已安装的 Web 视图，提供侧栏和主区内容（近期收件、上传和详情）。旧录音入口仍独立可用，并共用录音模块的上传校验、状态和结果渲染。未来客户端可按需提供自己的适配；界面仅显示已有适配的模块。

模块 Web 视图随自己的安装包提供；挂载和设置入口见下文。

- **位置**：`/results/?view=module&item=location`。只收手动选取的 UTF-8 JSON 文件，结构为 `{"points":[{"sampled_at":"2026-11-28T09:30:00-07:00","latitude":0,"longitude":0}]}`。每批 1–128 点且不超过 64 KiB；时间必须带明确时区，纬度 `[-90,90]`，经度 `[-180,180]`。确认后才接收；同一时刻和坐标的点幂等去重，同批任意排序复用同一回执。可明确选择以前采集的点，处理范围限本次手动提交。可选配置为 `location_upload_owner`（指定普通用户 `subject`）、独立的 `location_upload_storage_token`（存储的专用收件身份）及 `public_origin`。API：`POST /v1/location-uploads/preview` 预览、`POST /v1/location-uploads` 确认（须带 `X-Location-Upload-Confirm: true`）、`GET /v1/location-uploads` 与 `GET /v1/location-uploads/{id}` 查看回执。回执确认收件，新入库点由位置归属写者处理。关闭位置收件只阻止新提交，保留既有回执、归属订阅和其他来源的独立路径。
- **录音**：`/results/?view=module&item=recording`，保留 `/recording-upload/`。仅接受录音和必要采集元数据。列表与结果由同一个普通所有者绑定读取；只有已确认入库的录音才展示转写、当前说话人标签与环境音。正式识别 worker 单独部署；无可验证的处理状态时仅展示收件状态。

录音结果由 `GET /v1/recording-uploads/{id}/result` 返回：未确认发布为 404；`part=transcript` 或 `part=ambient` 可跟随相应 `next_cursor`。人物取同一授权快照内的当前归属，未知时保留局部说话人标识；不返回文件路径、向量或 GPS。

录音和位置均使用普通所有者绑定并复核当前权限；启用时请求的 Host 须匹配 `public_origin`，提交和位置预览须带同源 `Origin`。回环免登录实例不得公开端口；这两个入口不扩大通用写 API。位置的写入只经存储的专用 GPS 收件能力；启停新输入不重置归属订阅。

### 模块目录与设置导航

API 启动时读取可信安装包各自的 `manifest.json`；业务视图的源码和清单在 `modules/{applications,preprocessing,collection}/<module>/web/`，发布时按原目录层级装入 API 包的 `web_modules/`。录音与位置的目录分别是 `recording/web/` 和 `location/web/`，清单 ID 与资源 URL 仍使用 `recording_upload` 和 `location_upload`。仅提供登记信息的清单仍可位于 `ear_api/installed_modules/<module_id>/`。增删包后重新启动 API 即可刷新目录。退役的 `legacy_ear`、`collect_librechat`、`librechat` 不参与发现、运行或设置操作。旧保存设置可继续加载，不重置其他模块修订。

`GET /v1/web-views` 仅提供已配置的业务视图元信息。业务入口可声明 `frontend.view_id` 和按加载顺序列出的同包 JS/CSS；唯一声明 `frontend.home: true` 的视图成为默认页，否则显示通用首页。宿主只通过 `/results/module-assets/{module_id}/{filename}` 取得已声明的同包资源。部署时按宿主代码的信任级别审核模块包及其脚本。托管视图可声明 `frontend.rail_icon`（`calendar`、`sequence`、`pin` 或 `microphone`）；宿主从固定图集中绘制，首次加载时无需执行各视图脚本，未声明则用通用图标。随服务端安装包提供的 `collection` 视图仅作为可选业务视图，可以作为模块中心里的页面入口。视图使用独立接口授权，加载范围为受信本地安装包。

「核心」中的采集、预处理和应用管理共用 `/v1/module-center`，无实际运行控制接线的安装项不显示开关。只有模块同时声明非空 `config` 和有效的同包 `frontend.settings` 资源时才出现其独立设置入口；清单中的字段、默认值及凭据引用不发给浏览器。设置适配器不因此取得配置读写能力，实际配置接口须另行接通并保留自己的权限校验。空设置组不显示。`/modules/` 进入预处理模块管理。

配置 `external_modules_directory` 后，API 启动时将审核过的第三方清单并入同一个目录。`GET /v1/module-center`（管理员）显示安装、数据访问、运行和页面；外部模块的数据访问取自 Storage，运行取自独立心跳目录。配置 `module_center_directory` 可管理内置运行开关，要求回环免登录管理员模式、启用静态页和专用 Unix socket/状态目录（API 只读）。`PUT /v1/module-center/{module_id}` 以 `{enabled, expected_revision}` 提交变更，须同源，仅用于固定宿主接线。见[第三方开发指南](../../../docs/modules/third-party-module.md)。

- 固定接线范围：已配置的录音/位置收件（`recording_upload`、`location_upload`）。位置项还须宿主提供对应状态。分别查看已保存开关、待生效状态和实际运行状态。
- 旧宿主返回的 `results` 状态仅为升级兼容而读取；界面只为有独立生命周期接线的安装项提供启停。活动与笔记、时序记录、原材料各由其安装清单挂载，Ear Web 宿主提供常驻基础设施。
- 关闭录音或位置收件只拒绝新提交，不删除现有回执或重置归属订阅；已配置的 `/recording-upload/` 仍可用于看旧回执。模板见 [宿主代理模板](../../../deploy/systemd/ear-module-broker.service)；不向 API 提供 Docker socket 或 systemd 总线。

### 设备收件原件

多用户生产入口使用个人账号 Bearer，账号及合法设备来源由服务端确定。需要已就绪的个人环境和设备材料端口（设备服务、私有 socket 或便携版已有账号收件目录），不要求开启「收件记录」、时序记录或识别。设备配对凭据不能用来读取原件。原有 `/v1/raw-materials` 是收件回执查询，不代表文件仍在。

- `GET /v1/materials?kind=recording_audio&limit=25` 返回 `{items,next_before}`；参数均可省略，`limit` 为 1–100，可用 `source` 精确过滤设备来源，`since`（含）和 `until`（不含）按采集开始时刻筛选，使用带已知时区的 ISO 时间。按当地日查询时传当地零点和次日零点。按采集时间、回执 ID 倒序，下一页保持筛选条件并传 `before=<next_before>`，值为 `null` 时结束。
- `GET /v1/materials/{id}` 与列表项均返回 `{id,source,kind,version,media_type,captured_at,ended_at,size,state}`。`id` 是服务端收件 UUID，不是客户端 `material_id`、记录 ID 或 `audio_ref`；`version` 是材料格式版本，`size` 为字节数。`ended_at` 可能为空。`accepted` 和 `dispatched` 只表示交接进度，不代表识别成功。
- `GET /v1/materials/{id}/content` 流式读取。支持单段 `Range: bytes=0-65535`、开放末尾与后缀范围（206，非法或多段返回 416）；`HEAD` 返回全长。响应禁止缓存。读取中删除或服务失联会中断传输，客户端须核对长度。
- `GET /v1/materials/{id}/processing` 返回 `{id,state,job}`。仅在该账号挂载录音适配器时提供；待交接或没有关联任务时 `job` 为 `null`。`job.id` 是任务 ID，`job.state` 是录音引用发布进度；拆分后分别读取 `job.processors[]` 的 `phase`（`speech`、`ambient`）、`state`、`attempts` 和 `error`。引用发布成功不代表两个阶段都已完成。
- `GET /v1/materials/{id}/records` 复用同账号 `/v1/recording-uploads/{job_id}/result` 的授权、投影和分页。默认同时读两类；用 `part=transcript` 或 `part=ambient` 及各自的 `cursor` 翻页。未发布引用时返回 404。删除后请通过时序记录本身访问已发布结果。
- `DELETE /v1/materials/{id}` 要求同源 `Origin`。尚未完成交接或共享原件仍被任务占用（包括暂停或提交结果未知）返回 409；允许删除时清除收件原件并返回 204，重复删除仍为 204。保留去重回执，同一份材料重传不恢复原件。删除后列表不再显示，详情和内容与无权访问的 ID 一样返回 404。

当前仅管理设备收件中的 `recording_audio`，不读取 Context、GPS、旧上传入口、已拒收或旧版已释放的文件。不回填历史。分派后保留原件会增加磁盘用量；删除**不是全服务器音频擦除**，不会清除处理器副本、已有记录、备份或客户端文件，也不承诺 SQLite 文件立即缩小。升级时同步更新 API、设备服务与分派进程，旧版分派仍会释放字节。见[源材料收件](../materials/README.md)。

### 转写文字编辑

使用个人业务身份 `GET /v1/records/transcript_segment/{id}` 读取完整 `payload.text` 与 `version`。向同一路径的 `/text` 发送 `PATCH`，仅接收 JSON `{"expected_version":1,"text":"修订后的文字"}`。生产多用户入口要求同源 Origin，不接受运维身份。Storage 只允许有转写读取权的可信 API 模块使用专用编辑操作；不授予普通记录更新权。此接口和普通记录读取一样，独立于应用列表投影及预处理器开关。

成功返回 `{id,version,text}`；文字未变不新增版本。旧版本返回 `409`，请核对最新记录后再提交；无此转写返回 `404`。拒绝额外字段、空白、NUL、超过 8192 字符的正文和已标记截断的原记录（`422`）。用 `?version=1` 查看原文，或用 `/history?after_version=0&limit=10` 逐页读取，后续使用 `next_after_version`，为 `null` 时结束。见[转写文字修订](../../../docs/modules/sequential-records.md#转写文字修订)。

### 时序记录应用

「时序记录」不等待活动提取。以浏览器本地时间合并录音、转写及已启用的 LibreChat 会话、消息、附件。旧 Ear 筛选以登记来源和明确的录音引用为准；来源不明的条目只在「全部来源」出现。LibreChat 只读已归档记录，不在线查询或下载附件。

`GET /v1/source-timeline` 不带参数时发现有读取权限的时序类型；`view=records` 提供通用纯文本列表，支持按具体 `collection_channel_id` 筛选（见[时序记录接口](../../applications/sequential_records/README.md#列表读取)）。既有 Web 页面继续调用分类视图，每页只投影一个事件类型，窗口最长 26 小时、每页最多 16 项；已有 Storage 类型授权每次重新核对。返回时间、类型、来源、短标题和有限文本摘录。按流分页归并；滚动接近底部自动加载下一批，首批内容不满视口或过滤出空页时自动继续。权限不足与确实为空分别提示，读取失败才提供重试。分页读取实时归档，各页可能反映不同时间的状态。已归档的 LibreChat 消息以正文文本呈现；用户和助手消息的摘录在现有长度内按安全 Markdown 渲染，禁用 HTML 执行和远程图片。原始记录照常保留，其它事件按文字显示。

#### 有效时间投影（实验性，仅宿主显式注入）

默认和常规命令行仍使用原始事件时间。可信宿主可在 `create_app` 中显式传入 `time_projection`，使只读来源时间线、录音区间和周覆盖使用同一录音/转写显示时间。原始记录接口、短语搜索、活动、笔记和 worker 不受影响；启用需要匹配的 Storage 周覆盖支持，不读取正文作为回退。适用范围与未采纳的跨模块语义见[有效时间提案](../../../docs/proposals/effective-time-projection.md)。

### 结果页公式排版

时间线的 LibreChat 消息、活动概述和笔记正文支持 `$...$`、`\(...\)` 行内公式，以及 `$$...$$`、`\[...\]` 独立公式。代码块、行内代码不解析；不支持、超限或不完整的公式保留原文。浏览器用本地 KaTeX 0.19.1（MIT）生成 MathML，不访问 CDN、不放宽 CSP、不加载公式中的链接或图片。`/workspace/` 不启用此扩展。

本地资产 `src/ear_api/static/katex.min.js` 来自 npm `katex@0.19.1` 的 `dist/katex.min.js`；SHA-256 `fa140498b8cfc8302cbe5e7cb1bdbc1f952bc38b3fa258ede09e73edbf9a74bc`。同目录保留 npm 原始 `LICENSE`（`KaTeX-LICENSE.txt`），页面以 SRI 固定脚本内容。

### 工作台每个页面做什么

| 页面 | 当前实际功能与边界 |
|---|---|
| 概览 | 检查 API 到存储的连通、17 类数据的可读性与最早一条的入口。 |
| 证据时间线 | 按时间范围查看活动和不同原始证据流，分页与短语检索；搜索窗口最多24小时，有界扫描/截断会提示。 |
| 活动 | 查看划分结果、描述、关联证据、产物、动作建议及规则选择；不触发提取、不编辑活动。 |
| 产物 | 安全展示Markdown正文、关联记录、版本历史和差异；不生成、不编辑，不加载正文里的外部图片/链接。 |
| 人物 | 查看已归属人物（含未命名人物）、参考声纹、关联归属及版本历史；不改名、不纠正归属。 |
| 地点 | 查看参考GPS、已有逆地理编码地址与相对位置示意；无地图底图，不调用外部地图/地理编码。 |
| 规则 | 查看自然语言适用范围、提取指令、可选动作及历史版本；不编辑规则或重算历史。 |
| 动作建议 | 查看日历/提醒建议、状态和只读执行状态；不审核、不执行、不重试。 |
| 追溯 | 按类型和 ID 查看记录、历史、差异、引用及反馈状态；完整依赖图与新鲜度仍待公共 API 接入。 |
| 插件管理（独立页） | 已授权管理员可登记、授权、启停、管理凭据和历史任务。测试时须选择显式管理员身份；操作须手动确认。 |

## 2. 已知边界

- **反馈**：活动提取的命令和归属的六类回执查询已接线；按范围重新归属待接入。不再受理 `reevaluate_related`。
- **外部动作**：action-v2 由可信宿主选择性接线，默认和命令行都不执行；仓库不带真实日历/提醒事项适配器或自动执行 worker。见[外部动作](#36-外部动作旧离线切片与可选的-action-v2协议加-http)。
- **管理**：管理反馈由存储异步处理。安装目录列出已安装项，模块中心经宿主代理管理本地启停，动态插件授权由存储负责。

## 3. 实际用法

### 3.1 前置条件

- 存储 服务在线，并已为本服务签发 `api` 模块的凭据：普通用户绑定用普通 `api` 凭据；管理员绑定必须是存储里带可信管理员角色的 `api` 凭据。凭据怎么签发、怎么授权，见[存储部署指南](../storage/ai-docs/deployment.md)。API 不创建身份、不迁移数据库、不读 `.env`。
- 每个绑定都需要 43 位 `storage_token`（API 调用存储使用）；正常认证还需要 43 位客户端 API `token`（仅在 `test_no_auth` 模式可省略）。生成方式：`python3 -c "import secrets; print(secrets.token_urlsafe(32))"`。所有令牌必须两两不同。

### 3.2 配置文件

JSON 配置必须是当前用户拥有的单链接普通文件，路径指向实际文件，组和其他用户权限为零（如 0600），大小至多 64 KiB，键唯一。条件不满足时拒绝启动：

```json
{
  "storage_url": "<存储服务的根地址，只含协议、主机和端口，如 http://127.0.0.1:端口>",
  "bindings": [
    {"subject": "alice", "role": "user",  "token": "<43位>", "storage_token": "<存储签发的 api 凭据>"},
    {"subject": "ops",   "role": "admin", "token": "<43位>", "storage_token": "<存储上带管理员角色的 api 凭据>"}
  ],
  "public_origin": "http://127.0.0.1:8086",
  "execution_journal": null
}
```

- `public_origin`：浏览器地址栏的来源必须与它完全一致，否则带 `Origin` 的请求得到 `cross_origin_denied`。
- `static_dir`：默认使用随包的 `static/`；显式写 `null` 可关闭页面（与模块中心配置不兼容）。
- `chat_evidence_read`（严格布尔，默认 `false`）：允许结果页通过现有类型授权读取已归档的 LibreChat 事件摘录，并计入周覆盖。类型登记和读授权由存储单独配置；该配置不启用采集。在受管账号中还须该账号曾获准读取、全局未禁止；原先不可读的账号不因退役而新增读取权限。
- `execution_journal`：外部动作的私有恢复日志路径；不设则外部动作状态显示 `disabled`。
- `execution_action_v2`（严格布尔，默认 `false`）：同时设置 `execution_journal` 并由可信宿主调用 `create_app(settings, adapter=…)` 才启用 action-v2 的 HTTP；`ear-api serve` 的推进类路径返回 501。见第 3.6 节。
- 可选：`timeout`（默认 10 秒，≤60）、`max_body_bytes`（默认 65536，上限 65536）、`body_timeout`（默认 10 秒，≤30）。
- 最多 64 个绑定，`subject` 不得重复。

### 3.3 命令

```bash
# 先设置 EAR_API_CONFIG 为 API 配置文件的绝对路径（受保护文件，见上文配置说明）；未设置会直接报错退出。
(
  set -e
  : "${EAR_API_CONFIG:?先设置 EAR_API_CONFIG 为 API 配置文件的绝对路径}"
  uv run --frozen ear-api check  --config "$EAR_API_CONFIG"    # 只校验配置，不连存储
  uv run --frozen ear-api health --config "$EAR_API_CONFIG"    # 连存储，输出 ready/unavailable，退出码 0/1
  uv run --frozen ear-api serve  --config "$EAR_API_CONFIG" --host 127.0.0.1 --port 8086    # 默认值，需要时直接改
)
```

`--config` 也可用环境变量 `EAR_API_CONFIG`。`serve` 固定单 worker（外部动作日志要求）。失败时只输出 `{"code":"api_startup_or_health_failed"}`，不回显配置、令牌或异常文本。

容器：`deploy/Dockerfile.api`；可选覆盖文件 `deploy/compose.api-gateway.yaml`（profile `api-gateway`，需显式提供受保护的配置文件路径 `EAR_API_CONFIG_FILE`，其文件须为 UID 10001、权限 0600）。覆盖文件不做迁移、不初始化身份；新建命名卷会复制 UID 10001/0700，已有命名卷不会自动修复权限，权限不对时服务拒绝启动。模型网关网关见[模型网关入口](../llm_gateway/README.md)。

### 3.4 接口一览

除静态页面外，所有响应是 JSON，错误形如 `{"code": "..."}`，不含密钥、请求体或内部异常。默认认证：`Authorization: Bearer <API 令牌>`，只认请求头；显式本地测试模式例外见上文。

| 方法与路径 | 谁可用 | 说明 |
|---|---|---|
| `GET /health/live`、`GET /health/ready` | 无需认证 | 存活；就绪（范围仅为 API 到 存储 的连通） |
| `GET /v1/session` | 无需认证 | 测试模式标志及已开启的可选能力，无凭据/身份信息 |
| `GET /v1/source-evidence/{id}` | 显式启用，存储复核读权限 | 有界聊天或 `source_evidence` 文本投影；相应能力关闭时 404 |
| `GET /v1/me` | 任一绑定 | 当前主体与角色（会先向存储复核身份） |
| `GET /v1/records/{type}` | 任一绑定 | 分页列出（`limit`、`cursor`、`start`、`end`、`include_superseded`）；类型按下述核心登记表规则推导，集合外返回 404 `not_found` |
| `GET /v1/evidence/search` | 任一绑定 | 有界字面证据查询：`start`、`end`（UTC Z，非空、至多 24 小时）、`q`（1–256 字符）、`limit`（默认 10，范围 1–10）、`cursor`；按当前授权执行 `live_best_effort` 搜索，在同步调用之间检查时限，达到搜索预算时标记截断 |
| `GET /v1/evidence`、`GET /v1/persons` | 任一绑定 | 转写证据与人物精确查名，供 [MCP](#mcpcodex-与-claude-code) 使用，与 `/v1/evidence/search` 分开 |
| `GET /v1/timeline`、`GET /v1/apps/activity_notes/timeline` | 应用可用且当前账号获准，存储复核；应用不可用时 404 | 同一活动列表；不依赖后台提取。共享 `activity`、`artifact` 记录与版本读权限独立 |
| `GET /v1/week-coverage` | 任一绑定，存储逐类型复核 | `days` 为 1–7 个逗号分隔的 `start/end`（UTC Z 整秒），每段最长 26 小时、总范围最长 8 天；仅返回覆盖格和授权可用性 |
| `GET /v1/source-timeline` | 任一绑定，存储逐类型复核；启用账号模块控制时须开启 `sequential_records`，否则返回 404 | 空查询发现可读类型；通用列表用 `view=records`，可带 `collection_channel_id`；原 Web 视图使用 `source` 分类。两者均按 `start`、`end`、`kind`、`limit`、`cursor` 逐类型分页 |
| `GET /v1/recording-intervals` | 任一绑定，须有 `audio_ref` 读权限 | `start`、`end`（最长 48 小时）、`limit`、`cursor`；只返回录音区间 |
| `GET /v1/records/{type}/{id}`（可加 `?version=`） | 任一绑定 | 单条 |
| `GET /v1/records/{type}/{id}/history` | 任一绑定 | 版本历史（`after_version`、`limit`） |
| `POST /v1/feedback` | 任一绑定 | 提交反馈，见下。[活动独立发行](../../../deploy/portable/native/README.md#单独安装活动与笔记)的 `extraction` / `extract` 仍须有获准的手动工具和确切授权区间；未接入或停用返回 404，不能借重装重新认领旧请求 |
| `GET /v1/feedback/{id}/status` | 任一绑定 | 反馈处理状态 |
| `POST /v1/previews/reextract`、`GET /v1/previews/person/{id}` | 任一绑定 | 只读预览，不写任何数据 |
| `GET /v1/actions/{suggestion_id}/execution`、`POST .../recovery` | 任一绑定（读权限由存储判定） | 外部动作状态与恢复操作；默认走旧切片，启用 action-v2 后的行为见第 3.6 节 |
| `POST /v1/actions/{suggestion_id}/prepare`、`POST .../pump`（可选action-v2） | 任一绑定（读权限由存储判定） | 只在 action-v2 已启用时可用，否则（含命令行服务）501；见第 3.6 节 |
| `GET /v1/plugins` | 仅 admin | 插件目录（存储只读元数据；`online` 恒为 `null`） |
| `POST /v1/management/requests` | 仅 admin | 提交由存储 `ManagementInput` 校验的反馈，受理返回 202、`feedback_id`、`result_id`；执行结果通过管理结果查询 |
| `POST /v1/management/credentials/{feedback_id}/claim` | 仅 admin | 一次性领取凭据，空请求体；第二次被拒 |
| `GET /v1/management/results`、`/results/{id}`、`/history/jobs/{id}` | 仅 admin | 管理结果与历史补处理任务状态 |
| `/plugins/` | 页面本身无需认证 | 插件管理页；必须带结尾斜杠，`/plugins` 返回 404 |
| `/results/` | 页面本身无需认证；业务读取沿用现有绑定 | Ear Web 宿主；启用静态页时 `/` 跳转到这里 |
| `/workspace/` | 页面本身无需认证；默认业务读取须普通API令牌，测试模式自动连接 | 只读工作台，不提供写反馈或外部动作按钮 |

可浏览业务类型从 `ear_contracts.DEFAULT_REGISTRY`（随代码发布的核心登记表，也是 `MemoryStorage` 的默认登记表）推导：仅纳入 `kind` 为 `raw_record`、`semantic`、`rule` 的核心类型，并排除 `plugin_management_feedback`。登记表暂无管理类型标志，API 用 `MANAGEMENT_TYPES` 显式排除该类型，因为插件管理反馈走管理接口；所有 `system_record` 都不纳入。共 17 类，包括登记表的 `gps_geocode` 和本地补充的 `rule_selection`（`business.py`）；列表、单条及历史接口共用此集合，权限仍由存储检查。

此处不在运行时请求存储的 `/v1/registry`，也不自动纳入动态插件类型。

**提交反馈**（202）：`request_id` 为调用方生成的 UUIDv7；同一请求重试必须复用同一 `request_id` 且内容相同，反馈 id 由主体与 `request_id` 确定性推出，重放不会产生第二条。

```bash
# 先设置：EAR_API_URL（API 根地址，形如 http(s)://主机[:端口]）、EAR_PERSON_ID（要改名的人物 id，须是你自己数据里的真实 id）；缺少的会逐项询问。
# 令牌用 read -rs 输入（不回显、不进 history），经 stdin 交给 curl，不出现在命令行参数里。
# 重试同一请求：export EAR_REQUEST_ID=上次打印的值，复用同一 request_id 且内容相同。
# `attribution` 命令的结果投影与 `create_place` 见下文；`dependency` 命令仍只记录 `pending_contract`（见第 2 节）。
(
  for v in EAR_API_URL EAR_PERSON_ID; do
    if [ -z "${!v:-}" ]; then read -r -p "$v: " "$v"; fi
    [ -n "${!v}" ] || { echo "缺少 $v" >&2; exit 1; }
  done
  read -rs -p "调用方令牌（不回显）: " TOKEN; echo
  export EAR_PERSON_ID
  : "${EAR_REQUEST_ID:=$(uv run --frozen python -c 'from ear_contracts.base import new_id; print(new_id())')}"
  export EAR_REQUEST_ID
  echo "request_id=$EAR_REQUEST_ID" >&2
  body=$(uv run --frozen python -c 'import json, os; print(json.dumps({"request_id": os.environ["EAR_REQUEST_ID"], "module": "attribution", "command": {"kind": "rename", "target_id": os.environ["EAR_PERSON_ID"], "name": "新名字"}}, ensure_ascii=False))')
  curl -sS -X POST "$EAR_API_URL/v1/feedback" \
    -H @- -H 'Content-Type: application/json' --data-binary "$body" <<< "Authorization: Bearer $TOKEN"
)
```

- `module` 为 `extraction` 时，`command` 沿用 活动提取 既有的 `Command`，返回 `integration: "existing_command"`，状态来自对应的 `extraction_run`。
- `module` 为 `attribution` 时，只接受 `correct_attribution`、`confirm_attribution`、`add_reference`、`remove_reference`、`rename`、`create_place`、`reattribute_range`。
  - **`attribution` 命令**：这是客户端传递的业务名，不是存储写者。API 使用当前账号的存储凭据核对声纹/GPS 和目标实体，选择 `recording_attribution` 或 `location_attribution`。跨域、无权、未知或不完整的输入不会转发；客户端不能自行指定写者。
  - 受理返回 `integration: "attribution_result_query"` 和 `pending`。只有可信的 `recording_attribution_feedback_result` 或 `location_attribution_feedback_result` 才能证明对应操作完成，不能把“已受理”当成“已生效”。
  - 记录、列表、版本与历史按实际类型分别查询：`/v1/records/person_attribution` 或 `/v1/records/place_attribution`，遵循普通记录接口的授权和分页规则。不提供旧统一关系的查询别名。
  - **`create_place`**：请求体为 `name`（1–256 字符）与 `gps_ids`（非空、至多 100 个、无重复、UUIDv7）；归属 在一个受围栏的批次里新建地点，并把这些 GPS 点归属到它（沿用已有归属对象的 ID，移除旧参考，新版本带完整依赖字段），`expected_version` 须为空，受保护的归属拒绝。成功回执的元数据只含 `new_target_id`、`subject_ids`、`attribution_ids`；`new_target_id` 是单个 UUIDv7，两个数组各有 1–100 个唯一 UUIDv7、等长，且 `subject_ids` 与存储的 `gps_ids` 顺序一致；不透传名字、提示词或令牌。
  - **`reattribute_range`**：无法唯一选择所属域，返回 422，不广播、不排队。
  - 归属反馈信封中的 `integration` 保持 `pending_contract`；响应与状态投影使用 `attribution_result_query`。
- `dependency` 命令返回 422，不写入反馈；旧回执仍可查询，状态为 `blocked`。
- `status_scope` 固定为 `feedback_processing_not_external_execution`；外部执行状态走动作建议端点。

### 托管账号目录（可选）

`serve-multiuser` 的 `mode: "production"` 可显式设 `account_directory_file`。目录路径由部署方配置，父目录须受信、归 API UID 所有且为 `0700`，不得与数据卷、静态文件和其他配置重叠。首次目录只由宿主初始化；API 不自动创建账号目录。启用前须先安排既有账号身份迁移。外部认证只接受目录登录令牌，受保护的内部 Storage 和运维绑定不作外部登录。

- `GET /v1/me` 返回目录当前主体和角色，不证明个人运行空间就绪。还没有绑定个人运行空间时，个人接口返回 `503 personal_lane_unavailable`。
- 「设置 → 用户管理」使用管理员当前登录凭据访问 `/v1/settings/accounts`（查询、创建）及其 `/{subject}/role`、`/disable`、`/reenable`、`/remove` 子路由（修改须附当前修订号）。创建或恢复从未启动初始化且未绑定个人空间的主体时只回传一次登录凭据；旧 `/remove` 永久撤权但保留业务数据，不排清理任务。拒绝在网页认领预绑定的主体或代为恢复其访问凭据。
- **删除用户并清除在线数据**：受管部署完成可信宿主清理、相关写者及设备侧排空接线后，才在全部 API 进程统一设置 `EAR_API_ACCOUNT_PURGE=1`。管理员读取账号列表时可见 `purge_enabled: true`；静态预绑定户的 `purge_protected: true` 表示不接受在线清理。界面只对可清理户展示删除入口；管理员须再次输入完整标识。`POST /v1/settings/accounts/{subject}/purge` 仅接受同源管理员请求体 `{"expected_revision": 2, "confirm_subject": "member"}`（示例目标为 `member`）。校验最后一位启用的管理员和当前修订，立即撤销访问；HTTP 不操作数据库、卷或进程。新请求返回 `202` 与 `purge_state: pending`，不是删除完成；刷新列表核对。旧 `removed` 墓碑也可显式申请，绝不自动清理。`failed` 表示未完成，核对后可在当前修订重试；仅可信宿主验明本户在线数据和独占资源已清理后才是 `completed`。账号标识永久保留且不能复用。**备份不在在线删除内**，按独立保留和到期策略处理。
- 清理意图与进度在账号目录同级的私有旁路文件中持久化；删除流程不向旧版严格读取的账号 JSON 增加字段。受管个人 HTTP 请求持有按账号隔离的零字节访问锁，直到在途请求退出；同版本即使还未开启删除入口也会参与排空。若提交中断，不要把普通 `removed` 当成清理已受理：重新读取账号，必要时在新修订上再次确认。上线、回退与恢复须保留目录、标记、意图和生命周期锁的同代绑定；旧版 API 不参与个人请求的排空，不能在旧写者仍运行时启动清理或盲目重放。
- **全局模块策略**：管理员使用当前登录凭据访问 `/v1/settings/system/module-controls`。纯受管账号部署直接使用宿主配置的模块策略目录，不需要另设静态运维账号或先初始化管理员个人空间。管理员也可从录音页面或设置侧栏进入「录音处理参数」，修改转写、声纹、环境声的系统设备选择；保存参数不会替用户启用录音，也不证明运行中的任务已应用新值。
- **系统模型**：管理员访问 `/v1/settings/system/model`。纯受管账号模式返回 `{"mode":"account"}`，网页解释模型由各账号配置，并在个人网关可用时提供入口；这里不能写共享模型，也不会读取其他账号的配置。采用已绑定的共享直连网关时仍可修改其默认模型标识，待网关下次启动读取。两个系统入口均不开放原运维历史和凭据签发接口。

另设 `managed_runtime_directory` 和 `managed_runtime_resources_directory`，以及模块策略根和获准模型基址，才开启自主初始化。`GET /v1/settings/account-runtime` 返回当前账号的 `uninitialized`、`pending`、`ready` 或 `blocked`；同源 `POST {}` 持久提交初始化请求，待处理返回 `202`。请求不接受账号选择、凭据或运行配置。可信宿主完成验证后发布按户绑定，个人页面无需重新登录或重启 API。`ready` 指个人空间已完成初始化，不表示每个模块已启用、模型已配置或录音任务已经执行。见[宿主配置](../../../deploy/account-runtime/provision_handoff.md)。

既有静态户也从账号目录读取真实初始化状态，不因静态路由存在而直接返回 `ready`。它们的 `POST {}` 只读当前状态，不进入新户 provision 队列；受信离线迁移只有核验 [existing binding](../../../deploy/account-runtime/mapped_uid_handoff.md#existing-binding--admission-slice-synthetic-verification-only) 后才写入初始化完成事实。缺证保留 `uninitialized`，不影响既有静态个人路由，也不授予 runtime 执行权限。

#### 托管账号 Storage 的 Unix socket（可选）

仅正式模式且已配置托管运行目录时，可在 API 私有配置顶层设置 `managed_storage_socket_directory`。此目录是单独的只读绑定挂载，不能放在账号目录、运行资源、spool 或静态文件目录内，也不能含嵌套挂载。根目录和 socket 在 API 容器内须显示为 UID 0 所有，API 以非 root 用户运行。每个动态账号只连接 `<subject>.sock`；受保护的账号描述仍用原有 `http://127.0.0.1:<port>` Storage 地址。浏览器不提供路径，缺失或不安全的 socket 不回退到 TCP。既有静态账号和预览仍用原 HTTP 接线。

宿主在单独目录下发布 socket：只授予 API 映射 UID 对目录的遍历权和对 socket 的连接所需写权限，不授予目录修改权。仅挂载到 API，不把宿主的账号注册表、凭据、worker 数据或 Docker socket 放进此目录。[宿主转发原型](../../../deploy/account-runtime/storage_socket_bridge.py)只供合成验证，不是生产接线。生产接入前须将 socket 生命周期绑定到同一户 Storage 实例，并在实际镜像中验证权限拒绝、重启和只读挂载。

### MCP（Codex 与 Claude Code）

在仓库根目录启动客户端。仓库提供 Claude Code 的 `.mcp.json` 和 Codex 的 `.codex/config.toml`，使用同一启动命令，服务名都是 `ear`。Codex 需信任本项目，Claude Code 首次使用时按客户端提示启用。启动命令为 `uv run --frozen --package ear-api ear-mcp`。stdio 使用 stdout 传协议消息。

Codex 项目配置可使用：

```toml
[mcp_servers.ear]
command = "uv"
args = ["run", "--frozen", "--package", "ear-api", "ear-mcp"]
env_vars = ["EAR_API_URL", "EAR_API_TOKEN"]
```


按 §3.1–3.3 启动存储和API。在启动 MCP 客户端的环境中仅设置 `EAR_API_URL`（默认 `http://127.0.0.1:8086`）和 `EAR_API_TOKEN`（API普通用户绑定的调用方令牌）。MCP 不读取 `deploy/.env`，文件缺失也能启动；不要把整个 dotenv 导入 MCP。远程API使用 HTTPS。重连 MCP 后可用；尚未配置令牌时可发现工具，数据调用会提示缺少凭据。

| 工具 | 输入与返回 |
|---|---|
| `find_evidence` | UTC 半开区间、可选原话（原样子串）与条数（默认 5，最多 10）。返回带稳定 ID 的转写摘录、音频文件引用与相对秒数、局部说话人、声纹和可唯一确定的当前人物归属。无声纹或归属时相应字段为空。每次最多检查 100 条转写，空页也要检查 `next_cursor`，保持原查询条件续查。 |
| `find_person` | 按完整姓名查当前人物，返回 ID，支持游标。同名时让用户明确目标。 |
| `new_request_id` | 为一次新纠正分配 UUIDv7，调用方保存供重试。 |
| `correct_attribution` | 用户确认后，传声纹 ID、原人物 ID、新人物 ID 和请求 ID；同一操作重试复用全部参数。纠正对象是声纹，同一声纹可能对应多条转写。 |
| `feedback_status` | 用受理回执中的反馈 ID 查处理状态。归属的纠正显示 `attribution_result_query`；归属尚未写入结果时为 `pending`，存储未登记对应的可信回执类型时返回 503。 |

查询对应 API 的 `GET /v1/evidence` 和 `GET /v1/persons`，沿用调用方对存储的权限。录音位置依据预处理的 `audio_ref.file_ref`（相对 Octopus 数据根目录）；实际回听需要客户端能访问对应文件。读取工具查询已入库的数据；纠正由独立的反馈写工具受理。[只读优先 MCP 提案](../../../docs/proposals/mcp-interface.md)仍待采纳。

### 3.5 插件管理页

`/plugins/` 将令牌仅保存在页内存，管理请求限管理员。管理反馈受理后查结果确认生效；启用显示存储生命周期状态，在线状态始终为“未知”。凭据领取需手动确认且同一反馈只尝试一次；历史补处理范围无默认值，按 UTC 半开区间提交；恢复选择（补/跳）必须明确并带修订号；状态轮询有次数、并发和连续失败上限。CSP 为 `script-src 'self'; style-src 'self'`，仅加载同源资源。纯逻辑测试：在 `modules/core/api/` 下逐个指定文件运行 `node --test tests/ui/core.test.js tests/ui/page.test.js`（Node 24）。

### 3.6 外部动作：旧离线切片与可选的 action-v2（协议加 HTTP）

**默认不启用 action-v2**：状态仍可查询；执行推进与有确认的风险重试不接通（501）。

- `GET /v1/actions/{id}/execution` 读建议的当前状态与本地日志状态；`execution_enabled` 恒为 `false`。
- `POST /v1/actions/{id}/recovery` 的 `operation` 为 `verify`、`confirm_executed`、`retry`：只有 `verify` 且部署代码注入了可信适配器和日志时才会执行**只读查证**（从不调用 `execute`）。`retry` 不带 `acknowledge_duplicate_risk` 得到 409；其余情形一律 501（`extraction_execution_recovery_protocol_pending`）。
- `ear-api serve` 的 `verify` 返回 501；真实日历适配器及其执行宿主须单独接入。
- 离线切片内部：先写本地日志意图再调用适配器；结果未知或崩溃后只查证、不重发；日志必须保留，不可为恢复而清空。细节见[实现说明](ai-docs/implementation.md)。

**action-v2 协议（已集成，默认关闭）**：`ear_api.execution.ExecutionPump` 与活动提取侧的状态流转（[活动提取 README](../../applications/activity_notes/activity/README.md)）配套，两者之间使用局部 payload。HTTP 接线见下一段。

- 流程：通过 `POST /v1/feedback` 提交审核，等建议状态变为 `approved`；`prepare(suggestion_id, expected_version)` 冻结动作并暂存意图与 start 反馈；活动提取 的 consumer 把建议改为 `executing`；`pump` 观察到这个确切的版本、状态与回执后，先把意图持久化进私有 journal，再查证、至多执行一次适配器；适配器结果经反馈回 活动提取，`pump` 在确切的所有方状态下才把投递标为已应用。`unknown` 不自动重试、不换标识；`reconcile` 只查证，查不到也保持 `unknown`；`confirm_executed` 需 `acknowledge_executed=True`，来源记为用户、不接受外部标识；`retry` 需 `acknowledge_duplicate_risk=True` 并带两个版本号，沿用同一 `action_key`、attempt 加一，并重做一次所有方握手。
- 适配器必须由宿主显式注入，`client.module == "api"`，声明可靠的幂等，稳定命名，返回绑定同一 `action_key` 与哈希的类型化结果。由部署方提供真实适配器。返回值逐字段严格校验（对实例字段做 `ExternalResult.model_validate(…, strict=True)`）：非 `ExternalResult`、带额外字段、枚举或字段类型非法、键或哈希不符、`succeeded` 缺真实外部标识、借 `model_construct` 或 `model_copy(update=…)` 绕过校验得到的实例，以及任何异常，均归 `unknown`。执行仅限两种情况：明确的 `not_executed`；或带 `retry_acknowledged` 的规范化 `unknown`，且已通过新一轮确切的所有方握手。
- journal 是单所有者的私有 SQLite（0600，生命周期独占文件锁，`synchronous=EXTRA`）：存完整的待发 Command、稳定反馈身份与所有方确认；旧 JSON 行按原字节加载，更新按旧字节做 CAS；动作键、哈希、批准版本与适配器保持原值。恢复 `unknown` 或已 `executing` 的建议必须保留并使用原 journal。
- 与旧切片的关系：旧的 `ExecutionService` 拒绝 v2 的 journal 与建议状态，`ExecutionPump` 拒绝旧行，**不要把旧的 `process()` 接到外部 worker**。
- 单所有者，使用本地文件系统；HTTP 推进由显式、有界的调用驱动。外部副作用去重依赖适配器按 `action_key` 实现的幂等；`extraction_run` 的拒绝原因由调用方另查。

**action-v2 的 HTTP 接线（可选，默认关闭）**：启用须同时满足 `Settings.execution_action_v2=true`（默认 `false`）、已设 `execution_journal`（须预先准备私有绝对路径并跨重启保留）和宿主在代码里调用 `create_app(settings, adapter=<可信适配器>)`。缺一则推进类路径返回 501；`ear-api serve` 仅调用 `create_app(settings)`，因此返回 501。推进由操作者或客户端显式发起，另行运行真实的活动提取 consumer 推进状态。

| 路由 | 作用 |
|---|---|
| `GET /v1/actions/{id}/execution` | 只读：不查证、不写反馈、不推进；返回 `expected_version`、`expected_revision`、所有方建议状态、本地执行状态、反馈投递状态与可用的恢复操作；不披露动作正文、键、哈希或外部标识 |
| `POST /v1/actions/{id}/prepare` | 体 `{expected_version}`；只冻结意图并提交 start 反馈；拒绝未审核、过期或已开始的建议；不查证、不执行；202 |
| `POST /v1/actions/{id}/pump` | 体 `{expected_version, expected_revision}`；在同一把 journal 锁内核对两个版本后推进**一个**有界回合（所有方握手、持久意图、至多一次适配器调用）；202 |
| `POST /v1/actions/{id}/recovery` | 体带两个版本号和 `operation`：`verify`/`reconcile`（只查证，查不到也不自动重试）、`confirm_executed`（须 `acknowledge_executed=true`）、`retry`（须 `acknowledge_duplicate_risk=true`，同一 `action_key`、attempt 加一，再做一次所有方握手）；202 |

- **审核**：通过 `POST /v1/feedback` 提交 `review_suggestion`，等所有方确认相应状态后再 `prepare`、`pump` 或 `recovery`。恢复前须先让待处理反馈由活动提取应用，再显式调用 `pump` 同步。
- **请求边界**：沿用既有的有界严格 JSON 解码（大小、时间、深度、成员数限制，拒绝重复键与重复查询参数）、严格整数与布尔、按操作封闭的模型；不接受请求里的 URL、provider、键、动作、结果、回执或外部标识；不公开 `action_result`。
- **授权**：每个合法请求都用本次绑定的凭据重新向存储认证，并复核对建议的当前读权限。建议不存在或缺读授权均返回 404 `not_found`；令牌无效或已撤销返回 401。查证期间被撤权，核心在查证后重新读取。
- **并发**：并行 pump 只有一个推进，其余返回版本冲突。任一版本不符返回 409；重新提交前须重读并复核当前状态。
- **验证口径**：合成适配器；真实存储/API 回环 HTTP、临时 PostgreSQL/NATS 及真实活动提取 consumer，见[实现与测试](ai-docs/implementation.md#验证)。真实日历、provider 和模型须另行验收。适配器须实现可靠幂等并设置有限的 I/O 超时；已开始的适配器调用靠自身超时收束。

### 3.7 经 SSH 向可信操作者转发（可选）

仅当远端 API 已在远端回环监听且操作者获准使用时，可保持以下隧道打开：

```bash
ssh -N -L 127.0.0.1:18186:127.0.0.1:8086 "${EAR_API_SSH_HOST:?设置目标 SSH 主机}"
```

浏览 `http://127.0.0.1:18186/workspace/`；按目标实例调整两端端口。`public_origin` 须匹配浏览器实际使用的来源，免登录模式还要求 Host 精确匹配。将本地端口绑定回环，仅向获准操作者开放，并沿用目标实例的绑定和授权。事先核对目标监听；主机重启后重新建立并检查隧道。

## 4. 验证

测试入口、门控命令和覆盖范围见[实现与测试](ai-docs/implementation.md#验证)。在目标实例核对绑定、授权、回环隔离和上传路径。

## 桌面 AI 对话接收

`POST /v1/desktop-dialogues` 每次写入一条消息。默认关闭。单账号实例或生产多账号的静态账号配置可以开启。动态账号描述文件不接受额外上传凭据。

1. 在账号独立的 Storage 注册 `desktop_dialogue` 来源，签发专用非管理员身份，按 `EAR_SOURCE_EVIDENCE_PRINCIPALS` 的现有格式登记渠道和 principal UUID。不要复用 API 或其他账号的令牌。
2. 在受保护的 API 配置中设置 `public_origin`、`dialogue_upload_owner`（普通用户的 subject）和 `dialogue_upload_storage_token`（上述渠道的 Storage 令牌）。有该配置的账号可在 `GET /v1/session` 返回中看到 `desktop_dialogues`。公共多账号会话不展示此能力。
3. 桌面主进程通过 HTTPS 携带登录 Bearer 和同源 Origin，发送 `application/json`。请求体遵守 `EvidenceSubmission`。`source_id` 为 `codex:`、`claude:` 或 `json:` 加 64 位小写十六进制摘要，修订号为 1，起止时间为同一个 UTC 时间点。`kind` 使用 `text` 表示提问、`context` 表示回复。每条最多 64,000 个字符，整个请求体最多 400,000 字节。
4. API 核对账号后使用固定渠道向 Storage 写入。201 `written` 和 200 `deduplicated` 均返回记录 ID。409 表示同一修订发生冲突。回执只表示原始证据已入库。

若要生成笔记和待办，需要通用提取任务启用 `source_evidence` 并具备读取权限和适用规则。助手上下文无法单独支撑活动。默认活动时长门槛为 10 分钟，按被引用的有效证据跨度计算。短对话即使写入成功也可能没有对应活动。

使用 `python -m pytest modules/core/api/tests/test_desktop_dialogues.py` 验证权限、来源、长度限制、多账号隔离、冲突和回执。
