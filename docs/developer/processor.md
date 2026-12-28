# 从一份原件生成记录

处理器的工作单位是一次尝试中的**一份原件**。以[文本计数练习](getting-started.md#修改文本计数)为例，模块作者决定哪些输入有意义、如何计算、何时没有结果；Core 决定数据归属、是否派单以及何时发布。

当前空应用模板不含处理器。下面只使用固定历史快照的 `text_count`，它提供 `eupho.processor` 2.0，启用 Pipe，必需 `eupho.task_context` 4.0。不要安装同一快照里的旧 App；要在当前 Core 中运行处理器，先[单独准备处理器包](testing.md#检查处理器)。

## 先声明，再处理

[历史处理器的业务文件](https://github.com/eupho-project/eupho-package-template/blob/db409b1af1ca0f43c61317741db582f3a5c0a7dc/modules/text_count/processor.py)分成三部分：`DESCRIPTION` 声明输入输出，`check_input` 在开流前判断是否适用，`process` 把实收字节转成记录。`describe({})` 的返回值如下：

```json
{
  "inputs": [{"type":"text_note", "unformatted":true, "media_types":["text/plain"]}],
  "outputs": [{"type":"character_count", "evidence":"computed"}],
  "formats": []
}
```

这里的 `unformatted` 是没有声明原件格式，不是没有 MIME 类型。如果一份 UTF-8 笔记声明了某个 `format`，即使同为 `text/plain`，也不会命中本组。文本计数的 128 KiB 上限和 UTF-8 解码要求是业务检查项，不是匹配字段。多组规则见[处理器描述](../development/role-services.md#处理器描述)。

## 从输入到候选

`start` 交来句柄和输入元数据，不提供可以任意访问的路径。入口先确认接手，再用 `eupho.task_context` 兼容绑定创建接收方向的 [Tenon Pipe](../development/live-tasks.md#单次原件流)，将引用与任务句柄一起交给 `open`。非空原件只开流一次；大文件可以边读边计算摘要，不必照搬文本计数的一次性内存读取。不要将同账号的另一份原件当成上下文。

以下是 `process` 对 `你好，Eupho` 返回的列表中的**一条记录**，不是整个 `emit` 请求。时间取自这份合成笔记，`ended_at: null` 表示时间点。

```json
{
  "type": "character_count", "evidence": "computed",
  "started_at": "2026-12-25T02:00:00Z", "ended_at": null,
  "content": "字符数：8，字节数：14"
}
```

类型说明记的是什么，`evidence` 说明怎样得到结果。纯文本的 `content` 不可全为空白，UTF-8 不超过 65536 字节。时间段必须开始早于结束。不要提交用户、来源、生产者、批次或记录 ID，不能自行生成 `base`。入口按顺序逐条 `emit`，回执只代表收到。核对整份输入并 `complete` 后，Core 才能整批发布。

## 如果其他应用还要读取数字

不要让应用解析一句中文。把希望长期复用的字段放进结构化 `data`，另给用户提供文本渲染模板。下面是替代上面 `outputs` 和 `formats` 的描述片段，保留原来的 `inputs`：

```json
{
  "outputs": [{"type":"character_count", "format":"example.characters.v1", "evidence":"computed"}],
  "formats": [{
    "name":"example.characters.v1",
    "definition":{
      "type":"object",
      "properties":{"count":{"type":"integer","minimum":0}},
      "required":["count"], "additionalProperties":false
    },
    "template":"字符数：{count}"
  }]
}
```

对应的候选改为下面的形式。**不要同时提交 `content`**。Core 会校验 `data` 并渲染出 `字符数：8`。已登记的定义和模板不会随卸载删除；需要改变它们时使用新格式名，不能覆盖历史含义。

```json
{
  "type":"character_count", "evidence":"computed",
  "started_at":"2026-12-25T02:00:00Z", "ended_at":null,
  "format":"example.characters.v1", "data":{"count":8}
}
```

## 格式约束

[格式校验和渲染](../../src/eupho_core/records/formats.py)支持 JSON Schema 2020-12 的受限子集，不执行代码或读取外部资源。

- 根为 `object`，可声明对应的 `$schema`。每个节点必须有单个 `type`，可写 `title` 和 `description`。对象支持 `properties`、由已声明字段组成的 `required`、布尔 `additionalProperties`（默认 `true`）。数组必须声明 `items`，可用 `minItems`、`maxItems`。
- 标量支持 `string`、`boolean`、`integer`、`number` 和同类型非空 `enum`。字符串可限制 `minLength`、`maxLength`，数字可限制 `minimum`、`maximum`。不支持未知关键字、引用、组合、正则和递归定义。
- 模板用 `{字段名}` 引用顶层必填标量，不支持属性、下标、格式表达式或括号转义。替换文本不二次解析，输出必须含非空白字符。定义与模板合计最多 64 KiB；定义和数据最多 16 层容器。JSON 按不转义非 ASCII 字符的紧凑 UTF-8 编码计量。

## 选择正确的结束方式

| 情况 | 处理 |
| --- | --- |
| 有正常单元也有失败单元 | 要求 4.1，用 [带覆盖摘要的 complete](../development/live-tasks.md#部分成功)；不为缺口造记录 |
| 全部单元正常但没有可报告的事件 | 成功零条，也要 `complete`。空文件不开流，交空字节摘要和长度 0 |
| 编码不支持或超过算法输入上限 | `reject`，给出稳定原因和不含原文的公开说明 |
| 计算异常或结果无效 | `fail`，不发布部分候选，不发异常栈 |
| 已交终态但回执丢失 | 不补发另一种终态；核对原批次历史 |

相同候选交两次会被当成两条。执行中用户撤权不取消已领取的尝试；停机、换绑和超时则可能中断本次尝试。只为首次收件时已满足条件的处理器自动派单，重传、授权或重启不会触发补算。消息字段、限额、管道交付和终态规则以[任务协议](../development/live-tasks.md#处理器协议与回调)为准。
