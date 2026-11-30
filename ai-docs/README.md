---
audience: ai
doc-type: guide
based-on: README.md、docs/README.md 与服务端重构 10f8d0d；本页只索引工程入口
---

# 工程文档入口

先读 [AGENTS.md](../AGENTS.md) 和[相关设计](../docs/README.md#理解架构与规则)，再按任务读取需要的工程文档。工程文档不是新需求，也不代替契约或源码。

| 我需要什么 | 去哪里 |
|---|---|
| 当前源码实现了什么、还差哪里？ | [当前实现与设计差距](status.md)；只对注明的代码基线负责，不代表部署。 |
| 实现或提交后怎样验证？ | [验证与验收指南](verification.md)；模块特殊测试见该模块 README，实际运行条件见 CI。 |
| 查某个模块的代码、命令和常见故障 | 从[模块入口表](../docs/README.md#按模块阅读)进入，再读最近的 `ai-docs/`。 |
| 确认某项行为是否已采纳 | [已确认决策](../docs/decisions/mvp-confirmed-decisions.md)和[专题索引](../docs/proposals/README.md)。 |

工程说明写代码路径、接口、运行前提、失败和恢复边界。若正在讨论的方案与已有代码不同，标为提案并说明差异；不要把开发过程、旧分支或临时验收写成永久状态。历史取证用 Git / PR / CI 的固定引用，不额外维护历史快照目录。
