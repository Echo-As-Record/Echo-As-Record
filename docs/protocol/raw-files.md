# Eupho Context 3.2：读取和上传原件

应用在[本次业务调用](app.md#一次业务调用)中通过 `eupho.context` 回调 Core。模块声明 `pipe = true`，依赖最低 `3.2` 的 `eupho.context`，在应用及导出方法中分别声明所需权限，经本人授权后才可操作。只查列表或详情仍用[元数据接口](context.md#方法与权限)和 `raw_data.read_metadata`，无需文件权限。

| 回调 | 方法所需权限 | 创建 Pipe 的方向（相对 App） | 成功结果 |
|---|---|---|---|
| `open_raw_data` | `raw_data.read_content` | `receive` | 本次传输的位置、长度和摘要 |
| `put_raw_data` | `raw_data.create` | `send` | 保存成功的原件回执 |

## 一次传输

1. 在原 `eupho.app.call` 返回前，App 选中当前 Core 的 Context 绑定，先 `await peer.create_pipe(binding, direction)`，保留本端。不要使用外层业务附件的 Pipe，也不传路径、账号、令牌或 Base64。
2. **并发**运行本地字节流和 `peer.call(binding, method, arguments, parent=i)`，`i` 为原 `tenon.invoke` 编号。业务参数只有 `user_context` 与 `request`；在后者内传这次创建的 `pipe_id`。同一父调用最多一项未结束的原件传输，重叠返回 `overloaded`。不要等回调结果才读写，也不要等管道写完才发回调。
3. Core 以实际调用者模块和实例、服务、版本、Pipe 引用和方向向宿主领取另一端。调用资格绑定原会话、账号、方法权限、授权修订与运行代，不能凭引用跨调用、跨账号复用。即使传输零字节，也须用一次性 Pipe，写端关闭、读端读至 EOF。
4. 写端逐块写并关闭，读端逐块读取并计算大小和 SHA-256。**RPC 与字节流两者都成功**、回执与实测吻合才可采用结果。无论成功失败都关闭端点并收回并发任务；若未确认领取，App 在本次调用内限时尝试 `cancel_pipe` 撤回未领端点，不复用引用。示例见[真实宿主探针](../../tests/fixtures/app/probe.py)和 [Tenon Pipe 协议](https://github.com/eupho-project/tenon-host/blob/b2a6767ccabf648ef1b9d20d6e86dabde135858a/docs/protocol/pipe.md)。

## 读取完整原件或单范围

`request` 必填 `raw_data_id`（UUIDv7）和 `pipe_id`（宿主返回的不透明字符串）。`range` 省略或为 `null` 时取整件，字符串取值与 [HTTP 单范围下载](../api/raw-data.md#单范围下载)的 `Range` 值相同。示例取 18 字节合成原件的前 8 字节：

```json
{
  "user_context": "synthetic-only",
  "request": {
    "pipe_id": "synthetic-receive",
    "raw_data_id": "01941f29-7c00-7a31-8d92-34a6d38c1e71",
    "range": "bytes=0-7"
  }
}
```

Core 在交付前校验整份原件。返回 `file_size_bytes` 为整件长度，`offset` 是从 0 起算的首字节位置；`size` 和 `sha256` **只对应本次实际发送的字节**。完整下载时 `offset` 为 0，`size` 等于 `file_size_bytes`。不返回文件名、备注、来源或内部路径。

```json
{
  "raw_data_id": "01941f29-7c00-7a31-8d92-34a6d38c1e71",
  "file_size_bytes": 18,
  "offset": 0,
  "size": 8,
  "sha256": "c24a57d06dd145e8a8d3a09fba215892976dc8aef183a0697a8ebe4bcfa9013e"
}
```

不存在和不属于本人均为 `not-found`。范围无效或不可满足为 `range-not-satisfiable`，已存原件损坏或不可读为 `stored-file-unavailable`。失败不能把已读前缀当作成功结果。

## 用户确认后上传

先向用户展示准备导入的文件、事件时间、大小、目标账号及可能触发的处理。只在用户明确确认上传后发起调用；应用负责交互，Core 校验授权，不把声明或参数当作点击证明。不要在启动、刷新、获得授权或重连时自行上传。

`request` 只有 `pipe_id` 和 `metadata`。后者是 JSON 对象，不是编码后的字符串。使用[原始数据公共模型](../api/raw-data.md#原始数据公共模型)中除 `source_type`、`source_id`、`capture_device_id` 外的 **11 个必填字段**。`id` 由 App 为本次导入生成；来源由 [Core 分配](../api/raw-data.md#app-上传来源)，不允许用额外字段自报设备、来源或账号。示例上传 ASCII `0,0,0,1` 加一个 LF：

```json
{
  "user_context": "synthetic-only",
  "request": {
    "pipe_id": "synthetic-send",
    "metadata": {
      "id": "01941f29-7c00-7a31-8d92-34a6d38c1e74",
      "type": "imu",
      "started_at": "2026-12-17T10:00:00Z",
      "ended_at": null,
      "timezone": null,
      "file_name": "sample.csv",
      "media_type": "text/csv",
      "format": null,
      "file_size_bytes": 8,
      "sha256": "c24a57d06dd145e8a8d3a09fba215892976dc8aef183a0697a8ebe4bcfa9013e",
      "capture_note": null
    }
  }
}
```

Core 按回调开始时的实例上传上限检查声明和实收，验证 EOF、字节数和全件摘要，再按 [HTTP 上传语义](../api/raw-data.md#原始数据上传)保存。返回 `{id, file_size_bytes, sha256, uploaded_at}`；新建与同内容重发均返回首次保存的回执。首次创建基础记录，按独立的处理器授权决定是否派发任务，重发不重复创建。App 调用的外层业务附件仍有[独立限额](app.md#业务附件)。

## 失败与重试

- 未知字段或非法结构为 `invalid-input`。超限、长度错误、摘要错误和同 ID 冲突分别为 `content-too-large`、`file-size-mismatch`、`sha256-mismatch`、`raw-data-conflict`。冲突不覆盖已有副本。
- 回调不延长[原调用资格](context.md#判断回调是否仍然有效)，总时限受原调用剩余时间约束（最多 10 秒），单次 Pipe 读写最多 5 秒。Core 领取后、下载分块前、传输等待中、上传提交前与回执交付前复查授权。超时、取消、原调用提前结束、撤权或换绑会中止未完成的传输并清理临时文件。已交付的字节无法收回，已获准进入保存事务的操作不保证回滚。
- 资格失效为 `permission-denied`；管道不匹配、中断或超时可能得到 `interrupted` 或宿主调用错误。回执丢失并不证明没有保存。重新确认需重试时，使用新调用、新句柄和新 Pipe，保留原 ID、全部字段及完整原件，不以新 ID 自动重传。上传不能按范围续传。
