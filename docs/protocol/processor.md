# Eupho Processor 2.0：声明能力并接手原件

从[文本计数练习](../modules/processor.md)开始。按[标准服务与准入](services.md)声明服务，实现 `describe` 和 `start` 后再启动模块。处理器每次只处理[一份原件](../architecture/processors.md)，无权自行领取或指定数据。

模块提供 `eupho.processor` 2.0，必要依赖 `eupho.task_context`（最低 4.0，使用部分成功时最低 4.1）；Core 反向声明为可选消费者。两向各自需要管理员批准提供和消费。只使用当前绑定，不指定其他账号、来源或设备。Tenon 管理程序交付，业务服务不再接收扩展表、离线登记证明、用户令牌或文件路径。

## 处理器描述

处理器在 Ready 前确定业务能力，能力改变需重启对应模块。消费者在发现新绑定后，向该绑定调用 `describe`，参数严格为 `{}`。没有任务票据、用户身份、原件或访问凭据。对同一绑定只需探测一次；调用完成后重新核对绑定和角色，迟到结果不得沿用到新实例。调用失败或返回值无效只影响该提供者。`Ready` 本身不代表业务接入成功。

[无 SDK 双文件夹具](../../tests/fixtures/description/)的示例返回值如下。三个数组均必填；除可选的 `settings` 外，不接受其他顶层字段。

```json
{
  "inputs": [{"type":"imu", "unformatted":true}],
  "outputs": [{"type":"reading", "format":"lab.reading.v1", "evidence":"computed"}],
  "formats": [{
    "name":"lab.reading.v1",
    "definition": {
      "type":"object",
      "properties":{"count":{"type":"integer", "minimum":0}},
      "required":["count"],
      "additionalProperties":false
    },
    "template":"计数 {count}"
  }]
}
```

- `inputs`：1–128 组，只按 `type`、`formats` 或 `unformatted`、`media_types` 匹配。组间或、组内且；省略格式限制不限格式，`unformatted=true` 仅匹配无格式原件，与 `formats` 互斥。每个候选列表非空且不得重复；格式和媒体类型组合展开后总计至多 128 项，规则重复按无序候选集合判断。时长、大小、编码等处理限制不作匹配字段。
- `outputs`：1–128 个完整的 `(type, format, evidence)` 组合。纯文本的 `format` 省略或为 `null`；不得声明 `base` 或 `user_stated`。允许的证据性质是 `observed`、`computed`、`inferred`，不能交叉拼接不同组合。
- `formats`：必须为每个不同的结构化输出格式提供且只提供一份完整定义与文本模板，包括其他模块已经登记过的格式；禁止未使用的定义。纯文本处理器传 `[]`。结构约束见[格式约束](../modules/processor.md#格式约束)，登记设计见[记录格式](../architecture/overview.md#记录格式)。

Core 验证整份描述后，才可在事务中逐一核对格式。相同名称、定义和模板可复用，比较对象时忽略键顺序；不同定义或模板即拒绝整份描述，不留下部分新增格式，不覆盖历史。格式按名称排序登记，避免并发接入时以不同顺序争用。名称由模块开发者自行约定，更改定义须换新标识。卸载不删除格式。业务接入或提供者下线都不应修改原件或删除历史记录。

## 接手一次尝试

每个提供者至多一项正在分配或执行的任务，Core 合计最多 8 项。Core 调用 `start({handle,input})`。若且仅若处理器声明了个人设置，在顶层另带 `settings`，值为领取事务取得的完整快照；不传设置修订。即使排队期间已修改设置，也以领取时为准。`handle` 是本次尝试专用的不透明字符串；`input` 仅含 `type`、`format`、`media_type`、`started_at`、`ended_at`、`timezone`、`file_size_bytes`。处理器确认真实 Core 调用者和当前反向绑定后应答 `{"accepted":true}`，随后异步执行。

接手后按[任务回调](task-context.md#处理器协议与回调)读取原件、暂存候选并报告终态。不要把接手应答当作任务成功；未确认接手时不能开始读取或提交。
