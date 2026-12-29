# 处理任务

[HTTP API 与通用约定](README.md)

本页路径省略 `/api/dev0-3` 前缀，均使用当前用户 Bearer。请求和筛选条件中的 `processor` 是[在线目录](modules.md#目录与授权)中 `role=processor` 项的完整 `id`，如 `example.samples.text_count`；查历史时也可以用已知的生产者 ID。客户端不能领取任务、指定账号、提交处理结果或选择任意可执行程序。

**首次收件才自动派单。** 保存原件时，只为当时已在线、通过准入、匹配该原件且得到本人输入授权的处理器创建任务。不同处理器独立判断；同一处理器命中多条规则只建一个批次。离线、未授权或不匹配时不排队，不影响原件和基础记录的保存。重传、授权、升级、恢复在线或重启均不补扫。需要处理已上传的原件时，用户可显式请求新批次。

| 方法与相对路径 | `200` 响应和作用 |
|---|---|
| `GET /processing` | 本人全部处理批次，返回 `items` 与 `next_cursor`，包含无输出、已撤权、离线或已卸载处理器的历史。 |
| `GET /processing/{processing_id}` | 直接返回本人指定批次。两种查询都不要求处理器仍然在线或仍获授权。 |
| `POST /processing` | 按当前在线能力和授权申请新批次或重试，直接返回批次当前状态，不等待处理完成。 |

列表支持 `raw_data_id`、`processor`（三段式 Module ID）、`processor_version` 精确筛选，`status` 可重复传入取并集，`created_after` 和 `updated_after` 严格晚于给定绝对时间。`sort_by` 支持 `created_at`（默认）和 `updated_at`，同一时间按批次 ID 同向排序。`order` 默认 `desc`，`limit` 默认 20、范围 1–100；按[通用规则](README.md#列表查询)传回 `cursor`，不支持原件的事件时间筛选。分页不是快照，已知批次用详情接口核实。

- 最新创建的批次：`GET /processing?raw_data_id={原件 ID}&processor=example.samples.text_count&limit=1`。若本人有原件但没有匹配批次，返回 `{"items":[],"next_cursor":null}`。显式筛选不存在或不属于本人的原件返回 `404`，不等于空历史。
- 查询在途任务：`GET /processing?status=queued&status=running`。重试不修改首次创建时间；查询最近变更用 `sort_by=updated_at`。旧嵌套查询、提交路径及 `latest` 包装均已删除。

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

单元由处理器定义，不是记录数。区间为相对原件起点的半开整数毫秒，按起点排序；`reason` 为公开短码。无法定位的失败可没有明细，`[]` 不表示无失败；`gaps_truncated=true` 表示只保留可定位区间的前 128 项，计数仍为完整总数。字段限制见[部分成功契约](../protocol/task-context.md#部分成功)。开启旧数据通道时 `dev0-2` 同样返回 `partial`，不会映射为完整成功。摘要只在本人处理任务接口返回，不进入记录或应用回调，也不随记录修订、删除而改变。

`rejection.reason` 是模块定义的稳定短码，1–64 个 ASCII 字符，小写字母开头，其余为小写字母或数字，可用单个连字符或下划线分段。`rejection.message` 是 1–256 字符的非空白、单行公开说明，按纯文本展示，不解析成指令。`failure` 是执行分类，如 `interrupted`、`source-unavailable`、`processor-failed`、`invalid-result`。**按状态判断**，不能以短码是否相同来区分打回与失败。未知值保留原批次供核对，不当作成功。

服务失联时，未领取项取消，运行中未提交项按 `failed`、`failure=interrupted` 收尾。**本人撤权仅取消尚未领取的排队项。** `running` 从 Core 领取事务提交起算，包括等待处理器应答的时间；这些尝试可在原范围和期限内读完输入、完成计算并发布。重试和新处理都必须重新取得资格。已提交终态不会因断线、撤权或重启而重写。处理器逐条提交的候选不可直接查询；失败、取消和打回不发布部分记录。`result_count` 不含基础记录，不随后续修改或删除变化。用[记录查询](records.md#查询与刷新) `GET /records?processing_id=…` 分页查看该批次当前剩余的记录。
