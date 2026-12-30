# Eupho Context 3.3：在业务调用中访问本人数据和处理任务

## 按需访问 Core

需要受控数据或处理任务的业务方法才依赖 `eupho.context`。在 `requested_permissions` 和对应方法的 `permissions` 中声明所需权限。在使用新方法的应用模块清单中增加：

```toml
[[modules.requires]]
service = "eupho.context"
version = "3.3"
```

按[装配和授权示例](../guide/modules.md)核对双向服务许可和本人授权。Core 在交付 [call](app.md#一次业务调用) 前检查本次方法；缺少所需权限时不交付。只在应用顶层声明权限，不会让其他方法也收到 `user_context`。不要用 `subject` 或客户端参数替代这个临时句柄。

## 方法与权限

每个方法都**必须**传本次 `user_context`。下表仅列其余业务参数，不接受额外字段。仅使用 Core 从父调用确定的本人身份；不接收 `user_id`、Bearer 或路径。方法之间不继承权限，即使用户已经授予应用其他权限也不例外。

| 方法 | 还需传入 | 本方法所需权限 | 返回 |
|---|---|---|---|
| `read_records` | `filter` | `records.read` | [记录列表](#调用-read_records)，去除 `user_id` |
| `get_record` | `record_id` | `records.read` | 本人当前记录，去除 `user_id` |
| `update_record` | `record_id`、`base_revision`、`changes`、`confirmed` | `records.read`、`records.update` | 修改后的完整记录，去除 `user_id` |
| `delete_record` | `record_id`、`base_revision`、`confirmed` | `records.delete` | 成功返回 `{}` |
| `read_record_types`、`read_record_formats` | 可选 `filter` | `records.read` | 本人[类型或格式目录](../api/records.md#类型和格式目录) |
| `get_record_format` | `format` | `records.read` | `{format, schema, template}`，限本人记录使用中的格式 |
| `record_stats` | `filter` | `records.read` | 本人记录总数及分类统计 |
| `record_histogram` | `filter` | `records.read` | 本人记录的[开始时间分布](#调用-record_histogram)（3.3 起） |
| `read_raw_data` | `filter` | `raw_data.read_metadata` | [原件元数据](../api/raw-data.md)列表，去除 `user_id` |
| `get_raw_data` | `raw_data_id` | `raw_data.read_metadata` | 单份本人原件的同一元数据，不含文件内容 |
| `open_raw_data` | `request` | `raw_data.read_content` | 通过 [Pipe 读取原件](raw-files.md)或指定的字节范围，返回该段回执 |
| `put_raw_data` | `request` | `raw_data.create` | 通过 [Pipe 上传原件](raw-files.md#用户确认后上传)，返回保存回执 |
| `raw_data_stats` | `filter` | `raw_data.read_metadata` | 本人原件统计 |
| `read_processors` | 可选 `filter` | `processing.read` | 当前[在线目录](../api/modules.md#处理器声明与输入确认)中的处理器，含 `policy_revision` 和 `granted_inputs`，不含 App 或设置值 |
| `read_processing` | `filter` | `processing.read` | [本人处理历史](../api/tasks.md)，含 `partial` 摘要，处理器离线仍可查 |
| `get_processing` | `processing_id` | `processing.read` | 批次详情；部分成功含 `partial.gaps` |
| `processing_stats` | `filter` | `processing.read` | 本人批次统计 |
| `submit_processing` | `request` | `processing.submit` | 单项新建或重试，返回该请求的批次详情，不授予查询其他历史的权限 |
| `preview_processing_batch` | `request` | `processing.read`、`raw_data.read_metadata` | 补处理、重试或重处理的候选清单，可能发现从未产生记录或任务的原件 |
| `submit_processing_batch` | `request` | `processing.read`、`raw_data.read_metadata`、`processing.submit` | 按清单顺序返回逐项受理结果 |

列表使用 `filter: {}` 表示不筛选，返回 `{items, next_cursor}`。原件和处理历史的筛选、排序与各自 HTTP 列表相同，重复参数改为数组（如 `"status":["queued","running"]`）。处理器目录仅支持 `limit` 和 `cursor`，按模块 ID 升序，游标表示上次读到的 ID，不是授权或快照。所有列表 `limit` 默认 20、范围 1–100，共用下述 768 KiB 分页规则。

记录、原件、任务的列表及[统计](../api/README.md#统计)都可以传 `filter.ids` 数组（最多 100 个 UUIDv7）；记录的 `filter.format` 可传单个格式或格式数组。空数组表示不限，其他条件仍生效。`*_stats` 只接受筛选字段和可选的 `group_by`，返回 `{total, group_by, groups, truncated}`。例如 `processing_stats` 的 `filter` 可为 `{"status":["queued","running"],"group_by":"status"}`。类型和格式目录仅接受 `limit` 和 `cursor`。

## 用户修改与删除记录

先读取单条当前记录，向用户展示所选对象。仅在用户主动修改并确认后调用 `update_record`，或明确确认不可恢复的删除后调用 `delete_record`。`confirmed` 必须是布尔值 `true`；这是应用对本次操作意图的声明，不能代替交互确认。禁止将模型输出、同步或后台计算自动标为用户陈述。与 [HTTP 修改](../api/records.md#用户修改与删除)共用修订检查、字段校验和结构化正文生成。修改会返回完整记录，所以还需读取许可；删除不返回原内容。示例：

```json
{
  "user_context": "synthetic-only",
  "record_id": "019b0000-0000-7000-8000-000000000001",
  "base_revision": "019b0000-0000-7000-8000-000000000002",
  "confirmed": true,
  "changes": {"content": "用户核对后的合成文本。"}
}
```

删除不传 `changes`。不存在、已删除或不属于本人时为 `not-found`。`record-conflict` 表示所见修订已变化；保留草稿、重读并重新确认，不能自动换修订重试。写入超时先读回；修改、删除都不改来源原件。

## 确认后发起处理

`request` 是[单项提交](../api/tasks.md#新批次重试与重发)或[批量补处理](../api/tasks.md#批量补处理)对应的 JSON 请求体，不包含身份字段。单项使用 `read_processors` 中该处理器的当前 `policy_revision`。批量预览例如：

```json
{
  "user_context": "synthetic-only",
  "request": {"processor":"example.samples.text_count", "limit": 50}
}
```

先展示本批原件、处理器和实际组合数。用户明确确认后，**用新的 `call` 和新句柄**调用 `submit_processing_batch`，默认补处理的 `request` 只带原 `items` 与 `preview_token`。对于[批量重试与重处理](../api/tasks.md#批量重试与重处理)，按 HTTP 契约在预览请求明确指定 `mode` 与所选 ID，在提交请求同时提供 `mode`、完整 `items`、`preview_token`、`confirmed: true` 和 `confirmed_count`。清单校验值防止内容被替换，不是用户点击的证明；应用负责交互确认，Core 对每项重新检查应用资格和处理器授权。不要在打开页面、授权、断线重连或刷新时自动提交。已经入队的任务由处理器独立执行，不等待完成，也不因关闭页面自动取消。

无效参数为 `invalid-input`，旧 `read_records` 保持原有错误语义。其他方法的业务拒绝采用 HTTP 问题类型末段，如 `not-found`、`invalid-cursor`、`invalid-time-range`、`processor-policy-conflict`、`processing-conflict`、`processor-disabled`、`processor-input-denied`、`processor-mismatch`、`service-unavailable`；批量项的 `error` 不等于整次 RPC 失败。会话或资格失效时停止，不交付迟到结果。超时、撤权或中途失败后可能已有提交，先查询历史；仅在确认仍可重发时复用完整原请求和原请求 ID，不能以新 ID 自动重发。

## 调用 read_records

在原 `tenon.invoke` 返回前，通过当前 Core 绑定调用 `read_records`。`parent_id` 取原 `tenon.invoke` 编号，放在 Tenon 调用参数中，不塞进业务对象。下例只展示业务参数，句柄为示意值：

```json
{
  "user_context": "synthetic-only",
  "filter": {
    "start": "2026-12-25T00:00:00Z",
    "end": "2026-12-26T00:00:00Z",
    "time_match": "starts_in",
    "exclude_type": ["base"],
    "limit": 100
  }
}
```

- 两个字段都必填，不接受额外字段。`filter` 使用[记录查询模型](../../src/eupho_core/records/models.py)，不筛选时传 `{}`。日期只筛选结果，不限制授权范围。`limit` 为 1–100，默认 20；非法筛选、游标或超出页长返回 `invalid-input`。
- 返回对象含 `items` 和 `next_cursor`，例如 `{"items":[],"next_cursor":null}`。仅返回本人记录，去除 `user_id`；`raw_data_id` 只是来源标识，不授予原件访问权。
- [筛选规则](../api/records.md#查询与刷新)与客户端相同。`type` 和 `exclude_type` 在这里传字符串数组，例如上例在分页前排除基础记录；只查某种结构化格式可传 `"format": "example.characters.v1"`。
- 页长是上限。编码结果最多 768 KiB，包含游标等开销；放不下下一条时只返回本页能容纳的完整记录，游标指向最后一条已返回记录之后。仅当首条也放不下时返回 `input-too-large`，此时缩小页长无效。**不要根据条数判断末页**：保持筛选和排序，传回非空 `next_cursor` 作为 `cursor`，直到 `next_cursor` 为 `null`。新的 `call` 必须用新的上下文。
- 早期 `eupho.context` 3.0 实现不支持 `exclude_type` 或超过 20 的页长，且整页超限会报错。依赖新行为的应用须先核对 Core 实现版本，不能仅凭服务版本判断。
- 只把业务需要的字段交给页面。不要回传、持久化、记日志或跨应用转交句柄。处理并发调用时分别保存父编号、句柄和结果，不能用全局的“当前账号”。

## 调用 record_histogram

从 3.3 起，应用可在一次[业务调用](app.md#一次业务调用)内用 `records.read` 查询本人的记录开始时间分布。沿用 `read_records` 的父调用和句柄规则。该方法只通过 Context 提供，不新增 HTTP 路由。以下示例查询五分钟，排除基础记录：

```json
{
  "user_context": "synthetic-only",
  "filter": {
    "start": "2026-12-30T08:00:00+08:00",
    "end": "2026-12-30T08:05:00+08:00",
    "interval_seconds": 60,
    "exclude_type": ["base"]
  }
}
```

```json
{
  "start": "2026-12-30T00:00:00.000000Z",
  "end": "2026-12-30T00:05:00.000000Z",
  "interval_seconds": 60,
  "total": 12,
  "counts": [0, 3, 0, 8, 1]
}
```

- `filter.start` 和 `filter.end` 必填，均为带时区的 RFC 3339 时间，结果统一为 UTC。`filter.interval_seconds` 必填，为 1–86400 的整数秒。应用按当地日历计算相邻两个零点，不要固定加 24 小时。按分钟统计时，23、24、25 小时分别返回 1380、1440、1500 个桶。
- 仅按 `started_at` 落在 `[start, end)` 内的记录计数。`time_match` 可省略或传 `starts_in`，不同于列表默认的 `overlaps`。跨日记录只在开始日计一次。其余[记录筛选条件](../api/records.md#查询与刷新)与 `read_records` 一致；不接受 `limit`、`cursor`、`order`、`sort_by` 或 `group_by`。
- `counts` 从早到晚完整返回，长度是区间时长除以间隔向上取整。下标从 0 开始，第 `i` 桶从 `start + i × interval_seconds` 开始（含），到下一桶起点或 `end` 为止（不含）。保留不足一个间隔的尾桶，空桶为 `0`。`total` 等于所有桶之和，不返回记录 ID 或正文。与另一次列表查询不共享快照。
- 起点不早于终点返回 `invalid-time-range`；超过 4096 桶、缺字段或其他非法参数返回 `invalid-input`，不分页、不截断。可缩小范围或增大间隔后重查。聚合语句限时 5 秒，数据库取消查询时返回 `service-unavailable`，父调用可能更早超时。失败不表示零条记录；重试时遵守下述调用期限。

## 判断回调是否仍然有效

1. [网关](../../src/eupho_core/gateway/calls.py)为本次调用创建上下文，最多有效 10 秒，原 RPC 结束立即失效，不可续期。首次获准操作锁定 Tenon 注入的真实运行实例。
2. 每个操作前，Core 检查实际调用模块与实例、原会话、运行代、期限、启用状态、授权修订和本方法的权限。撤权阻止下一次操作，重新授权也不能复活旧资格。资格无效返回 `permission-denied`。
3. 已准入的操作不会仅因随后撤权而回滚；交付结果时仍要核对原会话、上下文期限和运行代。登出或换绑后不能把迟到结果交给新会话或新实例。对照[网关测试](../../tests/test_apps.py)检查读取中撤权、登出及实例替换。

应用没有页面日期映射，不能凭 `generate` 名称推断受保护任务窗口，因此不开放 `begin_task`、`end_task`、`release_task`。应用自己的后台计算不会因此获得额外数据许可。处理器异步执行使用独立的[任务回调](task-context.md)，不能套用这里的父调用规则。

## 版本和回退

Core 0.20.0 提供 `eupho.context` 3.3。Tenon 按相同主版本和足够的次版本匹配，最低 3.0、3.1、3.2 的应用可以继续使用原有能力，绑定实际版本为 3.3。按所用能力声明最低版本，不硬编码完全相等的版本号：

- 3.0：`read_records`。早期实现的页长和排除筛选限制见上文。
- 3.1：原件元数据、处理器目录、任务查询与提交、默认批量补处理。
- 3.2：单条记录读取与编辑删除、记录目录与格式定义、原件内容读取与上传、分类统计、`ids` 和多格式筛选、批量 `retry` 和 `reprocess`。
- 3.3：[记录开始时间分布](#调用-record_histogram)。沿用 `records.read`，无新增权限或存储迁移。先更新 Core，再安装要求 3.3 的应用；回退至 3.2 时先换回兼容应用。

先升级 Core 和宿主的[动态权限展示](../api/modules.md#动态应用权限说明)，再启用需要新能力的应用。新增权限不自动授予；`raw_data.read_content` 曾为预留声明，原先已明确授予该项的应用可实际读取原件，升级前须复核已有授权。回退旧 Core 前在新版本撤销使用新增权限的应用授权，核对未决任务，换回兼容的应用包。存储仍为 v3，无需手工迁移。用临时账号验证旧应用读取、新回调、缺权与撤权，见[宿主验收](../verification.md#复现)。
