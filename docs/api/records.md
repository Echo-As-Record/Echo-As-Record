# 记录

[HTTP API 与通用约定](README.md)

记录描述某个时刻或时间段的个人信息，独立于来源原始数据。**仅面向已登录用户，按当前账号隔离，管理员也不能借此读取他人记录。** 这不是 App 的授权通道，不向模块转交 Bearer。`404` 不等于成功获取空列表。

| 方法与路径 | 正常结果 |
|---|---|
| `GET /api/dev0-3/records` | `200`，`items` 为完整记录，`next_cursor` 非空时继续翻页。 |
| `GET /api/dev0-3/records/{record_id}` | `200`，返回一条完整记录。 |
| `PATCH /api/dev0-3/records/{record_id}?base_revision=…` | `200`，返回修改后的完整记录及新修订。 |
| `DELETE /api/dev0-3/records/{record_id}?base_revision=…` | `204`，只删除当前记录，无响应体，不可撤销。 |

不开放直接创建。首次保存一份原始数据时，Core 在同一事务中创建一条 `base` 记录，沿用事件时间和时区，不解析文件、不复制文件名或采集说明。**重试原始数据上传只复核原件**，不覆盖已改记录，也不恢复用户删掉的记录。上传回执不是处理完成或记录仍存在的证明。后续处理器产生的零到多条记录属于独立的[处理批次](tasks.md#处理任务)，显式重处理不替换旧批次。

## 记录字段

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
- `started_at`、可空 `ended_at`：事件时刻或区间，同[原始数据的时间规则](raw-data.md#采集设备与事件时间)。可空 `timezone` 为事件发生时的 IANA 时区名。`created_at`、`updated_at`：服务端创建、最后写入的绝对时间，不作为并发写入条件。
- `producer`、`producer_version`：最初生产模块 ID 和版本字符串，用户编辑不改变。基础记录只来自 `eupho.core.main`。客户端按原值展示和筛选，不能重写生产者、格式或处理批次。可空 `processing_id` 为处理批次 UUIDv7，不是任务状态；基础记录为 `null`。
- `type`：开放的 `snake_case` 类型，最多 64 字符，保留 `base`。`evidence` 描述当前内容：`observed` 直接观察、`computed` 确定性计算、`inferred` 推断、`user_stated` 用户陈述或修改。它不是置信度或真实性背书。
- `content`：非空、非全空白的纯文本，禁 NUL，最多 64 KiB UTF-8。`format` 与 `data` 要么均为 `null`，要么为不可变格式名（`命名空间.名称.v主版本号`）和 JSON 对象。不了解格式时仍可显示正文，不能把正文当作代码或 HTML。
- `revision`：服务端生成的 UUIDv7 写入修订，仅用于相等比较，不推断时间或先后。冲突处理见[用户修改与删除](#用户修改与删除)。

## 查询与刷新

除[通用列表参数](README.md#列表查询)外，可用 `raw_data_id`、`processing_id`、`producer`、`producer_version`、`type`（可重复）、`evidence`、`format`（可重复传入至多 100 个格式，取并集）精确过滤，`created_after`、`updated_after` 严格晚于指定绝对时间。均可省略。`sort_by` 取 `started_at`（默认）、`created_at` 或 `updated_at`，同值按记录 ID 同向排序。例：`GET /api/dev0-3/records?start=2026-12-16T16:00:00Z&end=2026-12-17T16:00:00Z&type=base&limit=20`。

只看基础记录以外的所有记录，用 `GET /api/dev0-3/records?exclude_type=base&limit=100`。`exclude_type` 可省略，默认不排除；可重复传入多个类型，排除它们的并集。若同时指定 `type`，则从指定范围内排除，重叠的类型不会返回。筛选在分页前完成，不影响原始数据查询。改变排除集合须从第一页重新查询，重复值和排列顺序不影响游标。

`GET` 可重试。游标绑定资源、实例、账号、排序及过滤条件，`422 invalid-cursor` 时重新取第一页。**不是快照或可靠增量同步。** 更新时间查询看不到删除。按所需日期取重叠区间，所有页成功后才替换该范围缓存，跨日按 ID 去重；某页失败、权限失效、实例切换均不能当作空结果。并发变化或补传可能需要再次刷新。

可按[多个 ID](README.md#列表查询)筛选，或用[统计](README.md#统计)直接计数。例：`GET /api/dev0-3/records?format=example.reading.v1&format=example.reading.v2`。单个格式的旧请求不变。

## 类型和格式目录

以下读取均以本人记录为准，路径省略 `/api/dev0-3`。格式名含版本；同名不同版本分别返回。在线处理器声明的可能输出另见[在线目录](modules.md#处理器声明与输入确认)。

| 方法 | 响应 |
|---|---|
| `GET /records/types` | 本人当前存在的记录类型，包括仍有记录的 `base`。 |
| `GET /records/formats` | 本人当前存在的非空格式，不包括无格式的纯文本。 |
| `GET /record-formats/{format}` | `{format, schema, template}`，包含 [Core 支持的 Schema 子集和正文模板](../architecture/overview.md#记录格式)。仅本人有使用该格式的记录时可查，否则 `404`。 |

两个目录均返回 `{items, next_cursor}`，`items` 是去重后按名称升序排列的字符串数组；仅接受 `limit`（默认 20，1–100）和同账号同目录 `cursor`。目录游标不可用于记录列表。模板供理解格式和编辑校验，按数据对待，不执行代码；写入时以 Core 校验和生成的正文为准。

## 用户修改与删除

两种写入均在查询串中传一次所见的 `base_revision`。例如：

```http
PATCH /api/dev0-3/records/019b0000-0000-7000-8000-000000000001?base_revision=019b0000-0000-7000-8000-000000000002
Authorization: Bearer <当前用户的令牌>
Content-Type: application/json

{"content":"这段录音是合成测试样本。","ended_at":null}
```

`PATCH` 的 JSON 对象最多 512 KiB。只允许下列字段，至少传一个，省略则不变。整次修改原子提交，成功后 `evidence` 变为 `user_stated`，即使只改时间或明确确认相同文字也会更新修订。不要把后台自动处理当作用户修改。没有编辑历史。

- `started_at`、`ended_at`、`timezone`：仅后两者允许显式 `null`，分别改为瞬时或清除时区。合并后的终点若非空，必须晚于起点。
- 纯文本只改 `content`；结构化只改 `data`（完整替换对象，不做深合并），均不可传 `null`。Core 按保存的格式校验 `data` 并重新生成 `content`，不允许分别编辑两份。不了解格式时不要回写 `data`。UTF-8 紧凑 JSON 上限 256 KiB，容器最多 16 层，禁 NUL、非有限数值。格式规则见[记录格式](../architecture/overview.md#记录格式)。

| 情况 | 处理 |
|---|---|
| 无效会话 / 记录不存在或不属于该账号 | `401 unauthorized` / `404 not-found`。重复删除也返回 404。 |
| `409 record-conflict` | 修订已变化。保留草稿，重新读取，让用户确认；不要自动合并、覆盖或改用新修订删除。 |
| `422 validation-error` / `invalid-time-range` / `invalid-record-data` | 检查必填修订、字段、合并后时间、正文与结构化数据的格式限制。修正后再提交。 |
| 请求体超限或媒体类型错误 | `413 content-too-large` 或 `415 unsupported-media-type`。 |
| 超时、断线、服务错误 | 结果未知。修改时保留草稿并重读核对，不自动重发；删除可用**原修订**重试。重新读取前先确认实例和账号。 |
