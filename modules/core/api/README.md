---
audience: human
doc-type: reference
based-on: 重构基线 10f8d0d 的 modules/core/api、测试与部署接线；设计 v1.2、信号补充、插件 MVP 与渠道扩展设计
---

# 客户端与 API

用户与管理员的服务端入口：经存储读取数据；接收用户及插件管理反馈；提供 Ear Web 宿主和轻量插件管理页。API不做推断，也不代归属与活动提取改业务数据或代存储改插件权限。

- **使用与运维**：[配置与命令](#3-实际用法)、[Web 入口](#ear-web-入口)、[MCP](#mcpcodex-与-claude-code)；手机兼容收件见[手机客户端协议](../../../docs/modules/phone-client-protocol.md)，不要与API的网页上传 API 混用。
- **设计与验收**：[反馈](../../../docs/design/design-v1.2.md#5-写入权限与反馈mvp)、[外部动作](../../../docs/design/design-v1.2.md#76-外部动作建议与未知结果mvp)、[动态插件](../../../docs/design/plugins-mvp.md)、[Web 宿主与应用](../../../docs/design/channel-extensions.md#web-宿主与应用)、[API工作分解](../../../docs/design/work-breakdown-v1.2.md)。
- **开发**：[实现、测试与故障排查](ai-docs/implementation.md)、[存储与身份](../storage/ai-docs/deployment.md)、[模型网关](../llm_gateway/README.md)。正文描述服务端重构后的代码能力，不证明任一实例已部署或完成生产验收。

## 原生录音上传（默认关闭）

在受保护的 API JSON 配置中显式设置 `recording_intake_root`（绝对路径）和 `public_origin`。
只有一个绑定且其角色为 `user` 时可省略 `recording_intake_owner`；有多个绑定时必须设置为
唯一获准的普通用户 `subject`，管理员令牌不能代用。API每次提交和查状态均复核该绑定在存储的当前身份。
已显式启用的回环 `test_no_auth` 沿用业务端点的固定普通用户绑定，不改用管理员身份；不要将免登录实例对外暴露。

将这个私有本地 spool 配给同一用户的接收端和处理 worker。目录必须由运行 API/worker 的同一 UID 拥有，
权限 `0700`，不可位于静态文件目录中；仅记录根目录最后一层可由 spool 创建，部署负责提供父目录和持久卷。
容器内 API 的 UID 为 `10001`。该配置授权所有者按 ID 查询本 spool 的音频处理状态（包括通过[手机兼容收件](../ingest/README.md)进入的音频）；
不得用同一个 spool 隔离不同用户，一旦已有录音也不要把同一 spool 改配给另一主体。
worker 另行运行；本功能不监视目录、不调用旧 Ear，也不直接向存储写原始数据。

- 手动上传：从结果页的「上传录音」进入 `/recording-upload/`，选择 WAV/M4A，填写实际录音开始日期、时间和当时的 UTC 偏移；不从文件名、修改时间或当前时间猜测。也可输入已有任务编号查看状态。
- 自动/兼容上传：`POST /v1/recording-uploads`，请求体是 WAV/M4A 原始字节（不是 multipart 或 JSON）。`Content-Type` 使用 `audio/wav` 或 `audio/mp4`（兼容常见 WAV/M4A 别名）；`X-Recording-Started-At` 必须是有明确偏移的 RFC 3339 时间，例如 `2026-11-20T18:01:02-07:00`。客户端用部署的 `public_origin` 作为 `Origin`，请求 Host 必须匹配；令牌只能通过 `Authorization: Bearer …` 传入，不接受 URL 参数或服务器路径。代理需保留 Host/Origin；跨源请求不受理，不提供 CORS。
- 上传的独立限额是 `recording_upload_max_bytes`（默认/最大 512 MiB）和 `recording_upload_timeout`（默认 300 秒，最大 1800 秒，为接收请求体的总时限）。同一 API 进程一次只收一个上传（忙时 429）。上传先在私有 spool 卷匿名暂存，不占用容器 `/tmp`；入队复制期间同卷须能容纳两份上传大小（另加已有数据及元数据）。其他 API 仍按 `max_body_bytes` 和 `body_timeout` 的普通规则。
- `408` 表示请求体接收超时；`507` 表示私有暂存空间或配额不足。若浏览器等不到回执，收件结果未确认；两个网页都不会自动重传，应先核对已有记录。
- 新文件持久入队返回 `202` 和 `{id, state, duplicate}`；相同字节、相同开始时间的重复提交返回 `200` 和同一 ID；同字节不同开始时间返回 `409`，不会修改原任务。若没有收到回执，先核对列表或已有编号；必要时用同样的字节和时间取回原回执。
- `GET /v1/recording-uploads/{id}` 用相同所有者鉴权，返回 `{id, state, attempts, error}`，不返回路径、文件或转写正文。`queued`/`processing`/`committing` 不是完成，`succeeded` 是确认入库，`failed` 是失败，`blocked` 表示入库结果未知且不会自动重试；请联系部署者核对，不要重新上传。录音列表的 `processing` 表示上传策略已启用且工作进程有实时就绪租约，不等于某项任务正在处理或已入库。`GET /v1/session` 仅在启用时公开 `recording_upload: true`，不披露绑定或 spool。

源码接口和 worker 的故障恢复边界见[原生录音接入说明](../../preprocessing/adapters/ai-docs/recording-intake.md)。

## 网页大模型设置（显式部署启用）

在 Ear Web 设置中选「大模型调用」（`/results/?view=settings&item=model-gateway`；`/model-settings/` 仍可进入设置）；配置 `model_settings_file` 后，管理员可查看、修改保存的模型 ID。默认使用管理员 Bearer；测试免登录模式默认不启用 `GET/PUT /v1/settings/model`。仅在显式回环管理员模式额外开启 `test_no_auth_model_settings: true` 时，网页才自动连入这两个端点，无需 Bearer。两种模式都复核存储当前管理权限；免登录写请求仍要求匹配配置的同源 Origin。更新按修订号比较并原子写入；旧修订返回409，需要重新读取。保存不发起模型请求；由操作者重启模型网关后读取新值，页面不把保存值当作正在运行的配置。此接口固定上游，网页不编辑地址或 API key。配置和验证边界见[模型网关部署说明](../llm_gateway/README.md#直连-new-api可选)。

## 模块设置（受保护的管理 API，可选）

模块设置是API管理的本地配置，不是存储的插件登记、存储权限或凭据发放流程；不启动、安装或重启模块。
现有 `/v1/settings/model` 和模型配置不变。此切片无独立 Web 页面。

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
| `PUT /v1/settings/modules/{module_id}` | JSON `{expected_revision, values}`，`values` 必须提供全部声明的键；成功返回同一详情，不改变 `effective`；未知模块返回 404，旧修订返回 409，类型/边界错误返回 422 |

修订从 1 开始；内容变更才递增。同修订且内容不变时重发为无操作；旧修订即使内容相同也会被拒绝。
`effective_revision` 追踪最后一次确认应用的版本，不代表进程在线，也不保证重启后模块已重新应用配置。
`restart_required` 表示至少一个 `apply: restart` 字段与上次确认的值不同，或尚无确认。

### 可信宿主与适配器接线

宿主根据受保护的部署配置，使用同一路径创建 `ear_api.module_settings.ModuleSettingsStore(path)`。
只把 `store.bind(module_id)` 得到的 `ModuleSettingsBinding` 交给对应适配器；标准内置 ID 是
`legacy_ear`、`uploaded_recording`、`librechat`。宿主从固定的部署接线选 ID，不从请求参数、模块声明、
Storage 的 `adapter` 身份或其他调用方自报的值推断。适配器接口不存在 `module_id` 参数；不要把整个
store、文件路径或管理员凭据交给模块。这个接口面向受信任 Python 代码，不是对同进程代码或同 UID
用户的沙箱。未配置文件时宿主不接线；API 服务不会自动注册这些内置适配器。

```python
# Host wiring: choose the fixed ID before invoking the adapter wrapper.
binding = store.bind("legacy_ear")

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
凭据或带凭据的 URL。模块要解析引用时，只在自己已有的凭据作用域内查找宿主允许的环境变量名；不要
把任意 `env:` 引用当作权限或把解析结果回传。注册相同声明可重试；改变已登记声明返回 409，不隐式迁移。

运行中用 `binding.read()` 取自己命名空间的当前快照。仅在**完整应用该修订**后调用
`binding.acknowledge(revision)`；若变化涉及重启字段，则保留旧的有效配置，等操作者明确重启、成功应用后
才传 `restarted=True`。模块不可提交替换值。应用失败不确认；确认时遇到 409 表示修订已过时或仍需重启，
先重读再协调，不能把新版本当作已应用。此切片只跟踪整份快照，不支持部分确认、自动轮询或进程控制。

## 本地测试免登录

`test_no_auth` 是严格布尔配置，默认 `false`，原有 Bearer 验证默认不变。
开启后，API忽略调用者 Authorization；绑定选择只来自受保护部署配置与端点固定映射。
`test_no_auth_role` 仅允许 `user` / `admin`，默认 `user`；`admin` 仅在 `test_no_auth=true` 时有效。
在免登录配置中，绑定的客户端 `token` 可以省略；`storage_token` 仍必需。正常认证仍要求每个绑定提供客户端令牌。能进入免登录实例的本地进程或 SSH 隧道使用者可使用开放的管理和业务接口；保持回环隔离，不转发给 LAN 或公网。
普通用户模式仍要求唯一user绑定且所有请求使用它，管理端点仍403。管理员测试模式必须
**恰好一个user绑定和一个admin绑定**，缺失或歧义拒绝启动；按本轮用户明确授权暴露两项预配置能力：

| 端点 | 管理员测试模式使用的现有绑定 |
|---|---|
| `/v1/me` | 配置的admin会话，向存储复核身份；不代表业务权限已归给管理员 |
| `/v1/plugins`、所有`/v1/management/*` | 可信admin（存储仍复核管理权限） |
| 所有业务路由（列表/详情/历史/检索/反馈/预览/动作） | 唯一普通user，仍受其当前类型授权约束 |

这是仅限localhost测试服务的显式端点映射，不是身份冒充、grant合并或403后的fallback。
所选绑定失败即失败，不尝试另一绑定；不能从请求头/参数选择绑定，不创建身份、不改存储授权。
业务反馈的主体、来源与幂等键使用实际普通绑定；管理操作由实际管理员凭据接受存储审计。
默认认证模式按Bearer绑定原样处理，不做双映射。

- 必须设置明确的回环 `public_origin`（127.0.0.1、localhost 或 ::1），不接受公网/LAN地址。
  实际监听/转发也必须保持回环或隔离内网；配置校验不替代部署网络隔离。
- 请求 Host 须与该 origin 的主机和端口一致，拒绝 DNS 重绑定主机；仅健康检查额外允许
  容器回环 `127.0.0.1:8086`。带 Origin 的请求仍须完全同源；跨站/同站非同源的
  Sec-Fetch-Site 被拒绝。所有非 GET/HEAD/OPTIONS 请求都须携带匹配的 Origin，命令行写请求亦然。
- `GET /v1/session` 公开返回 `test_no_auth` 布尔值和显式开启的可选能力，不返回凭据、绑定或角色。
  `/workspace/`、`/plugins/` 和 Ear Web 自动连接后，根据重新验证的 `/v1/me` 显示角色；无令牌输入或登录提示。
  普通用户不发管理请求；管理员自动读取插件目录/管理结果，管理操作仍需手动提交及既有确认。
- 免登录**不是只读 scope**：选定绑定原有的业务或管理写入口也不要求浏览器令牌。
  能访问回环端口的本地程序可在带正确 Origin 后提交获权操作；不要通过公网/LAN代理暴露。
  工作台本身仍只发 GET；开启管理员免登录不构成自动登记、启停、撤权或执行动作的授权。
- 内部身份、当前类型授权、管理员权限和撤权检查不变；管理员并未获得业务类型读取权。
  工作台业务请求明确使用既有普通绑定，管理请求使用既有可信管理员；界面显示
  “管理请求使用管理员，业务数据使用普通用户”，不展示内部凭据。
  所选内部凭据失效时失败关闭并提示部署方检查，而非换身份或索要浏览器令牌。
- 测试结束设回 `test_no_auth=false` 时，也须将 `test_no_auth_role` 恢复为 `user` 或删除该字段；
  默认认证重新生效，已配置的管理员绑定仍须使用其独立 API 令牌。

### 可选 LibreChat 证据

`chat_evidence_read` 是独立的严格布尔开关，默认关闭。显式开启后，`GET /v1/source-evidence/{id}` 按 UUIDv7 读取一条聊天记录；此端点不提供列表或搜索。返回 `id`、`kind`、UTC `start`/`end`、最多 20,000 字符的 `text`（会话标题或已存文本），不返回原始记录、文件引用或字节，也不开放通用记录路由。响应不缓存。服务端不把“被活动引用”当作授权；每次读取仍由存储复核当前类型权限。

默认需要 Bearer。若同时显式开启 `test_no_auth`，沿用现有回环和 Host/Origin/Sec-Fetch-Site 约束，使用固定普通用户绑定，即使会话角色是管理员也不回退或合并授权。能访问该回环实例的本地进程或转发客户端可按 ID 读取该普通绑定有权读的数据；真实聊天数据应保留 Bearer。`/v1/session` 仅在显式开启时返回 `chat_evidence_read: true`。只读来源时间线通过下面独立的有界列表端点读取聊天事件。另有独立的 `source_evidence_read`（默认关闭），允许同一路由按 ID 读取已获授权的 `source_evidence`，额外返回渠道和修订号；它不启用聊天时间线。

## Ear Web 入口

| URL | 用途 |
|---|---|
| `/`、`/results/` | `/` 跳转到 Ear Web；由清单确定首页，没有首页应用则显示通用首页 |
| `/results/?view=module&item=activity-notes` | 活动与笔记 |
| `/results/?view=module&item=sequential-records` | 时序记录；旧 `?view=timeline` 不再是业务入口 |
| `/results/?view=module&item=recording`、`/recording-upload/` | 已配置录音收件时，进入预处理视图或独立兼容页 |
| `/results/?view=module&item=location` | 已配置位置收件时，进入位置信息预处理 |
| `/results/?view=settings`、`/settings/`、`/model-settings/`、`/modules/` | 设置；后两者分别是模型设置兼容入口与预处理管理入口（`/modules/` 须配置模块中心） |
| `/workspace/`、`/plugins/` | 独立的只读高级工作台、插件管理页 |

页面 URL 保留末尾斜杠。静态页面公开不等于业务 API 免鉴权；页面仍按业务绑定访问，默认使用 Bearer。

### 只读活动与笔记

「活动与笔记」是默认安装清单中的首页应用。按浏览器本地日期和开始时间查看活动、Markdown 笔记；周一至周日，默认选今天。笔记按活动 ID 关联并按需读取。旧活动和版本深链接可用于追溯，历史活动不混用当前笔记。侧栏「高级查看」进入 `/workspace/`。

日时间轴按活动排列，不按时长等比例拉伸。日期卡蓝轨表示全部可读时间线事件的分布，包含录音、转写、已启用的 LibreChat 会话、消息和附件；红轨表示当前可读活动的覆盖。两轨按浏览器自然日各自切成 5 分钟格，跨日分别裁切，夏令时使用实际日长。只要时段内有事件就点亮，瞬时消息也可见；蓝轨不是录音时长，且不随阅读区筛选改变。空白不等于处理失败，权限不全与读取故障分别标记。

卡片用单次 `GET /v1/week-coverage` 获取七天两轨；Storage 在重新核对原授权后，只返回占用格，不传送正文，未选日期不预拉活动列表。`/v1/recording-intervals` 保留独立的录音时间区间兼容读取。默认按原始事件时间计算；显式启用下述有效时间投影时，录音和转写才使用校正时界。两轨都不反映提取进度。

「活动与笔记」阅读视图只发送同源 GET，不写反馈、不修改记录、不触发处理，也不加载笔记里的外部资源。普通认证模式令牌只在当前页内存中保留；显式本地免登录沿用原有绑定。**阅读视图不改变其他视图或管理端点的权限**，部署仍应保持原有回环隔离。

### 内置预处理视图

Ear Web 是基础设施，提供导航、设置、明暗主题、侧栏和主区，不在「应用管理」中登记或启停。位置信息预处理和录音预处理各自维护 Web 视图，直接提供侧栏和主区内容（近期收件、上传和详情），而不是交给宿主解释一套跨端视图描述。旧录音入口仍独立可用，并共用录音模块的上传校验、状态和结果渲染。未来客户端可按需提供自己的适配；没有适配的模块不显示入口。

模块 Web 视图随自己的安装包提供；挂载和设置入口见下文。

- **位置**：`/results/?view=module&item=location`。只收手动选取的 UTF-8 JSON 文件，结构为 `{"points":[{"sampled_at":"2026-11-28T09:30:00-07:00","latitude":0,"longitude":0}]}`。每批 1–128 点且不超过 64 KiB；时间必须带明确时区，纬度 `[-90,90]`，经度 `[-180,180]`。预览不写入，确认后才接收；同一时刻和坐标的点幂等去重，同一批重新排序不会变成新回执。允许明确选择以前采集的点；不扫描目录、不接旧手机队列、不主动重跑既有活动。可选配置为 `location_upload_owner`（指定普通用户 `subject`）、独立的 `location_upload_storage_token`（存储的专用收件身份）及 `public_origin`。API：`POST /v1/location-uploads/preview` 预览、`POST /v1/location-uploads` 确认（须带 `X-Location-Upload-Confirm: true`）、`GET /v1/location-uploads` 与 `GET /v1/location-uploads/{id}` 查看回执。已接收表示收件，不代表地点归属完成；由既有唯一归属写者处理新入库点。关闭位置收件不影响录音、其它 GPS 来源及已入库归属，也不删除回执。
- **录音**：`/results/?view=module&item=recording`，保留 `/recording-upload/`。只收录音和必要采集元数据，无 GPS。列表与结果由同一个普通所有者绑定读取；只有已确认入库的录音才展示转写、当前说话人标签与环境音。上传开关不启动正式识别 worker；没有可验证的处理状态时，本版报告仅收件，不冒充正在转写。

录音结果由 `GET /v1/recording-uploads/{id}/result` 返回：未确认发布为 404；`part=transcript` 或 `part=ambient` 可跟随相应 `next_cursor`。人物取同一授权快照内的当前归属，未知时保留局部说话人标识；不返回文件路径、向量或 GPS。

录音和位置均使用普通所有者绑定并复核当前权限；启用时请求的 Host 须匹配 `public_origin`，提交和位置预览须带同源 `Origin`。回环免登录实例不得公开端口；这两个入口不扩大通用写 API。位置的写入只经存储的专用 GPS 收件能力；启停新输入不重置归属订阅。

### 模块目录与设置导航

API 启动时读取可信安装包各自的 `manifest.json`；四个业务视图的源码和清单在应用或预处理模块的 `web/`；发布时装入 API 包的 `web_modules/`。仅提供登记信息的清单仍可位于 `ear_api/installed_modules/<module_id>/`。增删包后重新启动 API 即可刷新目录，不需要修改 Web 宿主的模块名单。`GET /v1/web-views` 提供已配置的业务视图元信息，不暴露进程状态、配置或凭据。业务入口可声明 `frontend.view_id` 和按加载顺序列出的同包 JS/CSS；唯一声明 `frontend.home: true` 的视图成为默认页，否则显示通用首页。宿主只通过 `/results/module-assets/{module_id}/{filename}` 取得已声明的资源；不把外部地址或动态插件登记当作可执行前端。这样的模块包和宿主是同一信任边界，不是第三方脚本沙箱。

「核心」中的预处理和应用管理共用 `/v1/module-center`，无实际运行控制接线的安装项不显示开关。只有模块同时声明非空 `config` 和有效的同包 `frontend.settings` 资源时才出现其独立设置入口；清单中的字段、默认值及凭据引用不发给浏览器。设置适配器不因此取得配置读写能力，实际配置接口须另行接通并保留自己的权限校验。空设置组不显示。`/modules/` 进入预处理模块管理。

显式配置 `module_center_directory` 才开放管理，要求回环免登录管理员模式、启用静态页和专用 Unix socket/状态目录（API 只读挂载）。`GET /v1/module-center` 合并安装信息和宿主状态；`PUT /v1/module-center/{module_id}` 以 `{enabled, expected_revision}` 提交变更，仍须同源。该本地控制面依赖回环管理员端点和专用宿主代理，不等于存储的动态插件权限。

- 固定的接线范围是 LibreChat（`librechat`）、旧 Ear 手动导入（`legacy_ear`）和已配置的录音/位置收件（`recording_upload`、`location_upload`）。位置项还须宿主提供对应状态。待生效、实际运行和已保存启用开关不是一回事。
- **没有 `results` 总开关。** 旧宿主返回的该状态只作升级兼容读取，不显示、不接受启停。两个应用独立由安装清单挂载，无独立生命周期接线就不显示开关；Ear Web 宿主不是可启停应用。
- 旧 Ear 开关只控制受管手动入口，不启动识别或补历史。关闭录音或位置收件只拒绝新提交，不删除现有回执或重置归属订阅；已配置的 `/recording-upload/` 仍可用于看旧回执。模板见 [宿主代理模板](../../../deploy/systemd/ear-module-broker.service)；只有宿主代理可控制固定的 LibreChat 服务，不给 API 挂 Docker socket 或 systemd 总线。

### 时序记录应用

「时序记录」不等待活动提取。以浏览器本地时间合并录音、转写及已启用的 LibreChat 会话、消息、附件。旧 Ear 筛选以登记来源和明确的录音引用为准；来源不明的条目只在「全部来源」出现。LibreChat 只读已归档记录，不在线查询或下载附件。

`GET /v1/source-timeline` 每页只投影一个固定事件类型，窗口最长 26 小时、每页最多 16 项；已有 Storage 类型授权每次重新核对。返回时间、类型、来源、短标题和有限文本摘录，不返回文件路径、附件原件、声纹、推理或工具调用。按流分页归并；滚动接近底部自动加载下一批，首批内容不满视口或过滤出空页时自动继续。权限不足与确实为空分别提示，读取失败才提供重试。实时归档过程中分页不保证快照一致性。已归档的 LibreChat 消息保留正文文本，但不保证保留源页面的排版、结构或可用的 Markdown 格式标志。时间线统一将用户和助手的消息摘录按安全 Markdown 渲染；不执行 HTML、不加载远程图片、不改变原始记录或摘录长度。其它事件仍按文字显示。

#### 有效时间投影（实验性，仅宿主显式注入）

默认和常规命令行仍使用原始事件时间。可信宿主可在 `create_app` 中显式传入 `time_projection`，使只读来源时间线、录音区间和周覆盖使用同一录音/转写显示时间。原始记录接口、短语搜索、活动、笔记和 worker 不受影响；启用需要匹配的 Storage 周覆盖支持，不读取正文作为回退。适用范围与未采纳的跨模块语义见[有效时间提案](../../../docs/proposals/effective-time-projection.md)。

### 结果页公式排版

时间线的 LibreChat 消息、活动概述和笔记正文支持 `$...$`、`\(...\)` 行内公式，以及 `$$...$$`、`\[...\]` 独立公式。代码块、行内代码不解析；不支持、超限或不完整的公式保留原文。浏览器用本地 KaTeX 0.19.1（MIT）生成 MathML，不访问 CDN、不放宽 CSP、不加载公式中的链接或图片。`/workspace/` 不启用此扩展。

本地资产 `src/ear_api/static/katex.min.js` 来自 npm `katex@0.19.1` 的 `dist/katex.min.js`；SHA-256 `fa140498b8cfc8302cbe5e7cb1bdbc1f952bc38b3fa258ede09e73edbf9a74bc`。同目录保留 npm 原始 `LICENSE`（`KaTeX-LICENSE.txt`），页面以 SRI 固定脚本内容。

### 工作台每个页面做什么

| 页面 | 当前实际功能与边界 |
|---|---|
| 概览 | 检查API→存储连通和17类数据的可读性、最早一条入口；不是全库总数或所有worker的健康报告。 |
| 证据时间线 | 按时间范围查看活动和不同原始证据流，分页与短语检索；搜索窗口最多24小时，有界扫描/截断会提示。 |
| 活动 | 查看划分结果、描述、关联证据、产物、动作建议及规则选择；不触发提取、不编辑活动。 |
| 产物 | 安全展示Markdown正文、关联记录、版本历史和差异；不生成、不编辑，不加载正文里的外部图片/链接。 |
| 人物 | 查看已归属人物（含未命名人物）、参考声纹、关联归属及版本历史；不改名、不纠正归属。 |
| 地点 | 查看参考GPS、已有逆地理编码地址与相对位置示意；无地图底图，不调用外部地图/地理编码。 |
| 规则 | 查看自然语言适用范围、提取指令、可选动作及历史版本；不编辑规则或重算历史。 |
| 动作建议 | 查看日历/提醒建议、状态和只读执行状态；不审核、不执行、不重试。 |
| 追溯 | 按类型和ID查看记录、历史、差异、引用及反馈状态；不冒充真实依赖图，公共API尚未暴露完整依赖/新鲜度。 |
| 插件管理（独立页） | 原有管理员可登记、授权、启停、管理凭据和历史任务；普通测试身份无此权限；显式管理员测试身份可进入，操作须手动确认。不是插件市场或进程控制台。 |

## 2. 已知边界

- **反馈**：活动提取的命令和归属的六类回执查询已接线；按范围重新归属仍不支持。依赖分析的 `reevaluate_related` 在API仅记录为 `pending_contract`，不把受理当作消费或完成。
- **外部动作**：action-v2 由可信宿主选择性接线，默认和命令行都不执行；仓库不带真实日历/提醒事项适配器或自动执行 worker。见[外部动作](#36-外部动作旧离线切片与可选的-action-v2协议加-http)。
- **管理**：管理反馈由存储异步处理。安装目录、模块中心的本地启停和存储的动态插件授权是不同机制，不提供插件市场或通用进程控制。

## 3. 实际用法

### 3.1 前置条件

- 存储 服务在线，并已为本服务签发 `api` 模块的凭据：普通用户绑定用普通 `api` 凭据；管理员绑定必须是存储里带可信管理员角色的 `api` 凭据。凭据怎么签发、怎么授权，见[存储部署指南](../storage/ai-docs/deployment.md)。API 不创建身份、不迁移数据库、不读 `.env`。
- 每个绑定都需要 43 位 `storage_token`（API 调用存储使用）；正常认证还需要 43 位客户端 API `token`（仅在 `test_no_auth` 模式可省略）。生成方式：`python3 -c "import secrets; print(secrets.token_urlsafe(32))"`。所有令牌必须两两不同。

### 3.2 配置文件

JSON 文件，必须是当前用户拥有的普通文件、权限不含 group/other（如 0600）、单链接、不超过 64 KiB、不是符号链接、不含重复键；否则启动失败：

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
- `chat_evidence_read`（严格布尔，默认 `false`）：允许结果页通过现有类型授权读取已归档的 LibreChat 事件摘录、并计入周覆盖。此开关不注册类型、不授予权限；没有启用的导入端时无需开启。
- `execution_journal`：外部动作的私有恢复日志路径；不设则外部动作状态显示 `disabled`。
- `execution_action_v2`（严格布尔，默认 `false`）：只有同时设了 `execution_journal`、且宿主在代码里把可信适配器传给 `create_app(settings, adapter=…)` 才启用 action-v2 的 HTTP；配置文件里写 `true` 并不会让 `ear-api serve` 获得适配器，推进类路径仍是 501。见第 3.6 节。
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
| `GET /v1/evidence/search` | 任一绑定 | 有界字面证据查询：`start`、`end`、`q`、`limit`、`cursor`；UTC Z非空≤24h，q长1–256，limit默认10且1–10；当前授权、live_best_effort与截断可见；不是硬deadline或完整搜索保证 |
| `GET /v1/evidence`、`GET /v1/persons` | 任一绑定 | 转写证据与人物精确查名，供 [MCP](#mcpcodex-与-claude-code) 使用，与 `/v1/evidence/search` 分开 |
| `GET /v1/timeline` | 任一绑定 | 等同 activity 列表 |
| `GET /v1/week-coverage` | 任一绑定，存储逐类型复核 | `days` 为 1–7 个逗号分隔的 `start/end`（UTC Z 整秒），每段最长 26 小时、总范围最长 8 天；仅返回覆盖格和授权可用性 |
| `GET /v1/source-timeline` | 任一绑定，存储逐类型复核 | `start`、`end`、`kind`，可带 `source`、`limit`、`cursor`；单类型有界摘录 |
| `GET /v1/recording-intervals` | 任一绑定，须有 `audio_ref` 读权限 | `start`、`end`（最长 48 小时）、`limit`、`cursor`；只返回录音区间 |
| `GET /v1/records/{type}/{id}`（可加 `?version=`） | 任一绑定 | 单条 |
| `GET /v1/records/{type}/{id}/history` | 任一绑定 | 版本历史（`after_version`、`limit`） |
| `POST /v1/feedback` | 任一绑定 | 提交反馈，见下 |
| `GET /v1/feedback/{id}/status` | 任一绑定 | 反馈处理状态 |
| `POST /v1/previews/reextract`、`GET /v1/previews/person/{id}` | 任一绑定 | 只读预览，不写任何数据 |
| `GET /v1/actions/{suggestion_id}/execution`、`POST .../recovery` | 任一绑定（读权限由存储判定） | 外部动作状态与恢复操作；默认走旧切片，启用 action-v2 后的行为见第 3.6 节 |
| `POST /v1/actions/{suggestion_id}/prepare`、`POST .../pump`（可选action-v2） | 任一绑定（读权限由存储判定） | 只在 action-v2 已启用时可用，否则（含命令行服务）501；见第 3.6 节 |
| `GET /v1/plugins` | 仅 admin | 插件目录（存储只读元数据；`online` 恒为 `null`，不是“在线”） |
| `POST /v1/management/requests` | 仅 admin | 提交管理反馈，返回 202 与 `feedback_id`、`result_id`（已受理 ≠ 已生效）；请求体由存储的 `ManagementInput` 校验 |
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
- `module` 为 `attribution` 或 `dependency` 时，只接受 `correct_attribution`、`confirm_attribution`、`add_reference`、`remove_reference`、`rename`、`create_place`、`reattribute_range`（属 attribution）和 `reevaluate_related`（属 dependency）。
  - **`attribution` 命令**：受理时返回 `integration: "attribution_result_query"`，业务状态恒为 `pending`；它只表示 API 有结果投影能力，**不表示 归属 的 worker 在线**。状态查询读 归属 写的 `attribution_feedback_result`（可信 core 单写类型）：没有回执仍是 `pending`；受理（`MarkProcessed`、原始反馈被领取）不等于成功；成功或拒绝来自该回执，拒绝只回显白名单内的错误码，其余统一为 `attribution_rejected`；回执畸形或有歧义返回 503，未登记该类型返回 503、没有该类型的读授权返回 403（旧登记表上的受理与重放仍可用）。API 不自授权，不改部署。
  - **`create_place`**：请求体为 `name`（1–256 字符）与 `gps_ids`（非空、至多 100 个、无重复、UUIDv7）；归属 在一个受围栏的批次里新建地点，并把这些 GPS 点归属到它（沿用已有归属对象的 ID，移除旧参考，新版本带完整依赖字段），`expected_version` 须为空，受保护的归属拒绝。成功回执的元数据只含 `new_target_id`、`subject_ids`、`attribution_ids`；`new_target_id` 是单个 UUIDv7，两个数组各有 1–100 个唯一 UUIDv7、等长，且 `subject_ids` 与存储的 `gps_ids` 顺序一致；不透传名字、提示词或令牌。
  - **`reattribute_range` 未做**：API 仍按请求模型受理，但不在投影支持集内；归属 写 `unsupported_command` 拒绝回执，API 不把它说成成功。
  - 历史请求信封不变：受理写入的原始反馈里 `integration` 仍是 `pending_contract`（为了不改变请求指纹与已受理请求的重放），对外的 `attribution_result_query` 是响应与状态里的字段。
  - **`dependency` 命令**：写入后返回 `integration: "pending_contract"`，状态一直是 `pending`——**没有任何模块消费它**。
- 状态里的 `status_scope` 固定为“反馈处理，不是外部执行”；受理或入队不是业务完成。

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
| `feedback_status` | 用受理回执中的反馈 ID 查处理状态。归属的纠正显示 `attribution_result_query`；归属尚未写入结果时为 `pending`，存储的登记表没有 `attribution_feedback_result` 时返回 503。 |

查询对应API的 `GET /v1/evidence` 和 `GET /v1/persons`，沿用调用方对存储的权限。录音位置依据预处理的 `audio_ref.file_ref`（相对 Octopus 数据根目录）；实际回听需要客户端能访问对应文件。MCP 的读取工具只读已入库的数据；纠正是独立的反馈写工具。[只读优先 MCP 提案](../../../docs/proposals/mcp-interface.md)尚未采纳，不是这个入口的权限说明。

### 3.5 插件管理页

`/plugins/` 提供：令牌只放内存、普通用户不发任何管理请求；已受理 ≠ 已生效，已启用 ≠ 进程在线（在线状态始终显示“未知”）；凭据领取需手动确认且同一反馈只尝试一次；历史补处理范围无默认值，按 UTC 半开区间提交；恢复选择（补/跳）必须明确并带修订号；状态轮询有次数、并发和连续失败上限。CSP 为 `script-src 'self'; style-src 'self'`，无内联脚本和外部资源。纯逻辑测试：在 `modules/core/api/` 下运行 `node --test tests/ui/core.test.js tests/ui/page.test.js`（Node 24 不接受目录参数）。

### 3.6 外部动作：旧离线切片与可选的 action-v2（协议加 HTTP）

**默认不启用 action-v2**：状态仍可查询；执行推进与有确认的风险重试不接通（501）。

- `GET /v1/actions/{id}/execution` 读建议的当前状态与本地日志状态；`execution_enabled` 恒为 `false`。
- `POST /v1/actions/{id}/recovery` 的 `operation` 为 `verify`、`confirm_executed`、`retry`：只有 `verify` 且部署代码注入了可信适配器和日志时才会执行**只读查证**（从不调用 `execute`）。`retry` 不带 `acknowledge_duplicate_risk` 得到 409；其余情形一律 501（`extraction_execution_recovery_protocol_pending`）。
- `ear-api serve` 不注入适配器，所以命令行起的服务上 `verify` 也是 501。真正执行动作的 worker、真实日历适配器都没有接线。
- 离线切片内部：先写本地日志意图再调用适配器；结果未知或崩溃后只查证、不重发；日志必须保留，不可为恢复而清空。细节见[实现说明](ai-docs/implementation.md)。

**action-v2 协议（已集成，默认关闭）**：`ear_api.execution.ExecutionPump` 与 活动提取 侧的状态流转（[活动提取 README](../../extraction/activity/README.md)）配套，是模块内的附加 payload，没有改公共契约。HTTP 接线见下一段。

- 流程：审核仍走 `POST /v1/feedback`，等到真正 `approved`（“已受理”不算）；`prepare(suggestion_id, expected_version)` 冻结动作并暂存意图与 start 反馈；活动提取 的 consumer 把建议改为 `executing`；`pump` 观察到这个确切的版本、状态与回执后，先把意图持久化进私有 journal，再查证、至多执行一次适配器；适配器结果经反馈回 活动提取，`pump` 在确切的所有方状态下才把投递标为已应用。`unknown` 不自动重试、不换标识；`reconcile` 只查证，查不到也保持 `unknown`；`confirm_executed` 需 `acknowledge_executed=True`，来源记为用户、不接受外部标识；`retry` 需 `acknowledge_duplicate_risk=True` 并带两个版本号，沿用同一 `action_key`、attempt 加一，并重做一次所有方握手。
- 适配器必须由宿主显式注入，`client.module == "api"`，声明可靠的幂等，稳定命名，返回绑定同一 `action_key` 与哈希的类型化结果。**仓库里没有真实适配器。**适配器的返回值逐字段严格校验（对实例字段做 `ExternalResult.model_validate(…, strict=True)`）：非 `ExternalResult`、带额外字段、枚举或字段类型非法、键或哈希不符、`succeeded` 缺真实外部标识，以及借 `model_construct`、`model_copy(update=…)` 绕过校验得到的实例，加上任何异常，都记为 `unknown`，不当作成功或确定失败；只有明确的 `not_executed`，或带 `retry_acknowledged` 的规范化 `unknown` 且已通过确切的所有方握手，才允许执行。
- journal 是单所有者的私有 SQLite（0600，生命周期独占文件锁，`synchronous=EXTRA`）：存完整的待发 Command、稳定反馈身份与所有方确认；旧 JSON 行不改写地加载；更新按旧字节做 CAS；动作键、哈希、批准版本与适配器不可变；未知时绝不清空或重置。空的替换 journal 不能认领已 `executing` 的建议。
- 与旧切片的关系：旧的 `ExecutionService` 拒绝 v2 的 journal 与建议状态，`ExecutionPump` 拒绝旧行，**不要把旧的 `process()` 接到外部 worker**。
- 单所有者、仅限本地文件系统；没有通用的外部恰好一次承诺；没有后台 worker（HTTP 回合是显式、有界的），没有对 `extraction_run` 拒绝原因的轮询。

**action-v2 的 HTTP 接线（可选，默认关闭）**：启用要同时满足三点：`Settings.execution_action_v2=true`（默认 `false`）、已设的 `execution_journal`（私有绝对路径，不自动创建，重启间保留）、宿主在代码里调用 `create_app(settings, adapter=<可信适配器>)`。缺一则不启用，推进类路径仍 501。`ear-api serve` 只调 `create_app(settings)`，**不注入适配器，命令行服务不会进入 v2**；不起后台线程、没有自动执行 worker，操作者或客户端显式调用，并另行运行真实的 活动提取 consumer 推进状态。

| 路由 | 作用 |
|---|---|
| `GET /v1/actions/{id}/execution` | 只读：不查证、不写反馈、不推进；返回 `expected_version`、`expected_revision`、所有方建议状态、本地执行状态、反馈投递状态与可用的恢复操作；不披露动作正文、键、哈希或外部标识 |
| `POST /v1/actions/{id}/prepare` | 体 `{expected_version}`；只冻结意图并提交 start 反馈；拒绝未审核、过期或已开始的建议；不查证、不执行；202 |
| `POST /v1/actions/{id}/pump` | 体 `{expected_version, expected_revision}`；在同一把 journal 锁内核对两个版本后推进**一个**有界回合（所有方握手、持久意图、至多一次适配器调用）；202 |
| `POST /v1/actions/{id}/recovery` | 体带两个版本号和 `operation`：`verify`/`reconcile`（只查证，查不到也不自动重试）、`confirm_executed`（须 `acknowledge_executed=true`）、`retry`（须 `acknowledge_duplicate_risk=true`，同一 `action_key`、attempt 加一，再做一次所有方握手）；202 |

- **不绕过审核**：审核仍是 `POST /v1/feedback` 的 `review_suggestion`，`prepare`、`pump`、`recovery` 都要核对相应阶段的所有方状态；“反馈已受理”或排队的 `extraction_run` 不是批准，也不是执行授权。恢复前须先让待处理反馈被 活动提取 真正应用并同步（显式 `pump`）。
- **请求边界**：沿用既有的有界严格 JSON 解码（大小、时间、深度、成员数限制，拒绝重复键与重复查询参数）、严格整数与布尔、按操作封闭的模型；不接受请求里的 URL、provider、键、动作、结果、回执或外部标识；不公开 `action_result`。
- **授权**：每个合法请求都用该请求绑定的凭据重新向 存储 认证，并复核对建议的当前读访问（不使用宿主注入的服务客户端）；无读授权返回 404 `not_found`（存储 的 id 读取隐藏，不是 403），令牌无效或已撤销返回 401；查证期间被撤权，核心在查证后会重新读取。
- **并发**：并行 pump 只有一个推进，其余版本冲突；两个版本号不符返回 409，绝不变基重执行。
- **验证口径**：合成适配器；真实 存储/API 回环 HTTP 与临时 PostgreSQL/NATS 加真实的 活动提取 consumer，见[实现与测试](ai-docs/implementation.md#验证)；不代表真实日历、真实 provider 或真实模型验收。适配器须自己保证可靠幂等并设有限的 I/O 超时，HTTP 回合有界，但不会强制取消正在执行的适配器。

### 3.7 经 SSH 向可信操作者转发（可选）

仅当远端 API 已在远端回环监听且操作者获准使用时，可保持以下隧道打开：

```bash
ssh -N -L 127.0.0.1:18186:127.0.0.1:8086 "${EAR_API_SSH_HOST:?设置目标 SSH 主机}"
```

浏览 `http://127.0.0.1:18186/workspace/`；按目标实例调整两端端口。`public_origin` 须匹配浏览器实际使用的来源，免登录模式还要求 Host 精确匹配。仅把本地端口绑定回环，不将免登录实例共享给不受信任方；转发不替换绑定或提高权限。不假设容器已发布端口，也不保证临时转发在主机重启后自动恢复。

## 4. 验证

测试入口、门控命令和未覆盖边界见[实现与测试](ai-docs/implementation.md#验证)。部署时应核对目标实例的绑定、授权、回环隔离和上传路径；不要把早期样本实例或夹具的结果当作当前环境验收。
