---
audience: human
doc-type: guide
status: proposed
---

# Ear Developer Preview 0.1 · 从 Agent 对话到记录

**这是开发预览，不是线上 API 或 Tenon SDK。** 不需要先确定最终 App 形态。先选一段已经结束的合成对话，写出独立的转换函数，再把结果交给模拟处理任务。这里不读取任何工具的本机会话目录。

## 今天可以开始的工作

1. 打开[示例对话](fixtures/conversations/basic.json)，将你熟悉的工具的**合成导出**转换成同样的消息列表。不要粘贴真实聊天、凭据、隐藏推理、工作目录或工具参数。
2. 把每个已冻结片段当作不可变的原始数据（Raw Data）。本地采集程序不必是 Tenon 模块，不直接写 Record。源会话继续增长时生成新片段，不能用旧 ID 覆盖原文件。
3. 处理器（Processor）只负责解析本次输入。以每条用户或助手消息生成一条记录（Record）为练习；这是例子，不要求所有处理器采用相同粒度。
4. 应用（App）只在获得授权后读取记录，管理自己的结果。想做搜索、日报还是其他功能可以后决定。

## 边界

- [服务端重写分支的上传契约](https://github.com/Echo-As-Record/Echo-As-Record/blob/67e7841f3cfd9ed5a6c96b4894a6e8e5b0860f5d/API-Standard.md)是 `dev0-1` 参考，不是当前 `dev` 上旧系统的手机采集协议。上传回执不证明已生成记录。
- [记录创建路径](https://github.com/Echo-As-Record/Echo-As-Record/issues/114#issuecomment-7906376316)和[记录查询说明](https://github.com/Echo-As-Record/Echo-As-Record/issues/116#issuecomment-7921644453)为新版设计；[Tenon 协议](https://github.com/Echo-As-Record/tenon-host/blob/27ae1d718047539e8373c4947db04ebae56e07b9/docs/protocol/README.md)也是草案。
- **当前阶段**：此提交先提供输入样例与开发边界。上传预演、处理器、模拟宿主、最小应用及自检将在同一 Draft PR 交付，尚不能当作可运行版本。
