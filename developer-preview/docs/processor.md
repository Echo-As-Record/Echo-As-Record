---
audience: human
doc-type: guide
status: proposed
based-on: 单任务预览实现；demo.* 名称不属于正式接口
---

# 从合成对话写出你的第一个处理器

## 1. 准备输入

把本机工具的**虚构片段**映射到[输入样例](../fixtures/conversations/basic.json)。本预览选择 UTF-8 JSON，每次一个对象，不是 JSONL。只接受 `session_id`、`agent`、`started_at`、`ended_at`、`timezone`、`messages`；单次输入最多 64 KiB、100 条消息。时间用真实事件时间的合成值，UTC `Z` 表示，精度最多 6 位小数。时区样例只覆盖 `UTC`、`Asia/Shanghai` 与未知 `null`。

| 消息字段 | 预览含义 |
|---|---|
| `id` | 在当前片段内唯一的非空字符串，不能据此保证跨片段去重 |
| `timestamp` | 落在 `[started_at, ended_at)` 内的时刻 |
| `role` | `user`、`assistant` 或仅用于过滤测试的 `tool` |
| `content` | 非空纯文本；保留 Unicode、代码块和换行 |

[输入 Schema](../schemas/example-conversation.schema.json)描述形状，消息时间范围和 ID 唯一性等由代码检查。工具消息虽然不产出记录，仍在原始文件中，**不能**把处理器过滤当作上传前脱敏。只用合成数据；不要导入内部推理、真实工具输出、工作区内容、账号凭据或私人对话。

```bash
python preview.py process --sample basic
python preview.py process --sample empty
python preview.py process --sample invalid
```

`basic` 生成四条消息记录；`empty` 返回 `no_results` 和空列表；`invalid` 应失败并返回非零退出码，不能当作空结果。`midnight` 跨上海午夜，`part1` 与 `part2` 共享会话 ID、原始数据 ID 不同，`tool` 跳过工具消息，`unicode` 保留多语言代码，`other` 是另一组账号样例。要测试自己的合成映射，可以把单个对象从 stdin 管道送入离线进程。以下是 POSIX shell 示例：

```bash
python preview.py process --synthetic-stdin < fixtures/conversations/basic.json
```

此入口每次创建新的本地试验 ID，不联网、不适用于上传重试。持续会话何时封片、消息编辑和分支如何编码、重复导出怎么识别，都不是这份格式的承诺。

## 2. 改业务，不先改通信

先运行最小示例。它读取同一片段，但只返回一条消息数量记录，说明记录粒度由处理器决定。

```bash
python preview.py process --package examples/minimal-processor --sample basic
```

接着将 `examples/conversation-processor` 复制到**同层**的 `examples/my-processor`。把新包的 `[package].id` 改成 `my_processor`，不要改服务名。试着在 [extract.py](../examples/conversation-processor/extract.py) 的 `extract` 中把 `if role == "tool":` 改成 `if role != "user":`，只保留用户消息。运行：

```bash
python preview.py process --package examples/my-processor --sample basic
```

预期结果从四条变为两条，生产者为 `demo.my_processor.main`。原始示例和自检不受影响。Python 入口借用上两级的 [runtime.py](../runtime.py)，复制到其他地方需调整导入路径；其他语言可直接实现[管道协议](protocol.md)，将入口改为 `./bin/worker` 等受信任程序。不要运行不可信包。

## 3. 与模拟宿主的交接

1. [处理器清单](../examples/conversation-processor/package.toml)声明提供 `demo.processor` 并依赖 `demo.input`，版本均为 `1.0`，Ear 扩展角色为 `processor`。
2. 初始化、就绪后，宿主经 `tenon.invoke` 下发方法 `process`，参数为 `{"task_id":"task-1"}`。处理器按绑定反向调用 `demo.input` 的 `read`，传回同一个参数，得到整个小型合成对象。不是原始文件全库查询。
3. 处理器只返回 `{"items":[...]}`。每项只包含下列五个字段，不提供用户、记录 ID、来源、生产者或批次；正文需独立可读。例子记录的是“用户说过这句话”，不对话语所述事项的真假背书。

```json
{
  "type": "conversation_message",
  "content": "用户发言：如何把书单按阅读日期排序？",
  "started_at": "2026-12-21T01:00:00.000000Z",
  "ended_at": null,
  "evidence": "observed"
}
```

4. `Lab.process` 整批检查后统一追加。`process` 命令只输出新批次，`demo` 的只读应用还能看到基础记录。对比[输出向量](../fixtures/basic.records.json)时忽略具体 `id`、`batch_id`、`updated_at`，比较来源、生产者、内容和批次关系。所有样例只演示[纯文本记录投影](../schemas/record.schema.json)，不涉及结构化 Record Format。
5. 同一个 `Lab` 内，同一账号重试相同任务返回原批次；任务 ID 改指其他来源或模块则拒绝。换任务 ID 就是显式重处理，生成新批次。不同进程或重新运行 CLI **不**共享状态。示例只演示单线程串行处理，没有持久队列或事务保证。

## 4. 从另一个进程读取结果

```bash
python preview.py demo --profile records
python preview.py demo --profile content
python preview.py demo --user beta --profile full
```

[最小 App](../examples/minimal-app/main.py) 是无界面读取探针，不是完整可安装的 UI 应用。它尝试读取当前测试账号的全部记录、列举元信息和读取指定原始文件；按[权限对照表](architecture.md)观察哪些字段不可用。想实现消息检索，可先改这个 App，对已获准读取的 `items` 做本地筛选，不要从原始数据目录绕过读取接口。
