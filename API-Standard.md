# Ear HTTP API 设计规范

适用于 Ear 服务端、EarRecorder 和 EAR Desktop。当前开发协议为 `dev0-1`，尚未发布正式版。

**本分支实现范围：** `normal` 已提供注册、登录、当前用户、退出、原始数据上传、列表、详情和下载，以及[记录查询、修改和删除](#记录)。另有[处理任务](#处理任务)和[功能模块与应用](#功能模块与应用)开发入口，原始数据删除和个人数据迁移尚未开放。未配置存储的 `mock` 实例只提供健康检查、服务信息及同版契约，业务请求返回 `503 storage-not-configured`，不能用于实测业务。示例中的共享 `instance_id` 仅用于 `mock`。具体接口、字段和示例见[目标实例的 OpenAPI](CONTRIBUTING.md#查阅-api)。各端按[跨端接口契约](EAR-Engineering-Standard.md#跨端接口契约)引用本文和对应版本的接口定义；设计取舍见[决策记录](docs/DECISIONS.md)。

[路径](#1-路径与命名) · [请求与响应](#2-请求与响应) · [错误](#3-错误处理) · [数据类型](#4-通用数据类型) · [原始数据](#原始数据公共模型) · [列表查询](#5-列表查询) · [认证与权限](#6-身份认证与权限) · [可靠性](#7-可靠性与数据安全) · [兼容性](#8-接口演进与兼容性)

## 1. 路径与命名

- 业务接口使用 `/api/{version}` 前缀，实例管理接口使用 `/api/{version}/admin`，当前分别为 `/api/dev0-1` 和 `/api/dev0-1/admin`。服务信息、健康检查和文档入口（`/info`、`/health/live`、`/docs`、`/redoc`、`/openapi.json`）不加版本前缀。
- 路径使用小写英文，多个单词以连字符分隔，末尾不加 `/`。集合用复数名词或集合名词，如 `users`、`raw-data`。各类原始数据共用 `raw-data` 资源。
- 优先用 HTTP 方法表达操作：`GET` 读取，`POST` 创建或执行动作，`PUT` 向指定地址写入资源，`PATCH` 部分更新，`DELETE` 删除。原始数据的 `PUT` 受[不可变约束](#7-可靠性与数据安全)。
- JSON 字段、路径参数和查询参数使用 `snake_case`。资源自身标识为 `id`，关联字段和路径参数明确资源名，如 `device_id`、`{raw_data_id}`。

### 服务信息与版本选择

客户端在认证前调用 `GET /info`。该接口无需认证，自身保持向后兼容。以下四个字段均必填且不可为 `null`：

```json
{
  "instance_id": "019f24f4-3000-7c9d-8cfe-0c28ea8fbc24",
  "server_version": "0.6.0",
  "api_versions": ["dev0-1"],
  "mode": "mock"
}
```

- `instance_id` 标识[框架实例](#实例与个人数据)。`server_version` 是软件版本字符串，不用于判断协议兼容性。
- `api_versions` 是服务端实际支持的[版本标识](#8-接口演进与兼容性)字符串数组，顺序不代表优先级。客户端按自己的偏好从交集中选择完整标识，不按数字大小推断兼容性。无共同版本时提示不兼容，暂停业务请求，保留本地数据和待上传任务。
- `mode` 表示整个实例的运行模式，与版本号无关。只要业务接口仍可能模拟成功，实例就必须声明 `mock`；`normal` 表示遵守真实业务契约。只在 `/info` 声明，业务响应不重复标注。
- 重新连接、切换实例或恢复待上传任务前，客户端重新核对实例、版本和模式。`mock` 仅使用合成数据，客户端须明确提示。无法确认模式时不得按 `normal` 处理。服务端从 `normal` 切换至 `mock` 时不得沿用原会话。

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

| 字段 | Ear 约定 |
|---|---|
| `type` | 必填。完整 URI 是唯一的业务错误标识，末段用 `kebab-case`，不另设 `code`。 |
| `title` | 必填。同一类错误使用稳定的中文短标题。 |
| `status` | 必填。整数，与服务端发送的 HTTP 状态码一致。 |
| `detail`、`instance` | 可选。分别说明本次错误的具体原因、标识本次错误的 URI。 |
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

- 独立初始化框架时生成并持久保存 `instance_id`（UUIDv7）。重启、升级、更换访问地址、增删用户或导入导出个人数据均不改变该 ID。重新初始化用户身份体系时必须使用新的实例 ID，不能在原实例内重置用户 ID 分配历史。
- 客户端用 `(instance_id, user_id)` 识别账号并绑定待上传任务。地址、用户名或单独的用户 ID 都不足以识别原账号。`instance_id` 不能替代 HTTPS 或身份认证。
- 导入导出只迁移个人数据，不复制实例或账号。导入已有 Ear 数据时保留原始数据 ID、采集元数据和数据间的关联，归属目标实例中已认证的账号；不迁移原用户 ID、凭据、权限、会话或个人偏好。

### 原始数据公共模型

**一条原始数据 = 一个原始文件 + 14 个不可变的公共采集字段。** 采集器决定文件格式、采样频率和切片边界。每个文件独立标识、上传、重试、查询和删除。音频、GPS 等文件无需对齐时间或按序上传，协议不引入采集会话或 `capture_session_id`。

服务端负责长期存储和管理，包括部署在个人电脑上的本地服务。手机端和 Desktop 管理用户的本地副本。EarLink 只负责传输，数据身份由采集端生成，账号归属由目标服务端确定。

下表是三端共享的逻辑模型，**所有字段都要提供**，可空字段无值时显式写 `null`。路径和 multipart 映射见[原始数据上传](#原始数据上传)。

| 字段 | 类型 | 可空 | 含义 |
|---|---|---|---|
| `id` | UUIDv7 | 否 | 采集端生成的永久原始数据 ID，对应路径中的 `raw_data_id`。 |
| `type` | string | 否 | 数据的业务类型，如 `audio`、`imu`。 |
| `source_type` | string | 是 | 产生数据的设备或逻辑实体类别，如 `smart_ring`。 |
| `source_id` | UUIDv7 | 是 | 具体来源实例的标识，有值时必须提供非空的 `source_type`。 |
| `capture_device_id` | UUIDv7 | 否 | 首次将数据纳入 Ear 的客户端安装实例的 `device_id`。 |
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
- 只知道来源类别时，`source_id` 为 `null`；来源完全未知时两者均为 `null`。多个未知来源不能据此合并。例如 Desktop 首次导入旧录音时，即使不知道录音笔是哪一支，也要生成原始数据 ID，并用 Desktop 的安装 ID 填写 `capture_device_id`。

#### 采集设备与事件时间

- 转发已有 Ear 数据时，HTTP、EarLink 和跨实例迁移均保留原文件及全部采集字段。采集设备无需登录过目标服务器。上传设备由当前会话识别，不另存 `upload_device_id`。
- 每条记录都要有事件时间。外部导入无法提取可靠时间时，由用户在导入前指定。服务端拒绝缺失事件时间的数据，不以文件复制、导入或上传时间代替，不从 UUID 推算，也不另存 `captured_at`。
- 瞬时事件按 `started_at` 匹配。时间段按 `[started_at, ended_at)` 匹配。`ended_at: null` 不能表示尚未结束或终点未知。
- 批量采样文件声明采集覆盖范围。采集器保证所有样本落在范围内，允许采样中断、文件间有空档或重叠。例如每秒一次的 600 个样本从 10:00:00 到 10:09:59，覆盖 `[10:00, 10:10)`。服务端按范围[筛选文件](#时间范围匹配)，不逐条解析；命中文件不保证查询时段内一定有样本。

#### 类型、格式与采集说明

- `type` 和 `source_type` 均为开放的英文 `snake_case` 标识。来源类别不编码厂商、型号或解析规则。首期保留客户端自己的文件格式，不制定官方推荐格式，也不要求转换第三方原件。
- `format` 采用 `{命名空间}.{格式名称}.v{主版本号}`，`ear` 命名空间预留给官方。格式提供方维护说明，仅不兼容变更递增主版本；与 HTTP API、软件版本独立。历史文件沿用原标识。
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
  "format": "earrecorder.imu.v1",
  "file_size_bytes": 18,
  "sha256": "e4f34a396d5d1ea38c5a98f739c6f0a8df94dfec17af5fe95f26fafdc81f5a3d",
  "capture_note": "采集时戒指佩戴在左手食指。"
}
```

### 原始数据读取

均需 Bearer 令牌，按当前账号隔离。以下 `GET` 可从头重试。单条资源不存在或不属于当前账号均返回 `404 not-found`。

| 方法与路径 | `200` 响应 |
|---|---|
| `GET /api/dev0-1/raw-data` | 返回 `items` 和 `next_cursor`，每个元素与单条详情相同。 |
| `GET /api/dev0-1/raw-data/{raw_data_id}` | 返回 14 个采集字段，另加 `user_id` 和 `uploaded_at`，无下载地址或服务器内部路径。 |
| `GET /api/dev0-1/raw-data/{raw_data_id}/file` | 返回原件全部字节，不转码，不支持断点续传。文件名与媒体声明从详情读取。下载端须核对字节数与 SHA-256，网络中断不能按成功处理。 |

列表支持 `type`（可重复）、`source_type`、`source_id`、`capture_device_id` 及下表参数。`sort_by` 取 `started_at`（默认）或 `uploaded_at`，同一时刻按 ID 同向排序。游标绑定实例、账号、筛选条件和排序，可调整页长。游标无效返回 `422 invalid-cursor`，起点不早于终点返回 `422 invalid-time-range`。例如 `GET /api/dev0-1/raw-data?type=audio&type=imu&limit=20`。

### 记录

记录描述某个时刻或时间段的个人信息，独立于来源原始数据。**仅面向已登录用户，按当前账号隔离，管理员也不能借此读取他人记录。** 这不是 App 的授权通道，不向模块转交 Bearer。仅本分支增加这些操作，不能从版本号推断旧实例也支持。`404` 不等于成功获取空列表。

| 方法与路径 | 正常结果 |
|---|---|
| `GET /api/dev0-1/records` | `200`，`items` 为完整记录，`next_cursor` 非空时继续翻页。 |
| `GET /api/dev0-1/records/{record_id}` | `200`，返回一条完整记录。 |
| `PATCH /api/dev0-1/records/{record_id}?base_revision=…` | `200`，返回修改后的完整记录及新修订。 |
| `DELETE /api/dev0-1/records/{record_id}?base_revision=…` | `204`，只删除当前记录，无响应体，不可撤销。 |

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
  "producer": "ear.core.main",
  "producer_version": "0.2.0",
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
- `producer`、`producer_version`：最初生产模块 ID 和版本字符串，用户编辑不改变。可空 `processing_id` 为处理批次 UUIDv7，不是任务状态；基础记录为 `null`。
- `type`：开放的 `snake_case` 类型，最多 64 字符，保留 `base`。`evidence` 描述当前内容：`observed` 直接观察、`computed` 确定性计算、`inferred` 推断、`user_stated` 用户陈述或修改。它不是置信度或真实性背书。
- `content`：非空、非全空白的纯文本，禁 NUL，最多 64 KiB UTF-8。`format` 与 `data` 要么均为 `null`，要么为不可变格式名（`命名空间.名称.v主版本号`）和 JSON 对象。不了解格式时仍可显示正文，不能把正文当作代码或 HTML。
- `revision`：服务端生成的 UUIDv7 写入修订，仅用于相等比较，不推断时间或先后。首次交付的冲突规则待两端联调复核。

#### 查询与刷新

除[通用列表参数](#5-列表查询)外，可用 `raw_data_id`、`processing_id`、`producer`、`producer_version`、`type`（可重复）、`evidence`、`format` 精确过滤，`created_after`、`updated_after` 严格晚于指定绝对时间。均可省略。`sort_by` 取 `started_at`（默认）、`created_at` 或 `updated_at`，同值按记录 ID 同向排序。例：`GET /api/dev0-1/records?start=2026-12-16T16:00:00Z&end=2026-12-17T16:00:00Z&type=base&limit=20`。

`GET` 可重试。游标绑定资源、实例、账号、排序及过滤条件，`422 invalid-cursor` 时重新取第一页。**不是快照或可靠增量同步。** 更新时间查询看不到删除。按所需日期取重叠区间，所有页成功后才替换该范围缓存，跨日按 ID 去重；某页失败、权限失效、实例切换均不能当作空结果。并发变化或补传可能需要再次刷新。

#### 用户修改与删除

两种写入均在查询串中传一次所见的 `base_revision`。例如：

```http
PATCH /api/dev0-1/records/019b0000-0000-7000-8000-000000000001?base_revision=019b0000-0000-7000-8000-000000000002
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

以下路径均以 `/api/dev0-1` 为前缀，使用当前用户 Bearer。用户不能指定任务所属用户、领取任务、提交记录或选择任意可执行程序。第三方模块不得使用用户令牌。

**通过[模块目录与授权](#目录与授权)管理处理器。** 从 `GET /modules` 选择 `role=processor` 的条目。用 `installation_id` 读写该项授权；下表任务路径的 `processor_id` 用条目的 `id`（完整模块名），不是安装 UUID。首次启用时 `PUT /modules/{installation_id}/access` 提交 `enabled=true`、`base_policy_revision`（来自该目录项的 `policy_revision`）和空数组 `granted_permissions`、`granted_scope_ids`。以后手工提交任务使用启用后返回的 `policy_revision`，不解析、不转换。

兼容旧客户端：`GET`、`PUT /processors/{processor_id}/access` **已弃用**。旧接口只兼容对话与短录音转写，其他处理器使用 `/modules`。旧接口仍使用 `enabled` 和 UUIDv7 `policy_revision`（未设置时为 `null`），与模块接口共用同一开关。两种授权写入各自使用本接口读到的修订；只有这两个处理器的手工任务兼容旧修订。[显式切换](docs/development/task-context.md#内置处理器切换)保留安装 ID、用户开关和既有批次，交付与策略修订失效；切换入口时先重读，不沿用旧授权表单。

| 方法与相对路径 | `200` 响应和作用 |
|---|---|
| `GET /raw-data/{raw_data_id}/processing/{processor_id}` | `{"latest":null}` 表示尚无任务，否则 `latest` 是最近**创建**的批次，不是最后结束的批次。 |
| `POST /raw-data/{raw_data_id}/processing/{processor_id}` | 用户要求新批次或显式重试，返回批次当前状态；不等待解析，不等于处理成功。 |
| `GET /processing/{processing_id}` | 读取指定批次状态。可在停用后核对历史任务。 |

每个处理器独立启用，只授权处理此后首次收到的匹配原件，不是全库读取授权。用户主动重新处理可选历史来源。停用取消排队及尚未提交的执行资格，不删除记录；重新启用不会续跑旧任务。升级或启用不会自动补扫。

- `demo.speech.main`：独立安装和授权，仅匹配 `type=audio`、`format=null` 且 `media_type` 为 `audio/mp4` 或 `audio/wav` 的原件。支持单音轨 AAC-LC M4A/MP4 和 PCM16 WAV，16–48 kHz、单/双声道；要求 `ended_at` 非空，文件不超过 128 MiB 和实例上限。实际解码时长限 1–60 秒，超限不截断。读取 `GET /records?processing_id=…` 的全部页面。每条 `speech` 记录为 `demo.speech.v1` 结构化结果，`content` 来自 `data.text`，初始 `evidence=inferred`。`data.first_frame` 含、`data.after_frame` 不含，按原件归一化 16 kHz 帧计数，`data.model` 为模型标记；`data.speaker` 只在同批次的同一个 `data.window` 内有效，不能当成用户或声纹身份。全零窗允许零条，非全零窗的部分或空回复整批失败。支持编辑时请提交完整 `data` 和原修订，用户修改后为 `user_stated`。详见[授权与限制](modules/speech/README.md)。
- `demo.conversation.main`：仅当 `type=agent_conversation` 且 `format=demo.conversation.v1` 时匹配。对照片段是仅供开发的 UTF-8 JSON，最多 100 条消息。[对话处理器](docs/development/tenon.md)只接受不超过 128 KiB 的小型文本片段。超出执行器上限的匹配任务返回 `input-too-large`，不改变上传回执。Tenon 服务暂无有效绑定时任务保持排队。严格匹配[对话格式](modules/conversation/conversation_processor.py)和下例字段，拒绝重复键和消息 ID，消息时间在片段 `[started_at,ended_at)` 内。仅输出用户、助手发言，忽略工具消息；不读取本机聊天目录。请只上传合成数据。

```json
{"session_id":"synthetic","agent":"demo","timezone":"UTC","started_at":"2026-12-21T01:00:00Z","ended_at":"2026-12-21T01:01:00Z","messages":[{"id":"m1","role":"user","timestamp":"2026-12-21T01:00:01Z","content":"合成示例"}]}
```

手工 `POST` 的三个字段均必填。下例的 `policy_revision` 须换成模块实际返回值：

```json
{"request_id":"019b0000-0000-7000-8000-000000000011","policy_revision":"a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3a3","retry_processing_id":null}
```

- `request_id`：客户端为一次操作生成的新 UUIDv7；超时仅按**同账号、同路径、相同字段**原样重发。在当前授权下返回同一批次的当前状态，不重放执行。`policy_revision` 使用已启用时实际返回的值。`retry_processing_id=null` 新建批次；非空 UUIDv7 仅重试该来源、该处理器版本及同一策略修订下失败的批次，不改变批次 ID。新的显式尝试要用新的请求 ID。每个账号、来源、处理器同时最多一项排队或执行中任务。
- GET 可重试。设置开关超时先重读。`403 processor-disabled` 未启用；`403 processor-input-denied` 输入匹配但不在本人确认的范围内；`404 not-found` 未知处理器、指定本人资源不存在或不属于当前账号；`409 processor-policy-conflict` 需重新确认策略；`409 processing-conflict` 在途冲突、重试条件不符或请求 ID 复用冲突；`422 processor-mismatch` 类型或格式不匹配。参数、认证与通用错误同其他接口。不得以换 ID 自动重发来规避冲突。

批次示例（所有字段均返回）：

```json
{
  "id":"019b0000-0000-7000-8000-000000000013", "raw_data_id":"019b0000-0000-7000-8000-000000000003",
  "processor":"demo.conversation.main", "processor_version":"0.2.0", "status":"succeeded",
  "attempts":1, "result_count":1, "failure":null,
  "created_at":"2026-12-21T01:02:00.000000Z", "updated_at":"2026-12-21T01:02:01.000000Z"
}
```

`id` 对应记录的 `processing_id`，`raw_data_id` 是唯一来源；两个名称字段锁定最初模块与版本。`status` 为 `queued`、`running`、`succeeded`、`failed` 或 `cancelled`；`attempts` 为累计领取次数。`created_at` 是首次排队时间，`updated_at` 是最近状态变更时间。仅成功时 `result_count` 为提交时的非负记录数，**零条也是成功**，不含基础记录，不随后续手改和删除变化。用 `GET /records?processing_id=…` 查看当前剩余记录。

只有失败时 `failure` 为安全分类：`source-unavailable`、`input-too-large`、`invalid-input`、`processor-unavailable`、`processor-failed`、`invalid-result`、`interrupted`。Tenon 模式的 Core 周期性回收过期运行任务，不要求新任务或处理器在线；独立 HTTP 进程不执行任务。状态并非实时进度。失败、取消或过期尝试不会残留部分记录；不自动重试，原件和之前成功批次不受影响。

### 功能模块与应用

以下路径均省略 `/api/dev0-1`，使用当前用户 Bearer。先核对 `/info` 身份和 `normal` 模式；旧实例也可能支持同一版本但没有这些操作。目录、权限、页面和私有业务缓存全部按实例及账号隔离。

| 方法与相对路径 | 成功和重试 |
|---|---|
| `GET /modules` | `200 {"modules":[…]}`，完整列表按模块 ID 升序，含未启用项。正常入口筛选已启用的 App；不可用不等于已移除。 |
| `GET /modules/{installation_id}` | `200` 当前账号的单个目录项。`GET` 可重试。 |
| `PUT /modules/{installation_id}/access` | `200` 新目录项。完整替换当前账号的启用与授权设置；超时或冲突先重读。 |
| `GET /modules/{installation_id}/resources/{app_revision}/{key}` | `200` 当前交付中的静态资源。仅支持 `icon`（PNG）及 `default`、`desktop`、`phone`（JSON），没有该变体返回 404。图标在未启用时也可见，页面须启用。 |
| `POST /app-calls` | `200` 直接返回应用业务对象；`202` 仅表示应用接受任务。读取和写入都走此路由。结果未知时按具体应用的幂等保证处理。 |

#### 目录与授权

- `id` 为完整模块名，`role` 为 `app`、`processor` 或保留的 `collector`；`name` 和 `version` 为显示名及模块版本。此版支持已有参考处理器、静态登记的单处理器包和显式发布的单 App 包；未实现通用采集器安装。`installation_id` 是安装 UUIDv7，重启和连续升级保留、重装更换。`app_revision` 是交付 UUIDv7，重交付更换，不能与业务文档修订混用。
- `enabled` 是该用户的开关。`availability` 取 `available`、`partial`、`unavailable`，表示导出服务在该目标模块的绑定覆盖；它不是业务健康检查或数据许可。未连接 Tenon 时目录仍可读，业务不可用。`icon` 是是否有图标。仅应用返回 `ui`（变体到 `schema_version`、`requires`）和 `exports`（服务、版本、方法、`slots` 和 `needs`）。先按平台选择对应变体，无该变体时用 `default`，不要为绕过能力或授权错误改选其他页面。
- `requested_permissions` 为可申请权限，`granted_permissions` 为本人已批准集合。`egress_scopes` 逐项列出 ID、目标、用途和数据类别，`granted_scope_ids` 是实际批准的范围。未知能力不授权。`policy_revision` 是不透明字符串，绑定账号和交付，只比较相等；处理器的手工任务请求直接使用模块修订，见[处理任务](#处理任务)。
- `records.read` 是本账号**全部记录，含未来新增类型**，不是原件下载、修改或外发许可。`raw_data.read_metadata`、`raw_data.read_content`、`model.invoke`、`data.egress`、`background.run` 分别代表元信息、已知 ID 文件、模型、指定外发范围和主动后台工作，不互相推导。本阶段仅实际提供 App 的受控记录读取；其余为策略声明和存储，不表示已开放对应服务。

添加时可不授予任何能力；下例中修订须换成刚读取的实际值。`enabled`、`base_policy_revision` 和 `granted_permissions` 必填，`granted_scope_ids` 省略表示空集合。两个集合均不可重复、不可超出当前声明。只有授予 `data.egress` 时才必须且可以提交非空范围。

```json
{"enabled":true,"base_policy_revision":"example-policy-revision","granted_permissions":[],"granted_scope_ids":[]}
```

暂时停用应发送 `enabled=false` 和原授予；移除时应告知影响并同时清空两项集合。停用时只可减少权限，均不删除个人文档。系统级撤下是单独的管理操作。`409 policy-conflict` 后不能用最新修订静默重交旧授权。

#### 处理器声明与输入确认

`GET /modules`、单项查询和更新授权的返回中，处理器可包含以下字段。旧服务器不一定有这些字段，不能把缺失解释为已获全部输入授权。

- `processor` 是静态能力声明，包含处理服务 `service`、服务版本 `version`、输入 `inputs` 和输出 `outputs`。可选 `task_protocol` 表示处理器声明的[异步执行协议](docs/development/task-context.md)。`1.0` 使用单次提交，`1.1` 还允许同一原件的候选分块提交。分块在发布前不可见，客户端仍按原批次查询终态及分页读取全部记录；不按分块计任务、不推断进度。`availability` 只反映目标服务的兼容绑定，不证明反向调用、用户授权或处理已成功。省略协议的第三方处理器仍只[登记](docs/development/processor-registration.md)、匹配与排队，显示 `unavailable`。内置对话和转写切换后同样声明此字段；切换前的 0.1.0 只保留目录和任务历史，新 Core 不再派发旧协议。
- 可选 `context_fields` 展示受审处理器额外接收的上下文字段名。`device_capture` 仅区分是否来自手机或桌面；`scope` 为限定同账号同授权的临时复用标记。二者不作为匹配条件，不向客户端返回其任务值，不授予跨原件权限。
- `inputs` 每组必有 `type`。`formats` 取列举的任一格式；`unformatted=true` 只接受 `format=null`，不能同时给 `formats`。二者均未指定时不限格式。可选 `media_types` 只匹配列出的 MIME，省略时不限（含无媒体类型）。同组条件同时满足，组间取并集，多组命中同一处理器不重复入队。
- `outputs` 每项是完整的 `type`、`format`（缺省表示纯文本）与 `evidence` 组合。未声明组合不能拼接使用。输出定义不授予输入读取权限。
- `granted_inputs` 是该账号确认范围与当前声明的有效交集，含义同 `inputs`，分组或顺序可能不同。`enabled=false` 时不生效。`input_confirmation_required=true` 表示有新增范围待确认；首次启用前为 `false`，并不表示已授权。

首次启用前向用户展示当前声明。升级后，已有范围继续按开关生效，新增部分不自动入队，手工指定也不能绕过。新增范围确认需用户明确操作，向 `PUT /modules/{installation_id}/access` 提交最新修订和以下请求（替换示例修订）。只批准整个当前输入声明，不支持从客户端自定义规则。

```json
{"enabled":true,"base_policy_revision":"example-policy-revision","granted_permissions":[],"granted_scope_ids":[],"confirm_processor_inputs":true}
```

`confirm_processor_inputs` 可选，缺省为 `false`；应用或停用请求传 `true` 返回 422。停用再启用不会代替扩权确认。确认后使用返回的新修订，超时或 `409 policy-conflict` 后重新读取并核对，不能自动重提。没有确认意图时不发送新字段，尤其不能向旧服务器发送。确认、升级和重装均不触发历史补扫。

#### 应用调用及按需询问

请求体为 UTF-8 JSON，最多 256 KiB。下例的 UUID 和方法以当前目录与页面为准。`arguments` 只放业务字段，禁止账号、令牌、绑定、上下文或交付身份等保留字段，包括嵌套对象。写入槽 `save/delete/generate` 需 UUIDv7 `request_id`，读取槽 `index/load` 不接受该字段。仅向同一安装、当前交付和通过校验的导出组合转发，不因存在同名服务而替换目标。

```json
{
  "app_id":"ear.daily_report.main",
  "installation_id":"019b0000-0000-7000-8000-000000000031",
  "app_revision":"019b0000-0000-7000-8000-000000000032",
  "service":"ear.reports","version":"1.0","method":"generate",
  "arguments":{"date":"2026-12-21","timezone":"Asia/Shanghai","id":null,"base_revision":null,"request_id":"019b0000-0000-7000-8000-000000000033"}
}
```

方法所需能力未授予时，Core 在转发前返回 `403 permission-denied`，可带以下 `permission_request` 扩展。**仅在用户明确操作时**，客户端重新核对当前账号、安装、交付和策略修订，按目录的 `exports[].needs[method]` 和范围详情显示申请原因。不能根据应用自报错误、显示文字或收到 403 就自动授权。用户确认后合并现有授予并提交完整策略，成功后由用户决定是否继续；取消则不改策略、不调用。未携带该扩展的 403 不作为自动弹窗依据。

```json
{
  "type":"https://example.com/problems/permission-denied","title":"当前账号未授予所需权限","status":403,
  "permission_request":{
    "app_id":"ear.daily_report.main","installation_id":"019b0000-0000-7000-8000-000000000031",
    "app_revision":"019b0000-0000-7000-8000-000000000032","policy_revision":"example-policy-revision",
    "service":"ear.reports","method":"generate","missing_permissions":["records.read"],"missing_scope_ids":[]
  }
}
```

| 情况 | 客户端处理 |
|---|---|
| `401` / `403 module-disabled` | 暂停受保护访问，锁定旧账号或停用安装的视图及草稿。 |
| `404 not-found` / `method-not-exported` / `409 app-revision-mismatch` | 核对目录，不复用旧页面或改投另一个模块；重装不是原安装。 |
| `409 policy-conflict` | 应用可能已完成写入，网关在返回前复核策略或调用上下文时发现变化。按**结果未知**处理：保留原请求（含原 `request_id` 和参数）及草稿，重新核对实例、账号、目录中的安装、交付与授权。仍可访问时重读业务状态（日报用 `get` 核对 `report` 和 `generation`），否则锁定受保护内容。不要自动重新授权、换 ID 重发或覆盖。 |
| `409 revision-conflict` / `request-conflict` | 业务基准过期或同一请求标识被用于不同参数，保留草稿并重新读取；不要自动改写新基准。 |
| `422` / `413` / `415` | 检查参数、保留字段、内容长度和媒体类型。 |
| `429 overloaded` / `502 invalid-app-result` / `503 service-unavailable` / `504 deadline-exceeded` / 断线 | 请求可能已执行，保留原快照核对；不得假设没有写入，不能换新 ID 自动重发。 |

[页面与请求描述](docs/development/apps.md)使用受限的 `dated_list` 子集。读取 `app_revision` 对应的页面与契约。[个人日报](#个人日报)对新生成请求返回 `202`，客户端应重读任务状态。幂等窗口和生成方式由实际业务契约确定，网关不替所有 App 提供统一的去重保证。

#### 个人日报

本地候选版本 `ear.daily_report.main` 0.2.0，通过上面的 `POST /app-calls` 调用 `ear.reports` 1.0，无跨账号共享。业务字段从当前 [页面](modules/daily_report/report.page.json) / [导出表](modules/daily_report/package.toml) 获取。无需额外数据许可即可读取自己的日报并手工编辑；只有生成需要 `records.read`（**全部记录**），不包含模型、外发或长期后台授权。

| 方法 | `arguments` 必填字段 | 结果 |
|---|---|---|
| `list` | `start_date`、`end_date` | `200`，`dates` 仅包含已经有文档的 ISO 自然日期，升序、左闭右开、最多 366 天。 |
| `get` | `date` | `200`，返回 `report` 和独立的 `generation`；没有日报时前者为 `null`，不隐式创建。 |
| `save` | `date`、`id`、`base_revision`、`items`、`request_id` | `200`，原子保存整份有序文档。首次由创建端给出新 ID，基准为 `null`，修改必须带原 ID 和最新修订。 |
| `delete` | `date`、`id`、`base_revision`、`request_id` | `200 {"deleted":true}`。须显式确认并匹配当前对象，空数组不是删除。 |
| `generate` | `date`、`timezone`、`id`、`base_revision`、`request_id` | 新请求 `202`，不代表成功。首次 `id`、`base_revision` 均为 `null`；重新生成须匹配原 ID 及修订并确认会覆盖手改。 |

`report` 包含 `id`、`date`、`items`、`revision`、`created_at`、`updated_at`；日期按账号和自然日唯一。每项 `{id,title,content}`，ID 为独立 UUIDv7，不能复用其他对象的条目或删除过的 ID。标题非空单行纯文本，最多 120 个码点；正文为受限 Markdown 源码，最多 8192 个码点。列表上限 100 项，仍受整个请求体 256 KiB 限制。修改保留已有条目 ID；重生成成功时整篇 ID 与创建时间不变，分配新条目 ID 和新修订。不会因 Record 更新而自动覆盖日报。

```json
{"status":"running","task_id":"019b0000-0000-7000-8000-000000000045"}
```

这是接受回执。通过 `get` 主动重读，不向 Core 的处理器任务接口查询。生成中可显示原文并允许用户保存或删除；用户新写入会使旧任务失效。`generation` 可以是 `{"status":"idle"}`、上述运行对象或 `{"status":"failed","reason":"interrupted"}`。失败、没有可用记录或处理中断不清空旧日报。可展示原因包括 `no-records`、`interrupted`、`access-unavailable`、`timeout`、`input-too-large`、`generation-failed`。禁止凭错误文案推断已执行与否。

- 同日同账号同一时刻只接受一个生成任务；另一新请求返回 `409 generation-running`。`409 revision-conflict` 应保留本地输入并重新读取，不能盲目换修订提交。`429` 表示当前并发名额不足。
- `request_id` 由发起端生成。相同分区的同一写请求可在 24 小时内用原参数和原 ID 重发，异参复用返回 `409 request-conflict`。原回执先于新修订检查，但不绕过最新授权。重放 `202` 不会重跑任务，也不代表当前仍在运行；兼容升级前尚有效的旧 `200` 回执。无论回执为何，都应使用 `get` 确认当前内容。失败后确需重试由用户发起新意图。
- 请求时区使用 IANA 名称，取所选日期当地零点至下一自然日零点；切换时区不改变日期键。关闭客户端不取消已受理任务；主动退出或撤权后不能继续取得新的受保护访问。此版本仅支持[本地规则摘录](modules/daily_report/README.md)，没有自动日终生成或外部模型调用。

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

- **账号**：个人部署也使用多用户认证。首期通过用户名和密码登录；认证方式与会话签发分离。登录名 `username` 在实例内唯一，展示名 `display_name` 可重复，数据归属以永久用户 ID 为准。公开注册由实例管理员控制，默认关闭；首个管理员通过服务端交互式命令行初始化。
- **凭据**：正式通信使用 HTTPS。登录后使用 `Authorization: Bearer <access_token>`。客户端将单个不透明令牌存入系统安全存储，不放入 URL 或日志。服务端用安全随机数签发令牌，持久化会话，只保存令牌摘要。
- **有效期**：默认 90 天，实例可配置。签发时确定 `expires_at`，以服务端时钟为准，到期即失效。使用不延长有效期，配置变更只影响新签发的令牌。首期不自动刷新，到期需重新登录。
- **设备**：`device_id` 是客户端首次运行时生成并持久保存的 UUIDv7，标识安装实例，不要求硬件标识。升级、退出和切换账号时保持不变。采集设备与上传设备可能不同，设备 ID 不能作为授权依据。
- **会话**：不限制同时登录的设备数。每个 `(user_id, device_id)` 最多有一个有效会话。登录成功时原子替换该组合的旧会话，认证失败不影响旧会话。退出时服务端撤销当前会话。首期不提供查看或撤销其他会话的客户端接口。
- **权限**：服务端从会话确定当前用户，按用户隔离读写，不能由请求指定数据归属。`is_admin` 只赋予实例管理权限；管理员通过业务 API 也只能访问自己的私人数据。管理员身份与 ID 或注册顺序无关。
- **拒绝访问**：受保护接口的 Bearer 令牌缺失、无效、过期、被撤销或被替换时统一返回 `401`，不区分原因。已认证但无操作权限返回 `403`；他人的个人资源与不存在的资源统一返回 `404`，错误类型和描述一致。

### 账号与会话接口

以下接口在 `dev0-1` 的 `normal` 模式可用。注册和登录使用 JSON 请求体；退出和查询当前用户只需 Bearer 令牌，不传用户 ID 或请求体。

| 接口 | 认证 | 请求字段 | 成功响应 |
|---|---|---|---|
| `POST /api/dev0-1/auth/register` | 无 | `username`、`password`、可选的 `display_name` | `201`，返回新建的 `User`，不签发令牌。 |
| `POST /api/dev0-1/auth/login` | 无 | `username`、`password`、`device_id` | `200`，返回 `access_token`、`expires_at` 和 `user`。 |
| `GET /api/dev0-1/users/me` | Bearer | 无 | `200`，直接返回当前 `User`，不续期。 |
| `POST /api/dev0-1/auth/logout` | Bearer | 无 | `204`，撤销当前会话，响应体为空。 |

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
- **本地数据**：退出后暂停该账号的待上传任务，保留原账号绑定、原件、回执、安装 ID 和来源映射。恢复前按[服务信息与版本选择](#服务信息与版本选择)重新核对实例、协议和模式，确认 `(instance_id, user_id)` 与原任务一致。

## 7. 可靠性与数据安全

### 原始数据上传

`PUT /api/dev0-1/raw-data/{raw_data_id}` 在当前账号内按原始数据 ID 保证幂等。同一 ID 在不同账号下的副本独立管理。重试沿用原 ID、原文件和[全部公共采集字段](#原始数据公共模型)，无需另设幂等键。即使本地文件已改名，也要提交最初的 `file_name`。同一副本的 `capture_note` 等采集字段一经保存不可覆盖，后续修正独立保存。上传设备、传输路径、传输头和上传时间不参与一致性判断。

**请求映射（`dev0-1`）**：使用 Bearer 令牌。`multipart/form-data` 必须恰好有以下两部分，名称区分大小写，顺序不限。客户端让 HTTP 库生成 boundary，不要手填一个缺少 boundary 的请求头。

| 部分 | 传输方式 |
|---|---|
| `metadata` | UTF-8 文本字段，**不带 `filename`**；值为[公共模型示例](#原始数据公共模型)那样的完整 JSON 对象序列化一次得到的字符串。含全部 14 个字段，`id` 与路径一致，不带 `user_id`、`uploaded_at`。部分名不是额外的采集字段。 |
| `file` | 带 `filename` 的文件部分，直接发送原始字节，不使用 Base64。传输文件名、部分的媒体类型均不覆盖采集字段。 |

当前文件默认上限 512 MiB（实例可调），整个请求最多为该上限加 128 KiB。`metadata` 最多 64 KiB，部分头字段名和值合计最多 16 KiB。过大返回 `413 content-too-large`。非 multipart 返回 `415 unsupported-media-type`；缺少或重复部分、截断表单、文本编码错误返回 `400 bad-request`。`metadata` 中的 JSON 或采集字段有误返回 `422 validation-error`，以 `#/metadata` 为定位根。路径 ID 不同返回 `422 raw-data-id-mismatch`。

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

超时表示结果未知。只有幂等或明确允许安全重试的操作才能自动重试，如 `GET` 和上述 `PUT`。注册、登录等 `POST` 以及 `PATCH` 默认不自动重试。`DELETE` 的重复请求可能返回不同状态，按具体接口处理。

| 情况 | 客户端行为 |
|---|---|
| 断网、超时、`408`、`429`、`502`、`503`、`504` | 等待网络恢复或退避重试。遵守 `Retry-After`；限制单轮次数，持续失败时提示用户。 |
| `500` | 仅有限重试，避免持续触发同一故障。 |
| `401` | 受保护请求的令牌失效时，暂停该会话的请求；重新认证并核对原实例和账号后才能恢复待上传任务。登录凭据错误和退出按[认证错误与会话恢复](#认证错误与会话恢复)处理。 |
| `400`、`403`、`404`、`409`、`413`、`422` | 默认不原样自动重试，按接口说明处理原因。 |

各端按请求类型和运行环境选择超时、退避间隔与次数。网络故障不等于凭据失效。

### 副本与删除

- **自动上传不是副本同步。** 只处理尚未完成的上传任务。实例或账号不匹配时暂停，不能将旧任务转给新账号。已确认完成的任务不因服务器副本消失而重新激活，客户端不自动扫描补齐缺失副本。
- **回执只证明对应的传输结果。** 手机通过 EarLink 将录音交给 Desktop，不代表服务器已保存。客户端先可靠保存本地原件；只有收到目标实例 `normal` 模式下原账号的真实上传成功回执，并核对 ID、文件大小和 SHA-256 一致，才可标记文件上传成功，按本地策略清理。模拟回执不得触发清理。
- **副本独立管理。** 客户端须明确区分「删除本地副本」和「删除服务器副本」。历史回执不能证明服务器现在仍持有副本；无法确认时显示状态未知。未确认上传时，即使重试耗尽或空间不足，也不得静默删除唯一副本，应提示用户，必要时暂停采集。主动删除前提示不可恢复的风险。
- **计划接口，当前未开放**：`DELETE /api/dev0-1/raw-data/{raw_data_id}` 仅删除当前账号在当前实例的副本，不联动删除本地或其他副本。发起删除的客户端应取消本机对应的待上传任务；其他设备可能仍有未完成的任务。
- **删除不禁止再次上传。** 不保留用于阻止重传的永久删除标记。用户可以沿用原 ID 主动上传；若回执丢失，其他设备的旧任务也可能在删除后自动重建副本。两种情况都按上述 `PUT` 处理。

## 8. 接口演进与兼容性

API 版本独立于软件版本。兼容意味着原客户端无需修改即可继续按原语义使用已有功能，不保证旧服务端具有后来新增的接口。版本号不标识精确的契约快照，不另设 `contract_revision`。

- **开发版 `dev{base}-{revision}`**：`base` 是所基于的正式 API 主版本号，首次发布前为 `0`。每条开发线的 `revision` 从 `1` 开始，每次协调发布破坏性变更递增一次。事先与受影响的各端确认迁移、发布顺序和回退方式，同步更新契约和测试；可直接停用旧开发版本。
- **正式版 `v{major}`**：首次正式发布使用 `/api/v1`。同一主版本保持向后兼容。基于 `v1` 开发不兼容协议时用 `dev1-1`，不覆盖 `v1`；正式发布该协议时使用 `v2`。按约定保留旧正式接口，在 OpenAPI 标记废弃并说明迁移路径，完成迁移后再按约定停用。
- **兼容扩展不改版本号**：可新增接口、响应字段或不改变默认行为的可选参数。服务端严格校验请求。客户端忽略未知响应字段，兼容未知枚举和错误类型；无法判断关键结果时不得按成功处理。
- **不兼容变更**：删除或改名、增加必填请求字段、改变类型、可空性、单位、错误标识或默认行为都需评估。即使 JSON 结构不变，削弱幂等性或持久化保证也属于破坏性变更。
