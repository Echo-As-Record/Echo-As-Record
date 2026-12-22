---
audience: human
doc-type: guide
status: proposed
based-on: Ear D3/D4 集中评审稿 R1 与三端讨论 #116
---

# Ear · D3 / D4 设计基线 R1

**2026-12-22｜供项目负责人和三端开发者审阅。这是预览附带的设计参考，不是已发布 API。实际支持范围和运行方法见[本机联调](local.md)。**

本次要验证的是：安装一个此前未知的 App，不改客户端源码，就能在 Desktop 和 Phone 上安全地读、改、保存一份有序文档。在完成评审前，不把消息字段、时限或新增权限固化为生产规范。

## 五分钟阅读路线

1. 看下方三项高影响取舍。无需逐字段审批。
2. 对照 [个人日报页面](examples/report.page.json) 与 [排练曲单页面](examples/rehearsal.page.json)。日期字段、列表字段、服务、方法名、页面操作 ID 均不同，曲单没有生成任务。两份均采用同一受限页面模型。
3. 看 [D3 状态与 UI](D3.md) 第 3–4 节和 [D4 身份与调用](D4.md) 第 5–7 节。最重要的约束是：切换日期、临时离线、应用升级、长任务迟到和重试，均不能悄悄覆盖用户内容或切换账号。

## 建议集中审议的三项取舍

| 议题 | R1 建议 | 代价与替代边界 |
|---|---|---|
| **1. 页面通用到什么程度** | 第一版聚焦“按日、有序文档”这一种交互模型；共用 7 种基础能力，平台覆盖只做呈现差异，不改变方法、参数、权限和确认。通过部署时登记的操作用途阻止把删除伪装成页面加载 | 比自由表单更窄；排练曲单只证明可更换领域和字段，不能证明任意应用都能表达。未来增加其他模型前需新样例，不扩展为脚本语言 |
| **2. 本机持久草稿的隐私边界** | 使用受保护的本地存储。临时失联允许继续编辑已打开的草稿，注销和换号时锁定；已落盘草稿可在原账号恢复；旧交付只允许同账号同安装仍有资格时由宿主导出纯文本。明确撤销使用资格或卸载时清理对应内容；临时停用仅锁定 | 无法撤回已经复制的数据；确认永久撤销时可能失去未提交输入。主动停用、永久撤销、仅撤数据权限须区分；普通网络错误不得触发删除 |
| **3. 谁能在客户端关闭后继续工作** | 用户主动接受的一次生成限定到该次任务，关闭页面可继续，但退出登录后不得借用原会话再访问数据。定时新任务另需后台授权。在线模型外发单独核验目标、用途、类别。首版不开通未明确委托的 App 互调和通用公共数据改删 | 新增一次性执行资格的管理成本，但避免让用户为一次手动任务永久开放后台；已准入工作可能产生不可撤销的费用或外发。不是系统级网络隔离 |

**已确认的原则**：应用是普通 Tenon 模块，独立 Service/Method，无强制 `ear.app`；同安装按账号分区，功能默认停用；身份字段 `id`，身份与修订分离；读取全部记录、列举原始数据元信息、读取已知文件内容互相独立；先有原始数据再由 Core/Processor 生成记录。端侧决定视觉，支持通用描述和按端适配；不下发任意代码。日报有序总结点可独立编辑、整份保存，重新生成成功才能替换，不自动重算，不维护历史或来源依赖。

**本稿具体选择，尚未冻结**：新建端分配 UUIDv7，修改及重排不换号；并发用整份修订；生成增加临时写令牌以防“空 → 新建 → 删除 → 旧任务返回”；操作优先级与破坏性分开。去重窗口暂取 24 小时、前台刷新建议 3 秒、页面 128 KiB 等都是预览参数。暂不引入时间线跳转和图片；可独立讨论时间跳转，不把它等同于永久溯源。未定义日终调度时间、完整权限委托与可靠同步。

## 交付地图

| 需要核对的内容 | 材料 |
|---|---|
| 七种构件、条件白名单、状态、异步、能力与版本 | [D3](D3.md) · [页面 Schema](schemas/page.schema.json) · [Markdown 子集](markdown.md) |
| 用户、应用安装、上下文、权限、任务、错误、重试 | [D4](D4.md) · [请求信封 Schema](schemas/call.schema.json) |
| 两个模块如何交付 | [日报清单](examples/report.package.toml) · [曲单清单](examples/rehearsal.package.toml)；两份清单在各自独立软件包中应命名为 `package.toml`。这里只有描述和页面，无可执行文件 |
| 客户端看到什么 | [目录与导出](examples/catalog.json) · [批准与过期设置写入](examples/access.json) · [9 组请求与响应](examples/calls.json) |
| 测试驱动 | [向量说明](cases/README.md) · [交互](cases/interactions.json) · [权限及并发](cases/access.json) · [拒绝层次](cases/rejections.json) · [Markdown 语义](cases/markdown.json) |

## 验收和分工

**已做静态检查**：两个 JSON Schema 自身、两份页面和 9 个请求信封；TOML 清单与目录、方法用途和页面绑定交叉比对；22 个反例按结构 10、语义 8、网关 2、业务 2 逐个核对预期首个拒绝层级。其余 27 个交互、29 个授权与并发、20 个 Markdown 向量核对了结构和引用。合成账号、程序路径与 `.invalid` 外发目标仅供说明。

**规范本身不能证明**：真实跨端状态机、草稿落盘与恢复、页面渲染和可访问性、Markdown 解析与网络副作用、真实授权与并发、HTTPS、Tenon 进程及部署。Schema 能校验结构，不能证明权限、状态与安全语义正确。样例中的预期结果不是通过报告。

Preview 0.2 提供语义检查器与回环模拟服务，验收边界见[运行说明](local.md)；Desktop / Phone 分别用 React / Flutter 检验渲染、草稿恢复和交互。若 #116 或 Tenon 协议反馈改变边界，先标注受影响文件与反例再修订，不能把对方的建议直接变成新契约。

## 讨论与基线

- [Desktop：同一渲染器切换业务、并发与离线用例](https://github.com/Echo-As-Record/Echo-As-Record/issues/116#issuecomment-7939175421) · [Phone：窄屏、草稿恢复、Markdown 和时间线建议](https://github.com/Echo-As-Record/Echo-As-Record/issues/116#issuecomment-7947755584)。
- [服务端架构讨论](https://github.com/Echo-As-Record/Echo-As-Record/issues/116#issuecomment-7921647012) · [术语提案](https://github.com/Echo-As-Record/Echo-As-Record/pull/117) · [Tenon 补充依赖提案](https://github.com/Echo-As-Record/tenon-host/issues/10)。
- [0.1 合并基线](https://github.com/Echo-As-Record/Echo-As-Record/tree/be6da08567baf92ce802630a66cbb8bfddf1f751/developer-preview) 用于处理器开发，不是本稿 UI 或网关的实现；[重写 API 基线](https://github.com/Echo-As-Record/Echo-As-Record/blob/67e7841f3cfd9ed5a6c96b4894a6e8e5b0860f5d/API-Standard.md) 不因本稿改变。
