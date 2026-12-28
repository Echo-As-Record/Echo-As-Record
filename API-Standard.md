# Eupho HTTP API 设计规范

适用于 Eupho 服务端、手机端和 Eupho Desktop。Core `0.17.0` 使用开发协议 `dev0-3`，默认只提供该版本。Eupho 存储从 v1 或 v2 升级至 v3 不改变已有实例的身份。**重建后必须按[新实例](docs/development/dev0-2.md#切换到新实例)核对，不能因地址或协议相同而沿用原账号绑定。** 本文不代表现网部署版本；切换前须完成[两端验收](docs/development/dev0-2.md#desktop-与-phone-验收门槛)并另获批准。

**本分支实现范围：** `normal` 已提供注册、登录、当前用户、退出、原始数据上传、列表、详情和下载，以及[记录查询、修改和删除](#记录)。[处理任务](#处理任务)和[功能模块与应用](#功能模块与应用)按在线模块与本人授权分别管理；原始数据删除和个人数据迁移尚未开放。Core 由 Tenon 运行，不提供独立启动模式。`mock` 仅供内部契约测试，使用共享占位 `instance_id`，业务请求返回 `503 storage-not-configured`。具体接口、字段和示例见[目标实例的 OpenAPI](CONTRIBUTING.md#查阅-api)。各端按[跨端接口契约](Eupho-Engineering-Standard.md#跨端接口契约)引用本文和对应版本的接口定义；设计取舍见[决策记录](docs/DECISIONS.md)。

[路径](#1-路径与命名) · [请求与响应](#2-请求与响应) · [错误](#3-错误处理) · [数据类型](#4-通用数据类型) · [原始数据](#原始数据公共模型) · [记录](#记录) · [处理任务](#处理任务) · [在线目录](#目录与授权) · [我的授权](#我的授权与离线撤销) · [个人设置](#模块个人设置) · [应用调用](#应用调用及按需询问) · [列表查询](#5-列表查询) · [认证与权限](#6-身份认证与权限) · [可靠性](#7-可靠性与数据安全) · [兼容性](#8-接口演进与兼容性)

## 1. 路径与命名

- 当前业务接口统一使用 `/api/dev0-3` 前缀。实例管理只开放[实例设置](#实例设置)的读写。服务信息、健康检查和文档入口（`/info`、`/health/live`、`/docs`、`/redoc`、`/openapi.json`）不加版本前缀。
- 路径使用小写英文，多个单词以连字符分隔，末尾不加 `/`。集合用复数名词或集合名词，如 `users`、`raw-data`。各类原始数据共用 `raw-data` 资源。
- 优先用 HTTP 方法表达操作：`GET` 读取，`POST` 创建或执行动作，`PUT` 向指定地址写入资源，`PATCH` 部分更新，`DELETE` 删除。原始数据的 `PUT` 受[不可变约束](#7-可靠性与数据安全)。
- JSON 字段、路径参数和查询参数使用 `snake_case`。资源自身标识为 `id`，关联字段和路径参数明确资源名，如 `device_id`、`{raw_data_id}`。

### 服务信息与版本选择

客户端在认证前调用 `GET /info`。该接口无需认证，自身保持向后兼容。以下四个字段均必填且不可为 `null`：

```json
{
  "instance_id": "019f24f4-3000-7c9d-8cfe-0c28ea8fbc25",
  "server_version": "0.17.0",
  "api_versions": ["dev0-3"],
  "mode": "normal"
}
```

- `instance_id` 标识[框架实例](#实例与个人数据)。`server_version` 是软件版本字符串，不用于判断协议兼容性。
- `api_versions` 是服务端实际支持的[版本标识](#8-接口演进与兼容性)字符串数组，顺序不代表优先级。客户端按自己的偏好从交集中选择完整标识，不按数字大小推断兼容性。无共同版本或与已绑定实例身份不符时，提示用户并暂停业务请求，保留本地原件、草稿和待上传任务。不要试探其他业务路径或自动降级。
- `mode` 表示整个实例的运行模式，与版本号无关。只要业务接口仍可能模拟成功，实例就必须声明 `mock`；`normal` 表示遵守真实业务契约。只在 `/info` 声明，业务响应不重复标注。
- 重新连接、切换实例或恢复待上传任务前，客户端重新核对实例、版本和模式。遇到 `mock` 时仅可查阅文档和公共信息，不向它提交真实凭据、草稿或原件。无法确认模式时不得按 `normal` 处理。服务端从 `normal` 切换至 `mock` 时不得沿用原会话。

#### 旧客户端临时数据通道

默认及 `mock` 只公布 `dev0-3`。管理员在 `normal` 实例显式开启 `server.legacy_data_api` 并重启后，`api_versions` 另列两个**部分兼容**的旧版本。只挂载下列操作（OpenAPI 标为 deprecated），不重定向，不把新结构伪装成旧页面：

| 前缀 | 兼容操作 |
|---|---|
| `dev0-1` | 注册、登录、退出、本人信息；原件上传、列表、详情、下载；记录列表、详情、修改、删除，共 12 项 |
| `dev0-2` | 上述 12 项，加 `GET /processing`、`GET /processing/{processing_id}` 和 `POST /processing`，共 15 项 |

共用同一实例、身份、已批准范围、[实例设置](#实例设置)、限额、收件事务和数据。旧端首次收件仍遵循处理器授权，重复上传不再次派单。旧通道不提供管理员设置、模块、授权、个人业务设置、前端或应用调用，目录 `404` 不表示数据已删除。旧端应保留原件、待传队列和受保护草稿。上线前须用旧版客户端实测基础流程，确认应用目录失败不阻断上传。新端优先精确匹配 `dev0-3`，不按单个请求降级。两端迁移后关闭开关并重启，不迁移或删除数据。

## 2. 请求与响应

- 普通业务数据使用 `application/json`，文本使用 UTF-8。文件与结构化元数据一同上传时使用 `multipart/form-data`。纯文件按实际媒体类型传输。原件下载使用采集声明的 `media_type`，未知时使用 `application/octet-stream`；强制以附件返回，不保证内容安全。
- HTTP 状态码表达请求结果。成功时直接返回业务对象、列表结果或文件，不统一包装 `code`、`message`、`data`。`204` 无响应体。
- 每个字段分别声明类型、单位、是否必填、是否可空及默认值。请求中省略字段与显式传入 `null` 含义不同。例如，部分更新时省略昵称表示不修改，只有允许清除时才用 `null` 清除。
- 响应中可空字段无值时原则上显式返回 `null`。空列表用 `[]`；空字符串、`0` 和 `false` 均保留各自含义。

## 3. 错误处理

业务错误使用相应的 `4xx` 或 `5xx`，响应体遵循 [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457.html)，媒体类型为 `application/problem+json`。以下是 JSON 请求体校验失败的示例：

```json
{
  "type": "https://example.com/problems/validation-error",
  "title": "请求参数校验失败",
  "status": 422,
  "errors": [
    {"pointer": "#/username", "detail": "长度不能少于 3 个字符"},
    {"pointer": "#/password", "detail": "长度不能少于 8 个字符"}
  ]
}
```

| 字段 | Eupho 约定 |
|---|---|
| `type` | 必填。完整 URI 是唯一的业务错误标识，末段用 `kebab-case`，不另设 `code`。 |
| `title` | 必填。同一类错误使用稳定的中文短标题。 |
| `status` | 必填。整数，与服务端发送的 HTTP 状态码一致。 |
| `detail`、`instance` | 可选。分别说明本次错误的具体原因、标识本次错误的 URI。当前 `Problem` 模型不要求或生成 `instance`。 |
| `permission_request` | 可选，仅用于[应用方法的按需授权](#应用调用及按需询问)。 |
| `errors` | `validation-error` 使用的数组，一次列出能安全描述的参数错误。每项均有中文 `detail` 和下述定位信息。若所有错误都无法安全定位到具体字段（如整组查询条件冲突），返回 `[]`。 |

- **整个请求体的 JSON 语法错误**：返回 `400`，`type` 为 `https://example.com/problems/invalid-json`，`title` 为「请求体不是有效的 JSON」，省略 `errors`。合法 JSON 中的某个字段不符合格式要求，仍按字段校验失败处理。
- **参数校验失败**：返回 `422`，`type` 为 `https://example.com/problems/validation-error`。只返回安全的中文说明和必要的约束值；未知错误使用「参数值不符合要求」。不回显提交值、框架原始错误或内部上下文。
- **JSON 请求体**：`pointer` 使用 [JSON Pointer 的 URI 片段形式](https://www.rfc-editor.org/rfc/rfc6901.html#section-6)，如 `#/items/0/name`。缺少整个必需请求体时返回 `422`，定位到根 `#`。多余字段定位到所属对象，避免回显用户提供的未知键。
- **其他参数**：`in` 为 `query`、`path`、`header` 或 `cookie`，`name` 为对外参数名。例如 `{"in":"query","name":"limit","detail":"必须大于或等于 1"}`。同一错误项不同时使用 `pointer` 和 `in`/`name`。

**临时命名空间**：开发期统一使用 `https://example.com/problems/`，仅作标识，不提供文档访问。三端各自集中定义前缀，不随实例地址变化。正式发布前协调替换为长期 URI，按不兼容变更处理。

客户端依据 HTTP 状态码和完整 `type` 判断，不解析提示文案、不自动访问 URI。未知错误按 HTTP 状态码兜底，忽略未知扩展。服务端为每类错误记录 URI、标题和状态码，不向客户端暴露异常栈、内部路径、凭据或私人数据。

### 通用 HTTP 错误

下表只列出 `type` 末段。业务错误和参数校验错误优先使用各自的类型，例如 JSON 语法错误是 `invalid-json`，不是 `bad-request`。

| HTTP | `type` 末段 | 标题 |
|---|---|---|
| 400 | `bad-request` | 请求格式错误 |
| 401 | `unauthorized` | 未提供有效的身份凭据 |
| 403 | `forbidden` | 无权执行此操作 |
| 404 | `not-found` | 资源不存在 |
| 405 | `method-not-allowed` | 不支持此请求方法 |
| 413 | `content-too-large` | 请求体过大 |
| 415 | `unsupported-media-type` | 不支持此媒体类型 |
| 429 | `rate-limit-exceeded` | 请求过于频繁 |
| 500 | `internal-server-error` | 服务器内部错误 |

其他未单独定义的框架 `4xx`、`5xx` 错误保留状态码，使用 `http-{状态码}` 和「HTTP 请求失败」。保留框架提供的 `Allow`、`WWW-Authenticate`、`Retry-After` 和 `Content-Range`，不透传原始异常说明。

应用在响应开始前发生未预期异常时返回上述 `500`。代理生成的错误、网络中断或文件下载开始后的故障不保证有此格式的响应体。

## 4. 通用数据类型

| 类型 | 约定 |
|---|---|
| 用户 ID | 服务端在实例内从 1 起递增分配的正整数，允许跳号，永久不变，不复用。跨实例区分账号时同时核对实例和用户 ID。 |
| 其他资源 ID | 默认由创建方生成 [UUIDv7](https://www.rfc-editor.org/rfc/rfc9562.html#section-5.7)，用带连字符的 36 字符小写字符串表示。原始数据由采集端生成最终 ID，服务端校验并沿用。不得从 ID 推断业务时间。 |
| 绝对时间 | `*_at` 使用 [RFC 3339](https://www.rfc-editor.org/rfc/rfc3339.html)。请求必须带时区，接受整秒或 1–6 位小数秒；响应统一转为 UTC，保留 6 位小数并以 `Z` 结尾，如 `2026-12-17T12:00:00.123000Z`。 |
| 时区与日期 | 原始数据另存采集时的 IANA 时区名，如 `timezone: "Asia/Shanghai"`，未知用 `null`。自然日期用 `YYYY-MM-DD`，不转换为午夜时间点。 |
| 区间与时长 | 时间区间统一为 `[started_at, ended_at)`。时长用整数毫秒，如 `duration_ms`。 |
| 枚举与布尔值 | 枚举用英文 `snake_case` 字符串。二元属性用 JSON `true` / `false`，互斥的多种状态用一个枚举。 |
| 数值 | 传数值而非带单位的文本。能精确表达时优先用整数。字段名标明单位，如 `file_size_bytes`、`sample_rate_hz`、`distance_m`；经纬度等惯用字段在接口中注明单位及坐标系。 |

### 实例与个人数据

- 独立初始化框架时生成并持久保存 `instance_id`（UUIDv7）。同一实例重启、更换访问地址或增删用户均不改变该 ID。[独立重建](README.md#备份重建与回退)必须生成新的实例 ID，不能在原实例内重置用户 ID 分配历史。
- 客户端用 `(instance_id, user_id)` 识别账号并绑定待上传任务。地址、用户名或单独的用户 ID 都不足以识别原账号。`instance_id` 不能替代 HTTPS 或身份认证。
- 个人数据交换的设计边界（本版未开放）：导入导出只迁移个人数据，不复制实例或账号。导入已有 Eupho 数据时保留原始数据 ID、采集元数据和数据间的关联，归属目标实例中已认证的账号；不迁移原用户 ID、凭据、权限、会话或个人偏好。

### 原始数据公共模型

**一条原始数据 = 一个原始文件 + 14 个不可变的公共采集字段。** 采集器决定文件格式、采样频率和切片边界。每个文件独立标识、上传、重试、查询和删除。音频、GPS 等文件无需对齐时间或按序上传，协议不引入采集会话或 `capture_session_id`。

服务端负责长期存储和管理，包括部署在个人电脑上的本地服务。手机端和 Desktop 管理用户的本地副本。设备间的传输通道不分配数据身份，数据身份由采集端生成，账号归属由目标服务端确定。

下表是三端共享的逻辑模型，**所有字段都要提供**，可空字段无值时显式写 `null`。路径和 multipart 映射见[原始数据上传](#原始数据上传)。

| 字段 | 类型 | 可空 | 含义 |
|---|---|---|---|
| `id` | UUIDv7 | 否 | 采集端生成的永久原始数据 ID，对应路径中的 `raw_data_id`。 |
| `type` | string | 否 | 数据的业务类型，如 `audio`、`imu`。 |
| `source_type` | string | 是 | 产生数据的设备或逻辑实体类别，如 `smart_ring`。 |
| `source_id` | UUIDv7 | 是 | 具体来源实例的标识，有值时必须提供非空的 `source_type`。 |
| `capture_device_id` | UUIDv7 | 否 | 首次将数据纳入 Eupho 的客户端安装实例的 `device_id`。 |
| `started_at` | RFC 3339 | 否 | 事件发生时刻或时间段起点。 |
| `ended_at` | RFC 3339 | 是 | 时间段终点（不含），必须晚于起点；`null` 仅表示瞬时事件。 |
| `timezone` | string | 是 | 事件发生时的 IANA 时区名。 |
| `file_name` | string | 是 | 原始文件名，保留已有扩展名，不含目录路径。可重名，与存储路径和展示名分离。 |
| `media_type` | string | 是 | 采集端声明的小写 `type/subtype`，不含附加参数；未知时为 `null`。 |
| `format` | string | 是 | 额外的内容格式标识；`null` 表示未声明额外格式。 |
| `file_size_bytes` | integer | 否 | 原始文件的字节数。 |
| `sha256` | string | 否 | 原始文件全部字节的 SHA-256，64 个小写十六进制字符。 |
| `capture_note` | string | 是 | 采集或首次导入时记录的纯文本说明，允许换行。 |

服务端从认证会话确定当前副本的 `user_id`，在持久化时记录 `uploaded_at`。两者都不属于采集字段，跨实例导入时由目标服务端重新确定。

开发期输入约束以目标实例 OpenAPI 为准。`type` 和 `source_type` 最多 64 个 ASCII 字符，匹配 `[a-z][a-z0-9]*(?:_[a-z0-9]+)*`。`format` 最多 255 字符，前两段按同样的拼写规则，末段为 `v0` 或 `v` 加无前导零的正整数。`timezone` 最多 255 字符。`file_name` 1–255 个字符，不允许纯空白、`.`、`..`、路径分隔符、盘符或控制字符。`media_type` 两段各 1–127 个字符，不使用通配符。`capture_note` 本版暂限 4096 个 Unicode 码点，待两端联调确认。文本字段不接受 NUL。`file_size_bytes` 必须是非负 JSON 整数，不接受字符串或浮点数。

#### 来源与采集设备

- 来源按整台设备或独立逻辑实体（如邮箱账号）识别。两枚同型号戒指接入同一部手机时，`source_type` 和 `capture_device_id` 相同，`source_id` 不同。同一枚戒指的 IMU 与心率文件共享 `source_id`，各有自己的 `id` 和 `type`。
- 采集端首次识别具体来源时生成 UUIDv7，在本地保存映射，无需向服务端注册。重连沿用原 ID；换端后有可靠映射或用户确认时沿用。能识别具体来源但无法确认是否为旧来源时分配新 ID，不按型号猜测，也不直接使用硬件序列号。
- 只知道来源类别时，`source_id` 为 `null`；来源完全未知时两者均为 `null`。多个未知来源不能据此合并。例如 Desktop 首次导入旧录音时，即使不知道录音笔是哪一支，也要生成原始数据 ID，并用 Desktop 的 `device_id` 填写 `capture_device_id`。

#### 采集设备与事件时间

- 转发已有 Eupho 数据时，无论经 HTTP 直传还是经设备间传输通道转发，均保留原文件及全部采集字段。采集设备无需登录过目标服务器。上传设备由当前会话识别，不另存 `upload_device_id`。
- 每条记录都要有事件时间。外部导入无法提取可靠时间时，由用户在导入前指定。服务端拒绝缺失事件时间的数据，不以文件复制、导入或上传时间代替，不从 UUID 推算，也不另存 `captured_at`。
- 瞬时事件按 `started_at` 匹配。时间段按 `[started_at, ended_at)` 匹配。`ended_at: null` 不能表示尚未结束或终点未知。
- 批量采样文件声明采集覆盖范围。采集器保证所有样本落在范围内，允许采样中断、文件间有空档或重叠。例如每秒一次的 600 个样本从 10:00:00 到 10:09:59，覆盖 `[10:00, 10:10)`。服务端按范围[筛选文件](#时间范围匹配)，不逐条解析；命中文件不保证查询时段内一定有样本。

#### 类型、格式与采集说明

- `type` 和 `source_type` 均为开放的英文 `snake_case` 标识。来源类别不编码厂商、型号或解析规则。首期保留客户端自己的文件格式，不制定官方推荐格式，也不要求转换第三方原件。
- `format` 采用 `{命名空间}.{格式名称}.v{主版本号}`，`eupho` 命名空间预留给官方。格式提供方维护说明，仅不兼容变更递增主版本；与 HTTP API、软件版本独立。历史文件沿用原标识。
- 服务端校验公共字段、文件大小和摘要。符合通用契约的未知类型、媒体类型和格式也可保存与取回，无需安装解析模块。服务端不推断或覆盖 `media_type`；传输用的 `Content-Type` 与采集声明分开，不能仅凭声明信任文件内容。
- `capture_note` 记录采集背景，后续可编辑备注另行管理。解析必需的信息由原文件及格式说明承载，不依赖自然语言。首期不提供通用 `metadata` 扩展字段。

**合成示例**：手机接入戒指，文件内容为 ASCII `0,0,0,1\n500,0,1,0\n`（`\n` 各表示一个 LF，首列为相对起点的毫秒数）。类型和格式标识仅作示例。对应[上传回执](#原始数据上传)使用同一份文件。

```json
{
  "id": "01941f29-7c00-7a31-8d92-34a6d38c1e71",
  "type": "imu",
  "source_type": "smart_ring",
  "source_id": "01941f29-7c00-7a31-8d92-34a6d38c1e72",
  "capture_device_id": "01941f29-7c00-7a31-8d92-34a6d38c1e73",
  "started_at": "2026-12-17T10:00:00.000000Z",
  "ended_at": "2026-12-17T10:00:01.000000Z",
  "timezone": "Asia/Shanghai",
  "file_name": "imu.csv",
  "media_type": "text/csv",
  "format": "example.imu.v1",
  "file_size_bytes": 18,
  "sha256": "e4f34a396d5d1ea38c5a98f739c6f0a8df94dfec17af5fe95f26fafdc81f5a3d",
  "capture_note": "采集时戒指佩戴在左手食指。"
}
```

### 原始数据读取

均需 Bearer 令牌，按当前账号隔离。以下 `GET` 可从头重试。单条资源不存在或不属于当前账号均返回 `404 not-found`。

| 方法与路径 | `200` 响应 |
|---|---|
| `GET /api/dev0-3/raw-data` | 返回 `items` 和 `next_cursor`，每个元素与单条详情相同。 |
| `GET /api/dev0-3/raw-data/{raw_data_id}` | 返回 14 个采集字段，另加 `user_id` 和 `uploaded_at`，无下载地址或服务器内部路径。 |
| `GET /api/dev0-3/raw-data/{raw_data_id}/file` | 返回原件全部字节，不转码，不支持断点续传。文件名与媒体声明从详情读取。下载端须核对字节数与 SHA-256，网络中断不能按成功处理。 |

列表支持 `type`（可重复）、`source_type`、`source_id`、`capture_device_id` 及下表参数。`sort_by` 取 `started_at`（默认）或 `uploaded_at`，同一时刻按 ID 同向排序。游标绑定实例、账号、筛选条件和排序，可调整页长。游标无效返回 `422 invalid-cursor`，起点不早于终点返回 `422 invalid-time-range`。例如 `GET /api/dev0-3/raw-data?type=audio&type=imu&limit=20`。

### 记录

记录描述某个时刻或时间段的个人信息，独立于来源原始数据。**仅面向已登录用户，按当前账号隔离，管理员也不能借此读取他人记录。** 这不是 App 的授权通道，不向模块转交 Bearer。`404` 不等于成功获取空列表。

| 方法与路径 | 正常结果 |
|---|---|
| `GET /api/dev0-3/records` | `200`，`items` 为完整记录，`next_cursor` 非空时继续翻页。 |
| `GET /api/dev0-3/records/{record_id}` | `200`，返回一条完整记录。 |
| `PATCH /api/dev0-3/records/{record_id}?base_revision=…` | `200`，返回修改后的完整记录及新修订。 |
| `DELETE /api/dev0-3/records/{record_id}?base_revision=…` | `204`，只删除当前记录，无响应体，不可撤销。 |

不开放直接创建。首次保存一份原始数据时，Core 在同一事务中创建一条 `base` 记录，沿用事件时间和时区，不解析文件、不复制文件名或采集说明。**重试原始数据上传只复核原件**，不覆盖已改记录，也不恢复用户删掉的记录。上传回执不是处理完成或记录仍存在的证明。后续处理器产生的零到多条记录属于独立批次，显式重处理不替换旧批次。

#### 记录字段

所有响应字段必有，可空项无值时为 `null`。下面是单条基础记录的合成示例；正文文案不作程序判断依据。

```json
{
  "id": "019b0000-0000-7000-8000-000000000001",
  "user_id": 3,
  "started_at": "2026-12-17T10:00:00.000000Z",
  "ended_at": "2026-12-17T10:00:01.000000Z",
  "timezone": "Asia/Shanghai",
  "created_at": "2026-12-17T11:00:00.000000Z",
  "updated_at": "2026-12-17T11:00:00.000000Z",
  "revision": "019b0000-0000-7000-8000-000000000002",
  "raw_data_id": "019b0000-0000-7000-8000-000000000003",
  "producer": "eupho.core.main",
  "producer_version": "0.17.0",
  "processing_id": null,
  "type": "base",
  "evidence": "observed",
  "content": "记录了一份录音数据。",
  "format": null,
  "data": null
}
```

- `id`：创建方生成的稳定 UUIDv7，不复用原始数据 ID。`user_id`：当前归属。`raw_data_id`：一份来源的 UUIDv7，仅供追溯，不保证原件仍存在或可读取，不触发重算或级联删除。
- `started_at`、可空 `ended_at`：事件时刻或区间，同原始数据的时间规则。可空 `timezone` 为事件发生时的 IANA 时区名。`created_at`、`updated_at`：服务端创建、最后写入的绝对时间，不作为并发写入条件。
- `producer`、`producer_version`：最初生产模块 ID 和版本字符串，用户编辑不改变。基础记录只来自 `eupho.core.main`。客户端按原值展示和筛选，不能重写生产者、格式或处理批次。可空 `processing_id` 为处理批次 UUIDv7，不是任务状态；基础记录为 `null`。
- `type`：开放的 `snake_case` 类型，最多 64 字符，保留 `base`。`evidence` 描述当前内容：`observed` 直接观察、`computed` 确定性计算、`inferred` 推断、`user_stated` 用户陈述或修改。它不是置信度或真实性背书。
- `content`：非空、非全空白的纯文本，禁 NUL，最多 64 KiB UTF-8。`format` 与 `data` 要么均为 `null`，要么为不可变格式名（`命名空间.名称.v主版本号`）和 JSON 对象。不了解格式时仍可显示正文，不能把正文当作代码或 HTML。
- `revision`：服务端生成的 UUIDv7 写入修订，仅用于相等比较，不推断时间或先后。冲突处理见[用户修改与删除](#用户修改与删除)。

#### 查询与刷新

除[通用列表参数](#5-列表查询)外，可用 `raw_data_id`、`processing_id`、`producer`、`producer_version`、`type`（可重复）、`evidence`、`format` 精确过滤，`created_after`、`updated_after` 严格晚于指定绝对时间。均可省略。`sort_by` 取 `started_at`（默认）、`created_at` 或 `updated_at`，同值按记录 ID 同向排序。例：`GET /api/dev0-3/records?start=2026-12-16T16:00:00Z&end=2026-12-17T16:00:00Z&type=base&limit=20`。

`GET` 可重试。游标绑定资源、实例、账号、排序及过滤条件，`422 invalid-cursor` 时重新取第一页。**不是快照或可靠增量同步。** 更新时间查询看不到删除。按所需日期取重叠区间，所有页成功后才替换该范围缓存，跨日按 ID 去重；某页失败、权限失效、实例切换均不能当作空结果。并发变化或补传可能需要再次刷新。

#### 用户修改与删除

两种写入均在查询串中传一次所见的 `base_revision`。例如：

```http
PATCH /api/dev0-3/records/019b0000-0000-7000-8000-000000000001?base_revision=019b0000-0000-7000-8000-000000000002
Authorization: Bearer <当前用户的令牌>
Content-Type: application/json

{"content":"这段录音是合成测试样本。","ended_at":null}
```

`PATCH` 的 JSON 对象最多 512 KiB。只允许下列字段，至少传一个，省略则不变。整次修改原子提交，成功后 `evidence` 变为 `user_stated`，即使只改时间或明确确认相同文字也会更新修订。不要把后台自动处理当作用户修改。没有编辑历史。

- `started_at`、`ended_at`、`timezone`：仅后两者允许显式 `null`，分别改为瞬时或清除时区。合并后的终点若非空，必须晚于起点。
- 纯文本只改 `content`；结构化只改 `data`（完整替换对象，不做深合并），均不可传 `null`。Core 按保存的格式校验 `data` 并重新生成 `content`，不允许分别编辑两份。不了解格式时不要回写 `data`。UTF-8 紧凑 JSON 上限 256 KiB，容器最多 16 层，禁 NUL、非有限数值。格式规则见[记录格式](CONTRIBUTING.md#记录格式)。

| 情况 | 处理 |
|---|---|
| 无效会话 / 记录不存在或不属于该账号 | `401 unauthorized` / `404 not-found`。重复删除也返回 404。 |
| `409 record-conflict` | 修订已变化。保留草稿，重新读取，让用户确认；不要自动合并、覆盖或改用新修订删除。 |
| `422 validation-error` / `invalid-time-range` / `invalid-record-data` | 检查必填修订、字段、合并后时间、正文与结构化数据的格式限制。修正后再提交。 |
| 请求体超限或媒体类型错误 | `413 content-too-large` 或 `415 unsupported-media-type`。 |
| 超时、断线、服务错误 | 结果未知。修改时保留草稿并重读核对，不自动重发；删除可用**原修订**重试。重新读取前先确认实例和账号。 |

### 处理任务

本节与[功能模块与应用](#功能模块与应用)的路径省略 `/api/dev0-3` 前缀，均使用当前用户 Bearer。请求和筛选条件中的 `processor` 是[在线目录](#目录与授权)中 `role=processor` 项的完整 `id`，如 `example.samples.text_count`；查历史时也可以用已知的生产者 ID。客户端不能领取任务、指定账号、提交处理结果或选择任意可执行程序。

**首次收件才自动派单。** 保存原件时，只为当时已在线、通过准入、匹配该原件且得到本人输入授权的处理器创建任务。不同处理器独立判断；同一处理器命中多条规则只建一个批次。离线、未授权或不匹配时不排队，不影响原件和基础记录的保存。重传、授权、升级、恢复在线或重启均不补扫。需要处理已上传的原件时，用户可显式请求新批次。

| 方法与相对路径 | `200` 响应和作用 |
|---|---|
| `GET /processing` | 本人全部处理批次，返回 `items` 与 `next_cursor`，包含无输出、已撤权、离线或已卸载处理器的历史。 |
| `GET /processing/{processing_id}` | 直接返回本人指定批次。两种查询都不要求处理器仍然在线或仍获授权。 |
| `POST /processing` | 按当前在线能力和授权申请新批次或重试，直接返回批次当前状态，不等待处理完成。 |

列表支持 `raw_data_id`、`processor`（三段式 Module ID）、`processor_version` 精确筛选，`status` 可重复传入取并集，`created_after` 和 `updated_after` 严格晚于给定绝对时间。`sort_by` 支持 `created_at`（默认）和 `updated_at`，同一时间按批次 ID 同向排序。`order` 默认 `desc`，`limit` 默认 20、范围 1–100；按[通用规则](#5-列表查询)传回 `cursor`，不支持原件的事件时间筛选。分页不是快照，已知批次用详情接口核实。

- 最新创建的批次：`GET /processing?raw_data_id={原件 ID}&processor=example.samples.text_count&limit=1`。若本人有原件但没有匹配批次，返回 `{"items":[],"next_cursor":null}`。显式筛选不存在或不属于本人的原件返回 `404`，不等于空历史。
- 查询在途任务：`GET /processing?status=queued&status=running`。重试不修改首次创建时间；查询最近变更用 `sort_by=updated_at`。旧嵌套查询、提交路径及 `latest` 包装均已删除。

#### 新批次、重试与重发

`POST /processing` 请求体为 UTF-8 JSON，最多 16 KiB，五个字段均必填。`raw_data_id` 指定本人原件，`processor` 指定处理器。客户端为每次独立操作生成新的 UUIDv7 `request_id`。使用在线项最新的 `policy_revision`，不要使用[我的授权](#我的授权与离线撤销)中的撤销修订。下列修订和 ID 均为合成示例：

```json
{
  "raw_data_id": "019b0000-0000-7000-8000-000000000012",
  "processor": "example.samples.text_count",
  "request_id": "019b0000-0000-7000-8000-000000000011",
  "policy_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "retry_processing_id": null
}
```

- **主动重处理**：`retry_processing_id=null`。创建独立批次，不覆盖旧记录或用户修订。同一账号、原件和处理器同时最多有一项排队或运行中的任务。
- **显式重试**：用户确认后，生成新的 UUIDv7 `request_id`，将 `retry_processing_id` 设为原 `failed` 批次的 UUIDv7。要求同一账号、原件、处理器、模块软件版本及未变更的授权策略，且无其他在途任务。使用当前在线项的修订；保留批次 ID、首次创建时间和累计领取次数，重新排队，清空旧失败分类。`rejected`、`cancelled`、`succeeded` 和 `partial` 都不能原批次重试。部分成功只能显式新建批次，不自动补算。
- **同一操作重发**：只有确认实例、账号、当前绑定和授权仍适用时，才按原路径和全部原字段重发，包括原 `request_id`。服务端返回同一批次的**当前状态**，不再执行一次。超时后先查历史；旧批次重试不改变创建顺序，已知批次 ID 时优先查指定批次。换绑或授权变化后不要改写修订、换 ID 自动重发。

| HTTP 与 `type` 末段 | 处理 |
|---|---|
| `403 processor-disabled` / `processor-input-denied` | 未授权，或原件匹配声明但超出本人已确认范围。请用户核对输入授权。 |
| `404 not-found` | 原件或批次不存在或不属于当前账号，不表示成功零条。 |
| `409 processor-policy-conflict` | 在线修订已失效，重新读取目录与授权。 |
| `409 processing-conflict` | 已有在途任务、重试条件不符或请求 ID 复用冲突，先核对批次。 |
| `422 processor-mismatch` | 原件不匹配处理器声明；与处理器接手后的业务打回不同。 |
| `503 service-unavailable` | 提交时没有对应的在线处理器或绑定已失效。不自动转派。 |

#### 批次状态与打回

```json
{
  "id": "019b0000-0000-7000-8000-000000000013",
  "raw_data_id": "019b0000-0000-7000-8000-000000000012",
  "processor": "example.samples.text_count",
  "processor_version": "0.3.0",
  "status": "rejected",
  "attempts": 1,
  "result_count": null,
  "failure": null,
  "rejection": {"reason":"input-too-large", "message":"文本超过 128 KiB 上限。"},
  "created_at": "2026-12-21T01:02:00.000000Z",
  "updated_at": "2026-12-21T01:02:01.000000Z"
}
```

`id` 对应记录的 `processing_id`；`raw_data_id` 是唯一来源；`processor`、`processor_version` 锁定模块及其软件版本。`attempts` 是累计领取次数，不是进度。`created_at` 是首次排队时间，`updated_at` 是最近状态变化时间。**只有 `rejected` 有 `rejection`，只有 `partial` 有 `partial`**；其余示例字段各状态均返回。

| `status` | `result_count` | `failure` | 含义 |
|---|---|---|---|
| `queued` / `running` | `null` | `null` | 等待领取或执行中，候选记录尚不可见。 |
| `succeeded` | 非负整数 | `null` | 完整成功，历史成功批次也按此解释。`0` 是正常完成但没有结果。 |
| `partial` | 非负整数 | `null` | 已发布有效记录，但有单元未处理成功。`0` 表示正常单元均无结果，仍存在缺口。 |
| `rejected` | `null` | `null` | 处理器明确打回不适用的输入，不重试、不转派。 |
| `failed` | `null` | 分类字符串 | 执行失败或中断。符合条件时可由用户显式重试。 |
| `cancelled` | `null` | `null` | 已取消，例如排队期间失联或本人撤权。 |

`partial` 状态下，列表中的 `partial` 对象包含 `succeeded_units`、`failed_units`（正常及失败单元总数，均为正整数）和 `gaps_truncated`（布尔值）。`GET /processing?status=partial` 可单独筛选。批次详情和 `POST` 同请求重发的响应另含 `partial.gaps`。例如以下是一个详情中的 `partial` 对象：

```json
{
  "succeeded_units": 2,
  "failed_units": 1,
  "gaps_truncated": false,
  "gaps": [{"start_ms": 300, "end_ms": 600, "reason": "window-timeout"}]
}
```

单元由处理器定义，不是记录数。区间为相对原件起点的半开整数毫秒，按起点排序；`reason` 为公开短码。无法定位的失败可没有明细，`[]` 不表示无失败；`gaps_truncated=true` 表示只保留可定位区间的前 128 项，计数仍为完整总数。字段限制见[部分成功契约](docs/development/live-tasks.md#部分成功)。开启旧数据通道时 `dev0-2` 同样返回 `partial`，不会映射为完整成功。摘要只在本人处理任务接口返回，不进入记录或应用回调，也不随记录修订、删除而改变。

`rejection.reason` 是模块定义的稳定短码，1–64 个 ASCII 字符，小写字母开头，其余为小写字母或数字，可用单个连字符或下划线分段。`rejection.message` 是 1–256 字符的非空白、单行公开说明，按纯文本展示，不解析成指令。`failure` 是执行分类，如 `interrupted`、`source-unavailable`、`processor-failed`、`invalid-result`。**按状态判断**，不能以短码是否相同来区分打回与失败。未知值保留原批次供核对，不当作成功。

服务失联时，未领取项取消，运行中未提交项按 `failed`、`failure=interrupted` 收尾。**本人撤权仅取消尚未领取的排队项。** `running` 从 Core 领取事务提交起算，包括等待处理器应答的时间；这些尝试可在原范围和期限内读完输入、完成计算并发布。重试和新处理都必须重新取得资格。已提交终态不会因断线、撤权或重启而重写。处理器逐条提交的候选不可直接查询；失败、取消和打回不发布部分记录。`result_count` 不含基础记录，不随后续修改或删除变化。用 `GET /records?processing_id=…` 分页查看该批次当前剩余的记录。

### 功能模块与应用

以下路径省略 `/api/dev0-3`。用户登录后才能读取或修改本人授权。客户端按实例和账号隔离在线目录、授权、页面、草稿和业务缓存；不要将用户令牌转交模块。

#### 目录与授权

**在线目录回答“现在能使用什么”，我的授权回答“我允许过谁”。** 两份列表均按完整模块 ID 升序，不分页。客户端按每项的 `role` 判别 `processor` 和 `app`，不要靠字段猜角色。没有对应项或遇到未知角色时，不自动开放能力。

| 方法与相对路径 | 成功响应 |
|---|---|
| `GET /modules` | `200`，`modules` 数组，仅包含当前在线且通过业务准入的模块，含尚未授权项。 |
| `PUT /users/me/module-grants/{module_id}` | `200`，直接返回更新后的在线项。请求体按该项角色选择，不提交 `role`。 |
| `GET /users/me/module-grants` | `200`，`grants` 数组，列出本人保留的授权，包括已离线模块。 |
| `DELETE /users/me/module-grants/{module_id}?base_policy_revision=…` | `204`，无响应体。使用授权列表中的修订，模块离线也能撤销。 |
| `GET /users/me/module-settings/{module_id}` | `200`，本人对该在线模块的完整有效设置、设置声明和独立修订。 |
| `PUT /users/me/module-settings/{module_id}` | `200`，全量替换后返回同一结构。不改变授权。 |
| `GET /modules/{module_id}/frontends/{app_revision}/{entry}` | `200`，已启用应用的静态 ZIP，非业务数据。 |
| `POST /app-calls` | `200` 直接返回业务对象或二进制；`202` 只代表应用接受任务。 |

`module_id` 是条目 `id` 的完整三段式名称，不是 UUID。在线项有 `name`、`version`（模块软件版本）和可选说明 `description`。列表可为空；没有在线模块时仍可查询本人历史和已有授权。离线不等于撤权，目录消失时应停止调用，不能从客户端缓存推定可用。

`policy_revision` 是不透明的 64 位小写十六进制字符串，只按相等比较，不是时间戳或 UUID。**在线项的修订用于批准和手工派单，授权项的修订仅用于撤销**。同账号、同模块的两种值也不可混用。服务重新绑定后必须重新读取在线项，即使显示名和版本没变。授权 `PUT` 使用 UTF-8 JSON，最多 16 KiB，提交在线项修订为 `base_policy_revision`。超时或 `409 policy-conflict` 时重新读取，不自动套用新修订覆盖；`503 service-unavailable` 时先刷新在线目录。

#### 模块个人设置

在线处理器和 App 声明支持设置时，`GET /modules` 的对应项及授权成功返回的在线项附 `has_settings: true`；不支持则省略。目录和我的授权列表不返回设置值或声明。仅在线时可以操作，**本人在启用或授权前即可配置**。设置按实例、账号和完整模块 ID 隔离，不能授予权限、改变处理器的输入授权或触发重算，也不能用来传递凭据。停用、撤权、离线和同声明重启均保留设置。

`GET /users/me/module-settings/{module_id}` 示例（以下为合成值）：

```json
{
  "id": "lab.sound.main",
  "settings_schema": {
    "type": "object",
    "additionalProperties": false,
    "properties": {
      "threshold": {"type":"number","title":"阈值","minimum":0,"maximum":1,"default":0.5},
      "minimum_duration_ms": {"type":"integer","title":"最短持续时间","description":"毫秒","minimum":0,"default":200},
      "category_filter": {"type":"string","title":"类别","enum":["all","exclude_speech"],"default":"all"}
    }
  },
  "settings": {"threshold":0.5,"minimum_duration_ms":200,"category_filter":"all"},
  "settings_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
}
```

`settings_schema` 是[受限的平面 JSON Schema](docs/development/role-services.md#个人业务设置声明)。每项必须有类型、标题和默认值。客户端按 `boolean`、`integer`、`number`、`string`、枚举和边界展示控件，标题与说明均按纯文本处理。未保存时 `settings` 是全部默认值。新准入的声明发生变化（含改变默认值、标题或撤下声明）时旧设置整份失效；不按同名字段推测兼容性，恢复旧声明也不自动恢复旧值。

`PUT /users/me/module-settings/{module_id}` 使用 UTF-8 `application/json`，请求不超过 16 KiB。以下两个字段必填，`settings` 为**完整替换**，紧凑 UTF-8 JSON 不超过 8 KiB；不允许缺项、额外项、重复键、嵌套、`null`、非有限数或类型转换。若要恢复默认值，提交依据当前声明构造的完整默认对象。

```json
{
  "base_settings_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "settings": {"threshold":0.7,"minimum_duration_ms":300,"category_filter":"exclude_speech"}
}
```

成功返回与 GET 相同的四个字段，含新 `settings_revision`。这是绑定当前账号、模块、声明和准入代的 64 位小写十六进制字符串，不能代替授权、应用契约或文档修订。提交时使用上次读取的原值；首次写入也检查修订。同修订并发提交至多一个成功。`409 settings-conflict` 或超时先重读再由用户决定，不自动覆盖。`404 not-found` 表示在线模块没有设置声明，`503 service-unavailable` 表示模块不可用；无效字段或值返回 `422 validation-error`，重复键返回 `400 invalid-json`。不要将设置值放进 URL、日志、其他用户的缓存或授权请求。

设置在处理器**领取**时取快照（含显式重试），在 App **每次业务调用**时取快照。保存不会改动已领取任务、已交付调用或历史结果。设置与授权的生效时点彼此独立。

#### 处理器声明与输入确认

以下是一个尚未授权的在线处理器示例。`inputs`、`outputs`、`granted_inputs` 和 `input_confirmation_required` 都位于条目顶层；处理器没有 App 的 `enabled` 开关。

```json
{
  "modules": [{
    "id": "example.samples.text_count", "role": "processor",
    "name": "文本字符统计", "version": "0.3.0", "description": "统计短文本中的字符数",
    "inputs": [{"type":"text_note", "unformatted":true, "media_types":["text/plain"]}],
    "outputs": [{"type":"character_count", "evidence":"computed"}],
    "granted_inputs": [], "input_confirmation_required": true,
    "policy_revision": "1111111111111111111111111111111111111111111111111111111111111111"
  }]
}
```

- `inputs` 每组必有 `type`，同组取交集，组间取并集。`formats` 匹配列举的任一格式；`unformatted=true` 只接受 `format=null`，与 `formats` 互斥。二者均未限制时接受任意格式。`media_types` 匹配列举的任一媒体类型，省略时不限，包括未知媒体类型。
- `outputs` 按完整 `(type, format, evidence)` 组合匹配；省略 `format` 表示纯文本。输出声明不授予读取或写入权限。
- 在线项的 `granted_inputs` 是已确认范围与当前声明的有效交集，分组和顺序可以不同。`[]` 表示没有可用输入授权。`input_confirmation_required=true` 表示至少有一部分当前输入尚未获批，**首次未授权时也是 `true`**。已有交集仍然生效。声明收窄后只保留交集，后来再扩大也不自动恢复。

首次批准或扩大范围前，展示模块身份、版本和当前全部输入条件。只在用户明确同意后发送 `PUT /users/me/module-grants/example.samples.text_count`，两个字段必填，`confirm_inputs` 必须是布尔值 `true`，不能传自选规则：

```json
{
  "base_policy_revision": "1111111111111111111111111111111111111111111111111111111111111111",
  "confirm_inputs": true
}
```

批准后使用响应中的最新修订。只影响后续首次收件；手动处理历史原件须另行[提交任务](#新批次重试与重发)。停用处理器使用下述撤销操作，不发送 `confirm_inputs=false`。

#### 我的授权与离线撤销

下例中处理器已获准处理纯文本；App 已启用但尚未获得记录读取权限。授权项不提供在线状态、页面或可用于派单的修订。

```json
{
  "grants": [
    {
      "id": "example.samples.text_count", "role": "processor",
      "granted_inputs": [{"type":"text_note", "unformatted":true, "media_types":["text/plain"]}],
      "policy_revision": "2222222222222222222222222222222222222222222222222222222222222222"
    },
    {
      "id": "lab.probe.main", "role": "app", "enabled": true,
      "granted_permissions": [], "granted_scopes": [],
      "policy_revision": "3333333333333333333333333333333333333333333333333333333333333333"
    }
  ]
}
```

- 处理器项只在本人仍有输入授权时出现，`granted_inputs` 表示保留的授权上限。App 启用或仍保留权限时出现，即使 `enabled=false`。`granted_scopes` 是已批准的完整外发范围，离线时仍可查看。不能从在线目录缺项推断用户曾撤销授权。
- 撤销前向用户说明影响。把授权列表中该项的 `policy_revision` 原样放入 **查询参数** `base_policy_revision`，不传请求体。`404 not-found` 表示无可撤销的本人授权，`409 policy-conflict` 表示修订已变化；超时或冲突后重读授权列表，不用新修订自动重试。
- 撤销会清空该模块本人权限：处理器不能再开始新任务，已领取的尝试仍可产生记录（详见[处理任务](#处理任务)）；App 停用并清空权限及外发范围，旧资格不能再发起新的受保护操作。不会删除原件、记录、任务历史或应用私有分区，也不代表卸载模块。已合法交付的数据不能追回。

#### 应用授权与资源

`role=app` 的在线项除身份、软件版本和在线 `policy_revision` 外，还提供以下字段：

| 字段 | 客户端含义 |
|---|---|
| `enabled` | 本人是否启用；目录仅含在线项，启用不代表批准任何额外能力。 |
| `app_revision` | 稳定的契约指纹，64 个小写十六进制字符。模块 ID、软件版本、前端声明（含摘要）、导出、权限、外发声明或设置声明不同会改变指纹；个人设置值不参与，同内容重启不变。仅作相等比较及资源、调用选择，不是运行资格、用户授权或文档修订。 |
| `frontend`、`icon` | `default`、`desktop`、`phone` 中至少一项，每项含最低运行版本 `runtime`、ZIP 字节数 `size` 和小写 `sha256`。通用图标待 Tenon 支持；本版 `icon=false`，不开放旧图标路径。 |
| `exports` | 方法名 → `{permissions, scope_ids}`。空映射表示无业务方法；不存在隐式导出、页面槽位或第二层逻辑服务版本。 |
| `requested_permissions`、`egress_scopes` | 应用声明的权限和外发上限。每项外发范围有 `id`、`target`、`purpose`、`categories`，分别是标识、目标、用途和数据类别。 |
| `granted_permissions`、`granted_scopes` | 本人已批准的完整权限集合和完整外发范围。范围 ID 从各项 `id` 取得，`granted_scope_ids` 只用于写入。停用时即使保留也不生效。 |

`records.read` 允许读取本人**全部记录，含未来新增类型**，不授予下载原件、修改记录或外发权限。`raw_data.read_metadata`、`raw_data.read_content`、`model.invoke`、`data.egress`、`background.run` 分别代表元信息、原件内容、模型、指定范围外发和主动后台工作，互不推导。本阶段只实际提供 App 受控记录读取，其余声明和授权不意味着已开放对应服务。未知能力不授权。

启用时可以不授予任何额外能力。示例 `PUT /users/me/module-grants/eupho.records.main`：

```json
{
  "base_policy_revision": "4444444444444444444444444444444444444444444444444444444444444444",
  "enabled": true, "granted_permissions": [], "granted_scope_ids": []
}
```

`enabled`、`base_policy_revision`、`granted_permissions` 必填；`granted_scope_ids` 省略表示清空。提交的是**完整替换**，不是增量。权限和范围不能重复或超出声明；仅在授予 `data.egress` 时必须且可以指定非空外发范围。停用时发送 `enabled=false`，只可保留或减少原授权，不能新增。新版本扩大权限须另获确认，同 ID 外发范围改变目标、用途或类别时不继承旧批准。取消全部授权使用[离线也可用的撤销接口](#我的授权与离线撤销)。

更新成功直接返回该在线项。下例启用了 Records，`browse` 仍缺 `records.read`，修订号和归档元信息仅作结构示意：

```json
{
  "id": "eupho.records.main", "role": "app", "name": "Eupho 记录", "version": "0.1.0",
  "description": "按时间浏览自己的记录。",
  "enabled": true, "icon": false,
  "app_revision": "a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7",
  "policy_revision": "5555555555555555555555555555555555555555555555555555555555555555",
  "requested_permissions": ["records.read"], "egress_scopes": [],
  "granted_permissions": [], "granted_scopes": [],
  "frontend": {
    "default": {"runtime":"1.0", "size":21989, "sha256":"05a554a26b066abdb8e5cb6be0b3899bd57596b65b428d1c8f91804657766c23"}
  },
  "exports": {"browse":{"permissions":["records.read"], "scope_ids":[]}}
}
```

`GET /modules/{module_id}/frontends/{app_revision}/{entry}` 返回附件 `application/zip`、准确的 `Content-Length`、`X-Content-Type-Options: nosniff` 及 `Cache-Control: private, no-store`。按平台优先选专用入口，未声明才选 `default`，未提供的合法入口 `404`；不兼容、被拒或校验失败不能换入口绕过。宿主完整核对长度、SHA-256、[ZIP 安全约束](docs/development/apps.md#前端归档)再原子切换。内容相同可复用已验证的静态副本，但仍要重新取得当前应用资格。不能直接加载任意用户选择的 ZIP，也不提供任意文件路径或 Range。

保留本地草稿，重新连接后核对实例、账号、模块、授权和业务修订。指纹不变也不能复用旧上下文、授权表单或在途响应。身份不明、切号、退出或撤权时锁定相关视图，不能按名称或日期归并。

#### 应用调用及按需询问

`POST /app-calls` 使用 UTF-8 JSON。基本信封只有以下四个必填字段；宿主固定当前页面对应的 `app_id` 和 `app_revision`，不得相信页面自报身份。可选 `response_type` 为 `json`（缺省）或 `binary`。不接受旧 `service`、`version` 或未知顶层字段。

```json
{
  "app_id": "eupho.records.main",
  "app_revision": "a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7",
  "method": "browse",
  "arguments": {}
}
```

`method` 精确匹配 `exports`。`arguments` 是应用对象，内部同名字段不能覆盖可信上下文。拒绝重复键、原型污染键、过深嵌套、非有限数、超出 JS 安全整数范围的整数和非法字符串。平台不规定写入请求 ID、文档修订或业务去重。普通成功直接返回 JSON 对象；`202` 仅表示已接手，后续状态由应用表达，不使用处理器批次接口。

- **附件输入**：请求改用 `multipart/form-data`，只包含一个 UTF-8 JSON 文本字段 `metadata`（上述信封）和一个带文件名的 `file`，可为空文件。文件名不参与路由；媒体类型为不带参数的 `type/subtype`，省略按 `application/octet-stream`。不支持上传的宿主在发送前拒绝，不得静默丢弃附件。
- **二进制结果**：`response_type=binary` 时成功仅 `200`，返回原始附件、`Content-Type`、`Content-Length`、`Eupho-Content-SHA256`（小写十六进制）、`nosniff` 和 `private, no-store`；媒体类型不是可信证明。宿主核对摘要和实收字节，向注入脚本传总长度；脚本再与 `Blob.size` 比较，一致才交付。中断、截断、错摘要不得交付部分 Blob。失败仍是 `application/problem+json`，先看 HTTP 状态与预期类型，不猜文件扩展名。
- **限制**：信封最多 256 KiB，二进制输入、输出各最多 10,000,000 字节，multipart 总长度上限为文件及信封上限之和另加 16 KiB。读取请求体最多 30 秒；Core 网关另设 30 秒总期限，最多 32 次并发调用，其中最多 4 个二进制处理名额（含 multipart 读取）。满时返回 `429 overloaded`。不提供自动重放、渐进播放和断点续传。
- **业务失败**：`422 app-error` 的 `app_error` 含稳定 `code`、公开 `message` 和可选 `details`。只有这种受控分支映射为 `source=app`；其他问题为平台错误。业务文案与 `details` 不能触发宿主授权、登录或自动重试。

**一次调用的授权边界**：Core 在交付前检查本人会话、目标应用和该方法所需权限。已准入的普通操作可完成，随后停用应用或收窄授权不会将这次操作改判为策略冲突；下一次业务调用和应用新发起的受保护请求须另行准入。原会话失效或运行代改变时不再交付响应；这不保证服务端未写入。客户端已切换账号、退出或得知撤权时丢弃迟到响应，锁定相应视图，不自动重发写入。

当前方法需要但尚未获准的能力，由 Core 在转发前以 `403 permission-denied` 和可选 `permission_request` 提示：

```json
{
  "type": "https://example.com/problems/permission-denied",
  "title": "当前账号未授予所需权限", "status": 403,
  "permission_request": {
    "app_id": "eupho.records.main",
    "app_revision": "a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7",
    "policy_revision": "5555555555555555555555555555555555555555555555555555555555555555",
    "method": "browse",
    "missing_permissions": ["records.read"], "missing_scope_ids": []
  }
}
```

仅在用户明确操作时，重新核对实例、账号、应用 ID、契约指纹和在线授权修订。结合原请求和 `exports[method]` 中的 `permissions`、`scope_ids` 和范围详情，展示具体理由。用户确认后合并现有授权，按完整策略提交；取消则不改设置。没有该扩展的 `403` 不作为授权弹窗依据，不按模块文案或错误自动授权、自动重发调用。

| 情况 | 客户端处理 |
|---|---|
| `401` / `403 module-disabled` | 暂停受保护访问，锁定旧账号或已停用应用的视图及草稿。 |
| `404 not-found` / `method-not-exported` / `409 app-revision-mismatch` | 重新读取目录和页面，不复用旧调用。 |
| 授权表单 `409 policy-conflict` | 重新读取授权并由用户确认。该冲突不是应用写入结果；保留未决请求与草稿，仍能访问时先读回。 |
| `409 revision-conflict` / `request-conflict` / `generation-running` | 业务修订过期、请求标识与参数冲突或生成任务在途。保留草稿，重读内容或查询进度。 |
| `422` / `413` / `415` | 先区分业务拒绝和平台错误，再核查参数、长度和媒体类型。 |
| `429 overloaded` / `502 invalid-app-result` / `503 service-unavailable` / `504 deadline-exceeded` / 断线 | 不能据此认定未写入。先核对原业务状态，不换 ID 自动重发。 |

## 5. 列表查询

分页列表使用游标，查询条件通过显式查询参数传递。各接口列出支持的过滤条件、排序字段和默认值。

| 参数 | 约定 |
|---|---|
| `limit` | 每页最多返回的条数，默认 20，范围 1–100。 |
| `cursor` | 首次省略，后续原样传回上一页的 `next_cursor`。客户端不解析或构造游标。 |
| `sort_by`、`order` | 均可省略。默认排序字段由接口指定；`order` 取 `asc` 或 `desc`，默认 `desc`。原始数据默认按事件时间倒序（时间段取起点），同一时间以 ID 确定顺序。 |
| `start`、`end` | 按业务发生时间过滤，省略一侧表示该侧无界。两者都提供时须满足 `start < end`。改用上传时间排序不改变过滤依据。 |
| `time_match` | 时间匹配方式，默认 `overlaps`，见下表。 |

- **过滤**：不同字段取交集；支持多值的字段用重复参数取并集，如 `type=audio&type=image`。实际可选值以对应接口为准。
- **翻页**：响应只含 `items` 和 `next_cursor`，默认不返回总数。空结果为 `{"items": [], "next_cursor": null}`。以 `next_cursor` 为 `null` 判断结束，不能根据本页条数判断。
- **重新查询**：改变排序或过滤条件后从头查询。服务端校验游标适用范围和权限，拒绝无效游标，不静默回到首页。分页可能遗漏翻页期间补传的记录，不能用来保证增量同步。

### 时间范围匹配

设查询范围为 `[a, b)`，记录区间为 `[s, e)`，且 `s < e`。时间点记录在四种模式下均按 `a ≤ t < b` 判断。

| `time_match` | 区间匹配条件 |
|---|---|
| `starts_in` | 起点位于范围内：`a ≤ s < b` |
| `ends_in` | 结束事件位于范围内：`a ≤ e < b` |
| `overlaps` | 有交集：`s < b` 且 `e > a` |
| `contained_in` | 完全包含于范围内：`s ≥ a` 且 `e ≤ b` |

例如查询 `[10:00, 11:00)` 时，录音 `[10:30, 11:00)` 满足 `contained_in`，但结束事件恰在上界，不满足 `ends_in`。

## 6. 身份认证与权限

- **账号**：个人部署也使用多用户认证。首期通过用户名和密码登录；认证方式与会话签发分离。登录名 `username` 在实例内唯一，展示名 `display_name` 可重复，数据归属以永久用户 ID 为准。公开注册由实例管理员控制，默认关闭；首次初始化使用静态配置 `[initial_admin]` 的 `username` 和 `password` 创建首位管理员，不通过注册接口创建。修改该配置不会重置已有账号或密码。
- **凭据**：正式通信使用 HTTPS。登录后使用 `Authorization: Bearer <access_token>`。客户端将单个不透明令牌存入系统安全存储，不放入 URL 或日志。服务端用安全随机数签发令牌，持久化会话，只保存令牌摘要。
- **有效期**：默认 90 天，实例可配置。签发时确定 `expires_at`，以服务端时钟为准，到期即失效。使用不延长有效期，配置变更只影响新签发的令牌。首期不自动刷新，到期需重新登录。
- **设备**：`device_id` 是客户端首次运行时生成并持久保存的 UUIDv7，标识安装实例，不要求硬件标识。升级、退出和切换账号时保持不变。采集设备与上传设备可能不同，设备 ID 不能作为授权依据。
- **会话**：不限制同时登录的设备数。每个 `(user_id, device_id)` 最多有一个有效会话。登录成功时原子替换该组合的旧会话，认证失败不影响旧会话。退出时服务端撤销当前会话。首期不提供查看或撤销其他会话的客户端接口。
- **权限**：服务端从会话确定当前用户，按用户隔离读写，不能由请求指定数据归属。`is_admin` 只赋予实例管理权限；管理员通过业务 API 也只能访问自己的私人数据。管理员身份与 ID 或注册顺序无关。
- **拒绝访问**：受保护接口的 Bearer 令牌缺失、无效、过期、被撤销或被替换时统一返回 `401`，不区分原因。已认证但无操作权限返回 `403`；他人的个人资源与不存在的资源统一返回 `404`，错误类型和描述一致。

### 账号与会话接口

以下接口在 `dev0-3` 的 `normal` 模式可用。注册和登录使用 JSON 请求体；退出和查询当前用户只需 Bearer 令牌，不传用户 ID 或请求体。

| 接口 | 认证 | 请求字段 | 成功响应 |
|---|---|---|---|
| `POST /api/dev0-3/auth/register` | 无 | `username`、`password`、可选的 `display_name` | `201`，返回新建的 `User`，不签发令牌。 |
| `POST /api/dev0-3/auth/login` | 无 | `username`、`password`、`device_id` | `200`，返回 `access_token`、`expires_at` 和 `user`。 |
| `GET /api/dev0-3/users/me` | Bearer | 无 | `200`，直接返回当前 `User`，不续期。 |
| `POST /api/dev0-3/auth/logout` | Bearer | 无 | `204`，撤销当前会话，响应体为空。 |

注册、登录请求体上限为 16 KiB，超限返回 `413 content-too-large`。除注册时可省略的 `display_name` 外，以上请求字段均必填。字段不接受 `null`，注册不接受客户端指定的 `id` 或 `is_admin`。

- `username`：3–32 个 ASCII 字符，限英文字母、数字、下划线和连字符，首字符为字母或数字。注册和登录都按小写匹配，不去除空格。存储和返回小写形式，首期不支持改名。
- `password`：8–128 个 Unicode 码点，区分大小写，保留首尾空格，不截断，不强制字符组合。确认密码由客户端处理。密码和令牌不得写入日志或出现在错误响应中，包括字段校验失败时。
- `display_name`：字符串，去除首尾空白后为 1–64 个 Unicode 码点，不允许控制字符或换行。省略时用规范化后的 `username`，响应始终有值。
- `device_id`：登录客户端的安装实例 UUIDv7。注册不绑定设备；是否在注册成功后调用登录接口由客户端决定。

登录成功示例（合成数据）。三个字段都必填、不可空：`access_token` 是不透明字符串，`expires_at` 是绝对过期时间，`user` 是签发时的用户快照。

```json
{
  "access_token": "example-opaque-access-token",
  "expires_at": "2027-03-18T00:00:00.000000Z",
  "user": {
    "id": 3,
    "username": "alice",
    "display_name": "Alice",
    "is_admin": false
  }
}
```

`User` 的四个字段均必填且不可空：`id` 为实例内正整数，`username` 和 `display_name` 为字符串，`is_admin` 为布尔值。注册和查询当前用户直接返回示例中的内层对象。客户端可用 `/users/me` 核对已有令牌对应的账号、更新展示信息；实际权限由服务端逐次判定。

### 认证错误与会话恢复

错误遵循[错误处理](#3-错误处理)。表中为节省篇幅仅列出 `type` 末段，客户端比较完整 URI。

| 适用接口 | 状态 | `type` 末段 | 含义 |
|---|---|---|---|
| 注册 | `403` | `registration-disabled` | 当前实例未开放注册。关闭时不查询用户名是否已占用，`/info` 不提供注册开关。 |
| 注册 | `409` | `username-taken` | 开放注册时，规范化后的用户名已被占用。 |
| 登录 | `401` | `invalid-credentials` | 用户名或密码错误。账号不存在和密码错误的响应一致。 |
| 所有受保护接口 | `401` | `unauthorized` | 本次请求未提供有效的 Bearer 令牌。 |
| 注册、登录 | `400` | `invalid-json` | 请求体不是有效的 JSON。 |
| 注册、登录 | `422` | `validation-error` | 请求字段校验失败。 |
| 注册、登录 | `429` | `rate-limit-exceeded` | 密码处理并发已满。 |

- **密码处理并发保护**：当前开发版不按来源或时间窗口累计请求次数。每个服务进程内，注册和登录共享两个密码处理名额；名额用尽时立即返回 `429` 和 `Retry-After: 1`，客户端应至少等待 1 秒再允许用户重试。
- **注册**：公开注册只创建普通用户。超时后结果未知；之后遇到用户名冲突也不能认定上次注册成功，可提示用户尝试登录。
- **登录**：凭据错误、字段校验失败或密码处理并发已满都不撤销旧会话。超时或断连时，新令牌可能已替换旧令牌；可用旧令牌请求 `/users/me` 核验，或由用户主动重新登录。注册和登录均不自动重试。
- **退出**：收到 `204` 或当前令牌的 `401` 均可完成本地退出。离线或超时时，提示服务端会话可能仍有效，用户确认后允许仅在本地退出。清除当前登录状态和令牌，不另留令牌等待后台撤销，不影响其他设备。
- **本地数据**：退出后暂停该账号的待上传任务，保留原账号绑定、原件、回执、设备 `device_id` 和来源映射。恢复前按[服务信息与版本选择](#服务信息与版本选择)重新核对实例、协议和模式，确认 `(instance_id, user_id)` 与原任务一致。

### 实例设置

仅 `dev0-3` 提供。两项操作都要求实例管理员的有效 Bearer 令牌，缺失或无效返回 `401 unauthorized`，普通用户返回 `403 forbidden`。这里不读写[模块个人设置](#模块个人设置)、账号凭据或部署配置。

- `GET /api/dev0-3/admin/settings`：`200` 直接返回完整设置，可安全重试。
- `PUT /api/dev0-3/admin/settings`：用完整 JSON 对象一次替换三项设置，`200` 直接返回本次保存的对象。重复写入同一组值效果相同；并发时最后提交的整组生效。超时或断线后先重读核对，不自动覆盖其他管理员的更新。

以下是初始值，也是一份有效的 `PUT` 请求体。三项均必填且不可为 `null`，不接受额外字段、字符串代替数值或布尔值，也不接受浮点数代替整数。

```json
{
  "registration_enabled": false,
  "session_days": 90,
  "max_upload_bytes": 536870912
}
```

| 字段 | 类型和作用 |
|---|---|
| `registration_enabled` | 布尔值，是否允许公开注册普通账号。关闭不影响已有账号登录。 |
| `session_days` | 整数，1–3650 天，每天 24 小时。只决定新登录的有效期，不修改已有会话的 `expires_at`。 |
| `max_upload_bytes` | 整数，1–9223372036854775807 字节，限制单个[上传文件](#原始数据上传)，不限制已存文件的下载和处理。 |

设置存入实例数据库，重启后保留。提交后无需重启，两个协议版本的新注册、登录和上传请求均使用新设置。服务端在读取请求体前取一次快照，进行中的请求沿用原值，包括 multipart 总量检查、文件解析和落盘。重试属于新请求。

`PUT` 只接受 `application/json`（UTF-8），请求体上限 16 KiB。媒体类型不符返回 `415 unsupported-media-type`，超限返回 `413 content-too-large`，JSON 语法错误或重复键返回 `400 invalid-json`，字段错误返回 `422 validation-error`。校验失败不更改任何设置。

## 7. 可靠性与数据安全

### 原始数据上传

`PUT /api/dev0-3/raw-data/{raw_data_id}` 在当前账号内按原始数据 ID 保证幂等。同一 ID 在不同账号下的副本独立管理。重试沿用原 ID、原文件和[全部公共采集字段](#原始数据公共模型)，无需另设幂等键。即使本地文件已改名，也要提交最初的 `file_name`。同一副本的 `capture_note` 等采集字段一经保存不可覆盖，后续修正独立保存。上传设备、传输路径、传输头和上传时间不参与一致性判断。

**请求映射（`dev0-3`）**：使用 Bearer 令牌。`multipart/form-data` 必须恰好有以下两部分，名称区分大小写，顺序不限。客户端让 HTTP 库生成 boundary，不要手填一个缺少 boundary 的请求头。

| 部分 | 传输方式 |
|---|---|
| `metadata` | UTF-8 文本字段，**不带 `filename`**；值为[公共模型示例](#原始数据公共模型)那样的完整 JSON 对象序列化一次得到的字符串。含全部 14 个字段，`id` 与路径一致，不带 `user_id`、`uploaded_at`。部分名不是额外的采集字段。 |
| `file` | 带 `filename` 的文件部分，直接发送原始字节，不使用 Base64。传输文件名、部分的媒体类型均不覆盖采集字段。 |

文件默认上限 512 MiB（见[实例设置](#实例设置)），整个请求最多为该上限加 128 KiB。`metadata` 最多 64 KiB，部分头字段名和值合计最多 16 KiB。过大返回 `413 content-too-large`。非 multipart 返回 `415 unsupported-media-type`；缺少或重复部分、截断表单、文本编码错误返回 `400 bad-request`。`metadata` 中的 JSON 或采集字段有误返回 `422 validation-error`，以 `#/metadata` 为定位根。路径 ID 不同返回 `422 raw-data-id-mismatch`。

文件写入完成后，采集端保存字节数和 SHA-256（64 个小写十六进制字符）。摘要只覆盖原文件全部字节，不含文件名、元数据或 multipart 边界。服务端独立计算大小和摘要，校验后按字段语义比较不可变元数据，不比较 JSON 文本或额外计算元数据摘要。

| 情况 | 服务端行为 |
|---|---|
| 当前账号下无此 ID 的副本（包括删除后重建） | 校验并同步持久化后返回 `201`。不同 ID 即使内容相同也分别建档。 |
| 同一用户、同一 ID、内容和不可变元数据一致 | 确认已有数据完整、可读后返回 `200` 和原回执。并发提交最多创建一条资源。 |
| 同一用户、同一 ID、内容或不可变元数据冲突 | 返回 `409 raw-data-conflict`，拒绝覆盖。跨账号不得泄露资源或回执。 |
| 实测大小或摘要与声明不符 | 返回 `422 file-size-mismatch` 或 `422 sha256-mismatch`，保留已有数据。客户端核查本地原件和原摘要，不能直接改写摘要后重传。 |

重试或下载时如果发现已存原件缺失、不可读或摘要不符，返回 `500 stored-file-unavailable`，不自动用本次上传覆盖。客户端不得据此清理原件。其他存储或提交失败也不得作为成功处理。

**在 `normal` 模式下，只有原始内容和必要元数据均已持久化、正确关联且重启后仍可读取，才能返回 `201` 或 `200`。** 成功不以备份、冗余或后续预处理完成为前提。回执不另设 `persisted` 字段。`uploaded_at` 为当前服务器副本首次成功保存的时间，重复上传不更新，删除后重建则重新记录。

[公共模型示例](#原始数据公共模型)中 `imu.csv` 的文件回执：

```json
{
  "id": "01941f29-7c00-7a31-8d92-34a6d38c1e71",
  "file_size_bytes": 18,
  "sha256": "e4f34a396d5d1ea38c5a98f739c6f0a8df94dfec17af5fe95f26fafdc81f5a3d",
  "uploaded_at": "2026-12-17T12:00:00.000000Z"
}
```

### 超时与重试

超时表示结果未知。只有幂等或明确允许安全重试的操作才能自动重试，如 `GET` 和上述原件上传 `PUT`。模块授权和个人设置写入超时后先重读对应列表或设置，不自动换修订。注册、登录等 `POST` 以及 `PATCH` 默认不自动重试。`DELETE` 的重复请求可能返回不同状态，按具体接口处理。

| 情况 | 客户端行为 |
|---|---|
| 断网、超时、`408`、`429`、`502`、`503`、`504` | 等待网络恢复或退避重试。遵守 `Retry-After`；限制单轮次数，持续失败时提示用户。 |
| `500` | 仅有限重试，避免持续触发同一故障。 |
| `401` | 受保护请求的令牌失效时，暂停该会话的请求；重新认证并核对原实例和账号后才能恢复待上传任务。登录凭据错误和退出按[认证错误与会话恢复](#认证错误与会话恢复)处理。 |
| `400`、`403`、`404`、`409`、`413`、`422` | 默认不原样自动重试，按接口说明处理原因。 |

各端按请求类型和运行环境选择超时、退避间隔与次数。网络故障不等于凭据失效。

### 副本与删除

- **自动上传不是副本同步。** 只处理尚未完成的上传任务。实例或账号不匹配时暂停，不能将旧任务转给新账号。已确认完成的任务不因服务器副本消失而重新激活，客户端不自动扫描补齐缺失副本。
- **回执只证明对应的传输结果。** 手机通过传输通道将录音交给 Desktop，不代表服务器已保存。客户端先可靠保存本地原件；只有收到目标实例 `normal` 模式下原账号的真实上传成功回执，并核对 ID、文件大小和 SHA-256 一致，才可标记文件上传成功，按本地策略清理。模拟回执不得触发清理。
- **副本独立管理。** 客户端须明确区分「删除本地副本」和「删除服务器副本」。历史回执不能证明服务器现在仍持有副本；无法确认时显示状态未知。未确认上传时，即使重试耗尽或空间不足，也不得静默删除唯一副本，应提示用户，必要时暂停采集。主动删除前提示不可恢复的风险。
- **计划接口，当前未开放**：`DELETE /api/dev0-3/raw-data/{raw_data_id}` 仅删除当前账号在当前实例的副本，不联动删除本地或其他副本。发起删除的客户端应取消本机对应的待上传任务；其他设备可能仍有未完成的任务。
- **删除不禁止再次上传。** 不保留用于阻止重传的永久删除标记。用户可以沿用原 ID 主动上传；若回执丢失，其他设备的旧任务也可能在删除后自动重建副本。两种情况都按上述 `PUT` 处理。

## 8. 接口演进与兼容性

API 版本独立于软件版本。兼容意味着原客户端无需修改即可继续按原语义使用已有功能，不保证旧服务端具有后来新增的接口。版本号不标识精确的契约快照，不另设 `contract_revision`。

- **开发版 `dev{base}-{revision}`**：`base` 是所基于的正式 API 主版本号，首次发布前为 `0`。每条开发线的 `revision` 从 `1` 开始，每次协调发布破坏性变更递增一次。事先与受影响的各端确认迁移、发布顺序和回退方式，同步更新契约和测试；可直接停用旧开发版本。
- **正式版 `v{major}`**：首次正式发布使用 `/api/v1`。同一主版本保持向后兼容。基于 `v1` 开发不兼容协议时用 `dev1-1`，不覆盖 `v1`；正式发布该协议时使用 `v2`。按约定保留旧正式接口，在 OpenAPI 标记废弃并说明迁移路径，完成迁移后再按约定停用。
- **兼容扩展不改版本号**：可新增接口、响应字段或不改变默认行为的可选参数。服务端严格校验请求。客户端忽略未知响应字段，兼容未知枚举和错误类型；无法判断关键结果时不得按成功处理。
- **不兼容变更**：删除或改名、增加必填请求字段、改变类型、可空性、单位、错误标识或默认行为都需评估。即使 JSON 结构不变，削弱幂等性或持久化保证也属于破坏性变更。
