# Eupho WebView 应用公共契约提案

**三端评审稿 · 2026-12-28，尚未定稿。** 评审依据：Server `9fad739`、三端讨论 [#161](https://github.com/eupho-project/eupho-server/issues/161) 和 W1–W6 分工。 [初稿](https://github.com/eupho-project/eupho-server/blob/668d6e98fe9ac860019c8ffa754cc8d497d7833d/docs/proposals/webview.md)基于 Core 0.15.0。本分支已实现的服务端行为以 [HTTP dev0-3](../api/modules.md#功能模块与应用) 和 [App 3.0](../protocol/app.md) 为准。客户端运行环境、候选限额与跨端验收仍在评审，不代表旧实例已切换。历史示例按固定提交复算，实际联调请看[配套版本](../modules/versions.md)。

## 评审入口

App 安装在 Server，带自己的后端和静态 Web 前端。Core 在应用准入时取得归档；Desktop 和 Phone 在隔离环境中加载相同的前端，通过受控 Bridge 调用该 App 的后端。开发者可自行实现时间轴、图表等交互，不必等客户端新增控件。代价是宿主需要管理可执行内容的来源、隔离和更新。

| 谁在接入 | 先看什么 | 需要验证什么 |
|---|---|---|
| App 开发者 | [标准服务](#w1-应用标准服务)、[资源包](#w2-前端资源包)、[Bridge](#w5-javascript-bridge) | 只用公开契约能否从空应用开始，不依赖特定 SDK、语言或项目布局 |
| Server | [HTTP](#w3-客户端-http)、[二进制交付](#二进制交付)、[迁移](#版本切换与回退) | 旧页面校验退出后，身份、方法、权限和交付检查是否仍然成立 |
| Desktop / Phone | [运行环境](#w4-运行环境)、[Bridge](#w5-javascript-bridge)、[主题](#w6-主题与样式) | 同一份包能否运行；隔离、存储、Blob、输入和退出的实际限制 |

**样例分工修订**：调整 [#161 中把业务样例和模板放在一起的计划](https://github.com/eupho-project/eupho-server/issues/161#issuecomment-8141776700)。下文 W1–W6 是契约分工，不重编号 Issue 的 W1–W10。

- **Template 只解决“能否启动”。** [eupho-package-template](https://github.com/eupho-project/eupho-package-template/tree/db409b1af1ca0f43c61317741db582f3a5c0a7dc) 的目标是一个包、一个可启动的空 App、一个 `default` 入口。保留启动、描述、归档交付、就绪与退出；没有功能按钮、演示数据、业务方法、业务库、额外权限、处理器或设置项。它有服务端入口，不是纯前端 App。
- **Eupho Records 是唯一的 WebView 业务示例。** 使用[原型的 Web 源码](https://github.com/eupho-project/eupho-records/tree/84e6709668a2a5bb821736bf8a17be3a6f8240cf/web)与[查询函数](https://github.com/eupho-project/eupho-records/blob/84e6709668a2a5bb821736bf8a17be3a6f8240cf/records.py)，不在模板复制。首版只读本人记录，按日期浏览、分页、刷新和展开长文，不为验收增加编辑、附件或原件访问。所链接的历史原型还不是 3.0 安装包。
- **协议测试不做成产品功能。** 模拟 Bridge、损坏归档、合成 PNG、故障与写入探针属于测试资料，不列入应用目录、模板交付物或 Records 业务导出。规范由 Server 维护；模板和原型不是规范来源。

## W1 应用标准服务

Tenon 模块显式提供 `eupho.app` **3.0** 并启用 [Pipe 1.0](https://github.com/eupho-project/tenon-host/blob/b2a6767ccabf648ef1b9d20d6e86dabde135858a/docs/protocol/pipe.md)。Core 作为消费者选择已获准的真实绑定；App 核对 `tenon.invoke` 提供的 Core 身份、服务与版本。普通应用不必反向依赖 Core；Records 另需 `eupho.context` 3.0 绑定和相应许可。模块自己不监听 HTTP，Core 不扫描其他模块目录。

| 标准方法 | 参数与结果 | 边界 |
|---|---|---|
| `describe` | `{}` → 应用声明 | 同一运行实例保持稳定，不含个人值、凭据或业务数据 |
| `get_frontend` | `{entry, pipe_id}` → `{accepted: true}`，再写入 ZIP | Core 创建 `receive` 管道；App 核对调用与方向，领取写端。接手不等于完整交付 |
| `call` | `{subject, method, input}` 加按需上下文和端点 → 业务结果或错误 | 只交付当前 App 已导出的方法。即使没有业务方法也要实现标准入口，拒绝未导出调用 |

### 空应用的最小声明

```json
{
  "frontend": {
    "default": {
      "runtime": "1.0",
      "size": 300,
      "sha256": "f023263ce643a3669c8f9fb2c3c85a433715618ca2690be1cf566617d03701d0"
    }
  },
  "exports": {}
}
```

`frontend` 非空，`exports` 必填但允许空对象。空导出只允许启动和呈现，不是通配符。客户端不探测 `hello`、`index`、`load` 等方法；Core 在转发前拒绝所有业务调用。Tenon 的 `ready` 表示模块就绪，页面的 `eupho.ready()` 表示前端可交互，两者不能互相代替。

可用以下 Python 代码复算上例的归档。按文件名升序写入两个无 BOM 的 UTF-8 文件，只有 `boot.js` 末尾有一个 LF。字节串里的 `\x3c` 表示小于号。这是固定测试向量，不限定开发者的打包工具或压缩方式。

```python
from hashlib import sha256
from io import BytesIO
from zipfile import ZIP_STORED, ZipFile, ZipInfo

files = {
    "boot.js": b"window.eupho.ready();\n",
    "index.html": b'<!doctype html><meta charset="utf-8">\x3cscript src="./boot.js"></script>',
}
buffer = BytesIO()
with ZipFile(buffer, "w") as archive:
    for path in sorted(files):
        entry = ZipInfo(path)
        entry.create_system = 3
        entry.external_attr = 0o100644 << 16
        archive.writestr(entry, files[path], compress_type=ZIP_STORED)
content = buffer.getvalue()
print(len(content), sha256(content).hexdigest())
```

### Records 的方法声明

下面是 Records 的候选声明。归档数值按上述方式打包原型 `84e6709` 的四个 `web/` 文件（去掉 `web/` 前缀），只供资源校验，**不表示原型已接入新 Bridge**。改造后重新计算，不能使用包含合成数据的离线预览 HTML。

```json
{
  "frontend": {
    "default": {
      "runtime": "1.0",
      "size": 20746,
      "sha256": "a275d5fdb9f49556c28dc0d237ffb2514451c2ca403417e8775345a488fde858"
    }
  },
  "exports": { "browse": { "permissions": ["records.read"] } },
  "requested_permissions": ["records.read"]
}
```

- `exports` 按方法名索引。沿用单段小写蛇形标识符，最长 64 字符。每个方法可列 `permissions` 及 `scope_ids`，分别限于顶层 `requested_permissions` 和 `egress_scopes` 的已声明范围。列表缺省为 `[]`，不接受 `null`、重复键、重复项、未知权限或悬空范围。需要外发时同时声明 `data.egress` 和具体范围；声明本身不开放尚未提供的能力。
- 不再要求页面结构、操作槽、额外的逻辑服务名或版本、读写分类、业务 Schema、`request_id`、`base_revision`。业务确认、对象身份、去重、并发和草稿由 App 负责。其他模块若要消费独立业务服务，仍走 Tenon 的服务版本和许可，不经前端。
- 应用可另声明所需记录类型和格式，供客户端引导，不依赖某个处理器 ID；字段待定。需求声明不产生授权，也不要求历史记录的生产者仍在线。可选 `settings` 沿用[个人设置声明](../protocol/services.md#个人业务设置声明)，不传用户值。
- 名称、说明、模块 ID 和软件版本取自 Tenon 绑定；通用图标与开发者信息待 Tenon 支持，不在 App 重复登记，缺失不阻塞原型。

### 调用身份与受保护数据

沿用 [D035](../decisions/README.md#d035-应用调用直接交付受保护操作单独准入)。Core 在交付前核对会话、启用状态、在线绑定、运行代、契约、方法和用户授权。把业务 `arguments` 原样嵌入 `input`，不将其与外层合并。`subject` 只标识该账号在此 App 的私有分区；外层 `settings` 取本次设置快照。业务字段即使也叫 `subject` 或 `user_context`，也不能决定身份或获得能力。

Records 的 `browse` 获准后，Core 才在外层附上短期 `user_context`。App 按原 `invoke` 编号传 `parent_id` 回调 `read_records`，Core 逐次核验。`records.read` 覆盖本人记录，不授予原件访问、编辑或外发。原调用结束即释放普通上下文；后台计算和仍打开的 Pipe 都不能延长权限。旧句柄不能被新实例或重新授权复活。

**与旧版的差异**：旧版受保护任务委派依赖 `generate` 槽和页面自然日。移除槽位后不能凭同名方法开放任意时间范围。[App 3.0](../protocol/context.md) 不开放这类跨调用委派。若要引入，仍须明确独立的范围、用户意图、期限和撤权校验。App 自有后台任务不受页面是否存活限制。

## W2 前端资源包

- 每个入口是一份完整 ZIP，根目录必须有普通文件 `index.html`。可预构建或由 App 在启动时生成，入口只用包内相对路径，不假定 Origin。无第二份前端 Manifest，不包含用户数据、凭据或模拟后端。建议确定性打包。
- `default`、`desktop`、`phone` 至少声明一个；有当前平台专用入口就只选它，否则才选 `default`。无匹配项提示不支持。专用入口校验失败、版本不兼容或访问被拒，不换入口绕过。
- `runtime` 为最低兼容运行环境版本 `MAJOR.MINOR`，主版本相同且宿主次版本不低于要求。与 HTTP、Tenon、模块软件版本彼此独立。不设 Web 特性枚举或强制操作系统名单。`size` 为 ZIP 字节数，`sha256` 为原始归档的 64 位小写十六进制摘要。
- Core 准入时按绑定取包、校验、暂存并原子发布；命中可信缓存可复用字节，发布前仍复核当前绑定。客户端再次校验，失败不执行、不覆盖旧缓存。拒绝绝对路径、目录穿越、重复及跨平台冲突路径、链接、特殊文件、加密包、缺入口和超额解压。候选仅 Store / Deflate，ZIP 及单文件各 32 MiB、实际解压总计 128 MiB、4096 个文件、路径 UTF-8 512 字节，待三端复核。资源无效时建议整项拒绝本次准入。
- Core 对完整声明、模块身份和软件版本计算新的 `app_revision`，纳入各入口摘要，与旧指纹区分计算域；授权修订、实际个人设置、运行代不参与。摘要足以标识字节，不再新增 `frontend_revision`；它不能证明代码可信。更新不静默替换运行中的页面。旧契约停止新调用，提示保存或保留草稿，再重建环境。即使 ZIP 内容相同，也不得复用已失效资格。

## W3 客户端 HTTP

按[接口演进规则](../api/compatibility.md#接口演进与兼容性)切换至 `dev0-3`，不在 `dev0-2` 下改变响应类型。宿主先通过 `GET /info` 校验实例、模式和共同版本；下表路径省略 `/api/dev0-3`，均由宿主持本人 Bearer 调用。WebView 不接触令牌、服务器地址或通用 HTTP 接口。

| 候选请求 | 正常结果与限制 |
|---|---|
| `GET /modules` | 沿用在线目录。App 条目将 `ui` 与槽位导出替换为 W1 的 `frontend`、`exports`；保留身份、启用、权限、外发范围、设置可用性和修订。可在启用前了解应用，不执行页面 |
| `GET /modules/{module_id}/icon` | 依模块发现资格获取图标，与业务包分开；图标不可用时显示占位 |
| `GET /modules/{module_id}/frontends/{app_revision}/{entry}` | 仅已启用、在线、修订和入口匹配的应用。`200 application/zip`，准确长度、`nosniff`，完整下载，不做 Range。资源与业务私有缓存分离 |
| `POST /app-calls` | JSON 基本信封见下；可附二进制。请求成功返回业务结果，不是任意服务代理 |
| `GET /users/me/module-grants`、`PUT` / `DELETE /users/me/module-grants/{module_id}` | 沿用[授权与撤销](../api/modules.md#我的授权与离线撤销)的身份和修订规则；不允许页面直接管理 |
| `GET` / `PUT /users/me/module-settings/{module_id}` | 沿用[个人设置](../api/modules.md#模块个人设置)，由宿主原生渲染。配置不触发授权或重算，没有设置专用 Web 入口 |

### 对照一次 Records 查询

App 只传 `method` 和 `arguments`；宿主补 `app_id`、`app_revision`，不得由页面覆盖。下例模块 ID 和指纹为示意，不是 Records 已登记的身份。北京时间 12 月 28 日对应两个当地零点构成的左闭右开窗口。

```json
{
  "app_id": "eupho.records.main",
  "app_revision": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "method": "browse",
  "arguments": {"start": "2026-12-27T16:00:00Z", "end": "2026-12-28T16:00:00Z"}
}
```

Core 交付 `call` 时只在外层补入可信字段。Records 收到后执行查询，App 的候选成功回执为 `{"status":200,"body":{"items":[],"next_cursor":null}}`，HTTP 200 只返回 `body`，Promise 直接得到同一对象。`202` 仅指已接手；需要区分进度的应用在业务结果中表达，不能当作已经完成。普通 JSON 和 multipart 元数据候选上限 256 KiB；限额与二进制正文分开。

缺权限时 Core 在转发前返回 `403 permission-denied`，可附 `permission_request`：保留当前 `app_id`、`app_revision`、`policy_revision`、`method`、`missing_permissions`、`missing_scope_ids`，去掉逻辑服务名和版本。宿主只在明确用户操作后核对当前目录、修订与权限范围并询问；不因错误文案自动弹窗，不自动重发原调用。

### 二进制交付

**协议定义双向，首批客户端与应用可只做页面接收。** 仍走 `call` 和 `POST /app-calls`，每次最多一个输入和一个输出。以下参数为候选；二进制验收使用独立测试夹具，不假设 Records 或空模板实现媒体业务。

| Bridge 第三个参数 | HTTP | Tenon 管道方向（相对 Core） | 成功结果 |
|---|---|---|---|
| 省略 | JSON 基本信封 | 无 | JSON 对象 |
| `{responseType: 'blob'}` | JSON 加 `response_type: "binary"` | `receive` | 完整 Blob |
| `{body: blob}` | multipart，`metadata` 为 UTF-8 JSON 基本信封，`file` 为原始字节 | `send` | JSON 对象 |
| `{body: blob, responseType: 'blob'}` | 同上，`metadata` 加 `response_type: "binary"` | 分别 `send`、`receive` | 完整 Blob |

1. 宿主未实现输入时在转发前拒绝，不能丢弃附件改成普通调用。服务端在接收和暂存期间限制实际字节数，检查用户、方法及授权；输入长度为零不同于未发送。媒体类型不代表可信内容。
2. Core 在有效的 App 绑定上建管道。在 `input` 外层，候选 `input_file` 包含 `pipe_id`、`media_type`、`size` 和 `sha256`，`output_file` 只给 `pipe_id`。到 App 的业务 RPC 与输入写入并发，接收方必须能在交付回复前读到 EOF。App 按业务契约核验方向和输入，拒绝不支持的类型组合。两个端点不原子建立，失败撤回待领项、关闭已持端点。
3. 对二进制输出，候选成功回执为 `{"status":200,"file":{"media_type":"image/png","size":69,"sha256":"d69816b759d930c3649c23f4afb813a57049f05cdc0687f06263b937539ad4ff"}}`。先在授权有效时固定内容，回执之后再异步写入并关闭；不得等待写完才返回元数据。管道可独立于 RPC 存活，但不能据此继续读 Core。失败仍按结构化错误处理。
4. 建议 Core 在限额内暂存并检查实际长度、EOF、摘要，核对原会话及运行代后才返回 HTTP 200。返回原始字节、`Content-Type`、`Content-Length`、`nosniff`、`Cache-Control: no-store`，候选校验头 `Eupho-Content-SHA256`。宿主按期望类型、状态和完整性核验，成功才向当前页面兑现 Promise。不把错误 JSON 当 Blob，也不从文件扩展名推断业务成功。超时、中断、失效时清理临时副本，不自动重试。
5. 首版无渐进播放、范围读取、直接联网或任意文件访问。不得向子框架注入 Bridge 或接收它直接发来的消息；同源子框架可能访问 `parent.eupho`，应视为应用自身代码。不允许业务内容、Blob URL 取代受信入口。传输能力不授予任何额外数据权限。双向大小、并发总预算、停滞及总时限待测；不要套用 ZIP 限额。

**[Phone 评审补充](https://github.com/eupho-project/eupho-server/pull/167#issuecomment-8146792854)**：宿主可拦截仅供当前页面的一次性本地请求交付字节，不能转发到任意外网。凭据留在宿主，地址短时有效、不可重用，切号或销毁立即失效。宿主提供总长度，注入脚本核对 `Blob.size` 相同才兑现 Promise；`fetch` 成功不证明未被截断。按媒体策略允许精确的本地来源和必要的 `blob:` 图片，不放开任意连接。

## W4 运行环境

- 首版面向已审核的可信来源，应用前端不自行联网。宿主限制外连、外部导航、新窗口和设备访问，保留可信应用身份、登录、系统授权和强退入口。不能把 CSP 或脚本限制描述成能阻止任意恶意代码外连；[Phone 原型](https://github.com/eupho-project/eupho-server/issues/161#issuecomment-8131949682)已报告平台差异。隔离不足时收窄或拒绝，不共享凭据、特权接口或用户状态。
- 每客户端进程，同一 `(instance_id, user_id, module_id)` 最多一个可用业务 WebView。宿主可暂停、保留或销毁，无后台运行或关闭事件保证。应用内部路由自管，首版不支持跨 App 跳转。宿主负责核实主页面、实例、账号、模块、契约和页面运行代；切号、退出、换绑或销毁后废止旧 Bridge，丢弃迟到响应。已交付操作不保证回滚。
- 优先使用隔离的 `localStorage` / IndexedDB，分区按上述三元组；正常升级保持连续，重装须核对来源与身份。Android 使用独立 Profile 时应先检查实际系统 WebView 是否支持；同一 Profile 的页面可能一起终止。不能保证隔离时收窄或禁用持久化，不额外提供存储 Bridge。缓存、草稿格式和冲突恢复由 App 自管。退出、停用、移除或卸载后默认保留但不再开放原身份访问。本机应用数据和程序缓存可分别清理。收窄单项权限阻止后续受保护操作，锁定相关视图，不承诺追回已合法交付的数据。

## W5 JavaScript Bridge

宿主在应用脚本前注入 `window.eupho`。两端遵守同一 JavaScript 行为，IPC 格式和实现自选。只调用当前 App 后端，不调用其他 App、Core 内部服务或处理器管理接口。以下为候选浏览器全局声明：

```typescript
type Json = null | boolean | number | string | Json[] | { [key: string]: Json };
type Args = { [key: string]: Json };
interface EuphoError extends Error {
  readonly source: 'platform' | 'app';
  readonly code: string;
  readonly execution?: 'not_started' | 'unknown';
  readonly details?: Json;
}
interface Eupho extends EventTarget {
  readonly runtime: Readonly<{
    version: string;
    platform: 'desktop' | 'phone';
    storage: 'persistent' | 'temporary' | 'disabled';
  }>;
  call(method: string, args: Args | undefined,
       options: { responseType: 'blob'; body?: Blob }): Promise<Blob>;
  call(method: string, args?: Args,
       options?: { responseType?: 'json'; body?: Blob }): Promise<Args>;
  ready(): void;
  setTitle(title: string): void;
  setDirty(dirty: boolean): void;
}
interface Window { readonly eupho: Eupho }
```

Records 读取某一天的第一页和下一页：

```javascript
const range = { start: '2026-12-27T16:00:00Z', end: '2026-12-28T16:00:00Z' };
const first = await window.eupho.call('browse', range);
if (first.next_cursor !== null) {
  const next = await window.eupho.call('browse', { ...range, cursor: first.next_cursor });
}
```

这是 [Records 的参数约定](https://github.com/eupho-project/eupho-records/blob/84e6709668a2a5bb821736bf8a17be3a6f8240cf/records.py#L14-L33)，不是通用的日期或分页要求。全部记录传 `{}`，不传 `limit`。现有 `window.euphoRecords` 只在原型内部适配，不要求宿主按应用名实现它。

- `call` 缺省参数为 `{}`，支持并发与乱序。不可序列化、循环引用、非有限数或不能无损传递的值须显式拒绝。通信编号不替代业务幂等键，宿主与 Core 不自动重试。
- `ready()` 表示可交互；`setTitle` 不替代可信应用名称；`setDirty` 供正常离开提示，不保证数据已保存，不能阻止强退。宿主不得为这些操作调用 App 的业务方法。
- 通过 `EventTarget` 订阅 `themechange`、`connectionchange`、`permissionchange`、`backrequest`、`beforeclose`。事件只作提示，不是授权凭据。建议同步取消 `backrequest` 表示已处理本次返回，宿主仍保留有限等待和退出；页面可见性优先用 Web 标准。事件载荷及等待期限待两端确认。

### 错误与重试

| 情况 | 候选映射与恢复 |
|---|---|
| 参数不可用、客户端未实现发送 | `platform`，`invalid-arguments` / `unsupported-operation`，`not_started`；后端不应收到调用 |
| 准入前拒绝 | 复用 `403 permission-denied`、`403 module-disabled`、`404 method-not-exported`、`409 app-revision-mismatch` 等，核对目录、身份和授权。能证明未交付才返回 `not_started` |
| 交付后断线、超时、错摘要或结果不可确认 | `platform`，`unknown`，不得假定未写入或自动重放；业务自行核对 |
| App 业务拒绝 | 候选为 App 回执的独立 `error` 分支，Core 映射 `422 app-error`，宿主抛 `source: 'app'`，带公开的 `code`、`message` 及可选 `details`。区分平台的 422 校验错误 |

平台决定来源和执行状态，不采信业务错误中伪造的 `source`、`execution`、`permission_request`。不得向页面返回内部上下文、凭据、路径或未脱敏诊断。

## W6 主题与样式

Desktop 和 Phone 共同定义 `--eupho-` 语义变量，各自决定实际值。以宿主当前主题为准，即使它与系统主题不同。根据 [Phone 真机反馈](https://github.com/eupho-project/eupho-server/issues/161#issuecomment-8151056993)，首屏及热切换按以下方式核对：

- **宿主**在首屏前注入变量，将根元素的 `color-scheme` 设为实际的 `light` 或 `dark`，并让 WebView 的 `prefers-color-scheme` 媒体查询与之匹配。只写 CSS 属性不保证媒体查询同步。切换时先更新三者，再通知 `themechange`，不重新加载页面。平台无法同步媒体查询时，明确报告限制和实测值。
- **应用**用宿主变量成对设置文字和背景。自定义配色跟随当前 `color-scheme`（例如 `light-dark()`，不支持时用宿主文字色），不再独立按系统偏好选色。辅助文字跟随正文字号缩放。自绘内容可在事件中通过 `getComputedStyle` 读取变量重绘。可选基础 CSS 由开发者随包固定版本，不强制注入控件样式或使用官方组件库。

| 候选名称（省略前缀） | 类型及核对点 |
|---|---|
| `color-background`、`color-surface`、`color-text`、`color-text-secondary`、`color-border` | CSS 颜色，成对检查文字与背景对比度 |
| `color-primary`、`color-on-primary`、`color-focus`、`color-danger` | CSS 颜色，键盘焦点可见，状态不只依赖颜色 |
| `font-family`、`font-size-body`、`font-size-heading`、`line-height` | 字体列表、CSS 长度、无单位行高；不重复叠加系统缩放 |
| `spacing-sm`、`spacing-md`、`page-padding`、`radius-md`、`control-height` | CSS 长度，控件建议使用最小高度，允许文字换行 |

## 版本切换与回退

以下是从旧版切换的原始评审方案，不是当前安装步骤。本分支已经改用 `dev0-3` 和单应用模板。实际支持范围见[版本兼容与迁移](../api/compatibility.md)。

1. Server、Desktop、Phone 先以同一份固定归档和错误向量验证，暂不改变旧环境的 `dev0-2`。再准备支持 Pipe 的 Host、新 Core、3.0 模块和两端候选构建，在独立测试实例验收。不可按软件版本猜测协议，不假定同一 Core 同时消费两个 `eupho.app` 主版本。
2. `dev0-1` 候选沿用[现有基础子集](../api/compatibility.md#旧客户端临时数据通道)；`dev0-2` 优先复用语义相同的账号、原始数据、记录和处理任务接口。目录、授权、设置及管理接口逐项核对，不能向旧端返回新结构或伪造空目录。共用存储及权限检查，不双写，不长期维护旧声明式栈。版本列表不足以说明子集：旧构建必须实测登录、待传队列、上传和回读，确认目录失败不阻塞基础功能后再公布旧前缀；未通过时保留旧测试目标。
3. **模板收敛前先迁移依赖。** 旧模板含 `text_count`、`daylist`、`record_count`。用独立身份的空 App 取代旧业务内容，最终清单只有一个模块，不把旧授权和数据移交给它。先固定[三模块旧快照](https://github.com/eupho-project/eupho-package-template/tree/db409b1af1ca0f43c61317741db582f3a5c0a7dc)，迁移[开发教程](../modules/README.md)、[版本表](../modules/versions.md)、[装配与验收](../guide/install.md)及[模板联调](../../tests/integration/template.py)。[现有检查器](../../tools/eupho_check.py)不能再假设所有应用都有 `index/load`；模板启动器、依赖组、打包和 CI 需配套调整。防止旧脚本未命中任何旧模块而空跑通过。原有授权、处理器和编辑冲突覆盖由独立合成夹具承担，不塞回空应用。
4. 负责人确认后再切换。迁移时同步 [HTTP 规范](../api/README.md)、OpenAPI、模块指南、客户端映射、决策索引及独立文档站收录；此提案不作为已上线的开发教程发布。回退恢复相互兼容的宿主、Core、模块与客户端，保护原件、草稿和未决请求，不跨实例自动迁移、复用授权或补传。具体时间、兼容子集和退场条件由三端另定。

## 验收清单与待决项

下列均是待执行的跨端验收，不是通过报告。记录版本、设备、合成输入、预期和实测，区分模拟、真实宿主与真机结果。

| 用例 | 验收标准 |
|---|---|
| T01 空应用 | 从干净模板安装恰好一个 App，完成准入、下载、主页面加载和 `ready()`，无业务调用、数据权限提示或持久化写入；无效方法被拒绝 |
| T02 Records | 两端加载同一份受审 Web 归档；拒绝授权时不交付记录，获准后按时间倒序分页，日期、长文、空结果和刷新可用，换号或撤权后清屏 |
| T03 入口选择 | 仅专用入口、无匹配入口、版本不符、专用包损坏时分别按 W2 处理，不静默降级 |
| T04 归档 | 错摘要、缺入口、重复或越界路径、链接、解压超限均拒绝，不执行残缺包 |
| T05 身份与导出 | 伪造外层身份、未导出方法、假授权错误均不生效；合法业务同名键不覆盖可信上下文 |
| T06 隔离与更新 | 两用户、两实例、两模块复用相同字节不串数据；重装复核信任；更新后旧 Bridge 和在途响应不能进入新页面 |
| T07 Blob 接收 | 下方 PNG 还原为原始字节送入真实 Bridge，得到 69 字节 `image/png` Blob，逐字节一致，显示为 1×1；核对清屏和对象 URL 释放（见下文）；空 Blob 与无结果有别 |
| T08 Blob 失败和发送 | 截断、过大、错摘要、取消、切号不交付部分结果；无发送支持时明确拒绝且后端零调用；支持者覆盖双向背压及清理 |
| T09 交互 | 交叉测试系统和宿主深浅色，首屏及 `themechange` 时按 W6 核对变量、根元素和媒体查询；热切换不重载，大字不截断。窄屏正文 26px 时核对时间、星期同步放大和类型标签对比度；验证中文输入、内部返回、未保存提示及无法响应时强退 |
| T10 安全 | 检查网络、WebRTC、设备及存储边界，报告各平台限制；不泄露用户令牌，不向非主页面提供 Bridge |
| T11 业务故障 | 测试夹具模拟写入后断线、乱序、错误来源及权限变化；平台不重放、不把未知结果报告成未执行 |
| T12 兼容 | 旧客户端能安全使用列明的接口子集，不误用新版 App 响应；回退不丢待传材料和用户数据 |

**T07 区分两种地址。** 若宿主使用[一次性本地地址](#二进制交付)，应验证重复取用被拒绝。页面用 `URL.createObjectURL(blob)` 创建的对象 URL 则由页面在不再使用时调用 `URL.revokeObjectURL()` 释放。测试应核对释放调用，不能以再次加载图片是否失败判断释放成功。撤权或切号时须主动移除旧图片和引用、丢弃迟到结果，检查旧内容不再可见；释放 URL 不能代替清屏。

T07 固定向量（仅在文档中以 Base64 表示，**线上传原始字节**）：

```text
iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGOQTPEGAAFiAMkwh4g2AAAAAElFTkSuQmCC
```

**冻结前请集中反馈**：Server 核实受保护委派和兼容矩阵；Desktop / Phone 回报 Blob 预算、存储模式、事件与主题映射；模板维护者明确新身份、旧教程固定版本和独立回归夹具的接替安排。讨论见 [#161 首轮评审](https://github.com/eupho-project/eupho-server/issues/161#issuecomment-8145964479) 与 [#114 处理器边界](https://github.com/eupho-project/eupho-server/issues/114#issuecomment-8123369801)。
