# 处理任务

[HTTP API 与通用约定](README.md)

本页路径省略 `/api/dev0-3` 前缀，均使用当前用户 Bearer。请求和筛选条件中的 `processor` 是[在线目录](modules.md#目录与授权)中 `role=processor` 项的完整 `id`，如 `example.samples.text_count`；查历史时也可以用已知的生产者 ID。客户端不能领取任务、指定账号、提交处理结果或选择任意可执行程序。

**首次收件才自动派单。** 保存原件时，只为当时已在线、通过准入、匹配该原件且得到本人输入授权的处理器创建任务。不同处理器独立判断；同一处理器命中多条规则只建一个批次。离线、未授权或不匹配时不排队，不影响原件和基础记录的保存。重传、授权、升级、恢复在线或重启均不补扫。需要处理已上传的原件时，用户可显式请求新批次。

| 方法与相对路径 | `200` 响应和作用 |
|---|---|
| `GET /processing` | 本人全部处理批次，返回 `items` 与 `next_cursor`，包含无输出、已撤权、离线或已卸载处理器的历史。 |
| `GET /processing/stats` | 按与列表相同的条件统计本人批次，可按处理器或状态分组。 |
| `GET /processing/{processing_id}` | 直接返回本人指定批次。以上查询都不要求处理器仍然在线或仍获授权。 |
| `POST /processing` | 按当前在线能力和授权申请新批次或重试，直接返回批次当前状态，不等待处理完成。 |

列表支持 `raw_data_id`、`processor`（三段式 Module ID）、`processor_version` 精确筛选，`status` 可重复传入取并集，`created_after` 和 `updated_after` 严格晚于给定绝对时间。`sort_by` 支持 `created_at`（默认）和 `updated_at`，同一时间按批次 ID 同向排序。`order` 默认 `desc`，`limit` 默认 20、范围 1–100；按[通用规则](README.md#列表查询)传回 `cursor`，不支持原件的事件时间筛选。分页不是快照，已知批次用详情接口核实。

- 最新创建的批次：`GET /processing?raw_data_id={原件 ID}&processor=example.samples.text_count&limit=1`。若本人有原件但没有匹配批次，返回 `{"items":[],"next_cursor":null}`。显式筛选不存在或不属于本人的原件返回 `404`，不等于空历史。
- 查询在途任务：`GET /processing?status=queued&status=running`。重试不修改首次创建时间；查询最近变更用 `sort_by=updated_at`。旧嵌套查询、提交路径及 `latest` 包装均已删除。
- 核对一批已知批次：`GET /processing?ids={批次 ID 1}&ids={批次 ID 2}`。`ids` 可省略，提供时为 1–100 个 UUIDv7（含重复项），同字段取并集，与其他条件取交集。不存在或不属于本人的批次不返回。按列表排序而非输入顺序；翻页时 `ids` 允许调序、去重。Context 3.2 以数组传入，`[]` 等同省略。

同时处理多个原件时，使用[批量补处理](#批量补处理)或[批量重试与重处理](#批量重试与重处理)，不必在客户端分页求差集。

## 统计处理批次

`GET /processing/stats` 只接受上述筛选（含 `ids`），不接受 `sort_by`、`order`、`limit` 或 `cursor`。显式指定的原件不存在或不属于本人时同样返回 `404`。按批次计数，不是领取次数或结果条数。省略 `group_by` 仅返回总数，此时 `group_by=null`、`groups=[]`、`truncated=false`；也可指定 `processor` 或 `status`。例如 `GET /processing/stats?status=queued&status=running&group_by=status`：

```json
{"total":5,"group_by":"status","groups":[{"key":"queued","count":3},{"key":"running","count":2}],"truncated":false}
```

仅列非空分组，按数量降序、同数按键升序；超过 100 组只返回前 100 组并标记 `truncated=true`，`total` 仍含全部匹配批次。无匹配时 `total=0`、`groups=[]`。统计与另一次列表读取不共用快照。

## 新批次、重试与重发

`POST /processing` 请求体为 UTF-8 JSON，最多 16 KiB，五个字段均必填。`raw_data_id` 指定本人原件，`processor` 指定处理器。客户端为每次独立操作生成新的 UUIDv7 `request_id`。使用在线项最新的 `policy_revision`，不要使用[我的授权](modules.md#我的授权与离线撤销)中的撤销修订。下列修订和 ID 均为合成示例：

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

## 批次状态与打回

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

单元由处理器定义，不是记录数。区间为相对原件起点的半开整数毫秒，按起点排序；`reason` 为公开短码。无法定位的失败可没有明细，`[]` 不表示无失败；`gaps_truncated=true` 表示只保留可定位区间的前 128 项，计数仍为完整总数。字段限制见[部分成功契约](../protocol/task-context.md#部分成功)。开启旧数据通道时 `dev0-2` 同样返回 `partial`，不会映射为完整成功。摘要只在本人处理任务接口（包括[获准的 App 任务回调](../protocol/context.md#方法与权限)）返回，不进入记录，也不随记录修订、删除而改变。

`rejection.reason` 是模块定义的稳定短码，1–64 个 ASCII 字符，小写字母开头，其余为小写字母或数字，可用单个连字符或下划线分段。`rejection.message` 是 1–256 字符的非空白、单行公开说明，按纯文本展示，不解析成指令。`failure` 是执行分类，如 `interrupted`、`source-unavailable`、`processor-failed`、`invalid-result`。**按状态判断**，不能以短码是否相同来区分打回与失败。未知值保留原批次供核对，不当作成功。

服务失联时，未领取项取消，运行中未提交项按 `failed`、`failure=interrupted` 收尾。**本人撤权仅取消尚未领取的排队项。** `running` 从 Core 领取事务提交起算，包括等待处理器应答的时间；这些尝试可在原范围和期限内读完输入、完成计算并发布。重试和新处理都必须重新取得资格。已提交终态不会因断线、撤权或重启而重写。处理器逐条提交的候选不可直接查询；失败、取消和打回不发布部分记录。`result_count` 不含基础记录，不随后续修改或删除变化。用[记录查询](records.md#查询与刷新) `GET /records?processing_id=…` 分页查看该批次当前剩余的记录。

## 批量补处理

仅 `dev0-3`。先预览，向用户展示本批原件、处理器和项数，**本人确认后才提交**。省略 `mode` 始终只补处理，不修改授权，也不重试或重处理。候选按「本人原件 × 在线处理器」计数：须同时匹配当前声明和本人已批准的输入范围，且该组合从未有过任何批次。旧版本、零结果、部分成功、失败、打回、取消和在途都算已有历史。

1. `POST /processing/batch/preview`（JSON，最多 16 KiB）只读预览。可传 `{}` 或如 `{"processor":"example.samples.text_count","start":"2026-12-01T00:00:00Z","end":"2027-01-01T00:00:00Z","limit":20}`。`processor` 省略或为 `null` 时匹配所有在线处理器；指定离线或未获授权的处理器得到空清单。`start`、`end` 是原件事件时间的绝对时间边界，省略或为 `null` 表示该侧不限；时间段与 `[start,end)` 重叠，瞬时事件落在该区间内。起点不早于终点返回 `422 invalid-time-range`。`limit` 为 1–100 的整数，默认 100。
2. `200` 返回如下清单，按原件起点、原件 ID 倒序，再按处理器 ID 升序。每项有独立的 UUIDv7 `request_id` 和绑定预览时在线处理器及本人授权的 `policy_revision`。`has_more` 仅表示预览时还有其他候选，不会自动续批。`items` 为空时不提交。

```json
{
  "items": [{
    "raw_data_id": "019b0000-0000-7000-8000-000000000012",
    "processor": "example.samples.text_count",
    "request_id": "019b0000-0000-7000-8000-000000000011",
    "policy_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  }],
  "has_more": false,
  "preview_token": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
}
```

3. `POST /processing/batch`（JSON，最多 64 KiB）只回传上述 `items`（1–100 项，原顺序）和 `preview_token`，不传 `has_more`、筛选条件或 `retry_processing_id`。校验值绑定实例、账号和完整清单，不是授权凭据。格式错误返回 `422`；清单校验失败返回 `409 processing-conflict`，均不受理任何项。提交时不重新搜索候选，逐项复核当前绑定、授权和历史，独立提交。
4. `200` 按原顺序返回各项受理结果，例如：

```json
{"items":[{"request_id":"019b0000-0000-7000-8000-000000000011","processing_id":"019b0000-0000-7000-8000-000000000013","error":null}]}
```

`processing_id` 非空表示已受理或命中原回执，不表示处理成功；据此查询批次。未受理项的 `processing_id` 为 `null`，`error` 为[单项提交错误](#新批次重试与重发)的 `type` 末段，如 `processing-conflict`（已有历史或请求冲突）、`processor-policy-conflict`（修订失效）或 `service-unavailable`（已离线）。一项冲突不回滚其他项。

超时或中断时可能已有部分受理，先查历史。确认实例、账号、授权和意愿未变后，才可原样重发整份提交；已受理项不会重复排队。不要自动重试、换 ID 或循环补扫。继续下一批须重新预览并由用户再次确认。

## 批量重试与重处理

复用上面的两个 `POST` 路径、请求体上限、逐项结果和重发规则。App 通过 Context 3.2 才能使用这两种模式。用户先选**一个处理器**和 **1–100 个不重复的 UUIDv7**，不能传时间范围或 `limit`。预览不排队，只列出本人当前已授权且在线、输入匹配、没有排队或运行中批次的组合。

| `POST /processing/batch/preview` 请求 | 入选条件与确认后的效果 |
|---|---|
| `{"mode":"retry","processor":"example.samples.text_count","processing_ids":["019b0000-0000-7000-8000-000000000013"]}` | 指定批次须为该原件与处理器按创建时间、批次 ID 倒序的最新批次，状态是 `failed`，版本及本人授权策略与当前一致。只重试该批次，保留 ID 和累计领取次数。 |
| `{"mode":"reprocess","processor":"example.samples.text_count","raw_data_ids":["019b0000-0000-7000-8000-000000000012"]}` | 指定原件与处理器须已有历史，可跨版本。**创建独立新批次**，不覆盖旧结果。无历史的组合请使用默认补处理。 |

预览按选择顺序返回 `items` 和 `preview_token`，另有 `mode`、`count`（实际入选项数）、`skipped_ids`（未入选的输入 ID，不区分不存在、非本人或不符合条件）及固定为 `false` 的 `has_more`。每项比默认清单多 `processing_id`（预览时最新的批次）和 `history_revision`（历史校验值）。**展示操作、处理器、原件、对应历史批次、入选数量和跳过项。** 空清单不能提交；不得用未入选项替换，也不得把重试改成重处理。

用户明确确认本批操作和数量后，`POST /processing/batch` 原样带回 `mode`、完整有序的 `items` 和 `preview_token`，再传 `confirmed=true` 与 `confirmed_count`（须等于预览的 `count`）。例如：

```json
{
  "mode": "retry",
  "items": [{
    "raw_data_id": "019b0000-0000-7000-8000-000000000012",
    "processor": "example.samples.text_count",
    "request_id": "019b0000-0000-7000-8000-000000000011",
    "policy_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "processing_id": "019b0000-0000-7000-8000-000000000013",
    "history_revision": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
  }],
  "preview_token": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "confirmed": true,
  "confirmed_count": 1
}
```

未确认、数量不符或混用请求字段返回 `422`；不同操作的校验值不可互换，校验失败返回 `409 processing-conflict`，整份不受理。逐项复核当前在线绑定、授权和输入范围，命中原回执则不重复执行。否则，若预览后已有新批次、出现其他在途任务或重试后再次失败，该项返回 `processing-conflict`，须重新预览、确认。其他项仍可独立受理；App 调用权被撤销时停止后续项，已受理的不会回滚。
