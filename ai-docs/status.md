---
audience: ai
doc-type: status
based-on: 已采纳设计及远端 dev eb6d9c4 的代码、测试入口和合并记录；未核对线上实例，不含未合入的目录及收件重构
---

# 当前实现与设计差距

本页是 **`dev` `eb6d9c4` 的源码快照**，不是上线清单、排期、最终验收或新增授权。先看[设计与职责](../docs/README.md#理解架构与规则)，细节从[模块入口](../docs/README.md#按模块阅读)追到契约、源码和测试。更换基线时逐项复核，不在下方累加旧进度。

| 范围 | 代码里已有 | 不应推断为已经完成 |
|---|---|---|
| 采集、收件与预处理 | 原生录音支持网页及显式配置的手机收件；录音 worker 与旧 Ear Evidence 导入是两条路径。另有独立 GPS 收件、逆地理编码、可选 LibreChat 归档和通用时序证据提交。见[适配器](../services/adapters/README.md)、[手机协议](../docs/modules/phone-client-protocol.md)。 | 不能从有入口推断线上启用、兼容客户端已切换、真实识别验收或已补历史。通用时序证据不等同于文件收件。 |
| 存储与事件 | 内存与 PostgreSQL 后端、远程 SDK、Outbox/Relay、持久订阅、类型级权限、管理反馈、凭据及存储侧历史恢复。默认登记与显式 core 轮廓不同。见[存储接口](../services/storage/ai-docs/interface.md)。 | 不能把存储侧能力当成所有模块都已接线；旧库不会自动切换到 core 轮廓，备份回环测试也不是生产恢复演练。 |
| 归属与调度 | 声纹和 GPS 分别处理，复用归属写入方；可信 core 轮廓与持久 journal 提供远程依赖调度入口。见[归属](../services/attribution/README.md)、[依赖分析](../services/dependency/README.md)。 | 不把两条输入当作两个独立写入方；不把 `reevaluate_related` 反馈已受理、存储有历史任务接口当作调度器已自动消费这些任务。 |
| 活动提取与模型网关 | 提取模块处理活动划分、选规则、纯 Markdown 和建议；模型调用经网关，有 Octopus 与兼容 New API 的入口，结果未知有显式恢复边界。见[提取](../services/extraction/README.md)、[网关](../services/llm_gateway/README.md)。 | 不把模型回放、合成长时间线或生成动作建议写成真实识别、真实模型质量或真实外部动作已验收。 |
| API、Web 与外部动作 | Web 宿主按清单挂载「活动与笔记」「时序记录」，API 另有录音／位置入口、业务反馈和管理接口。action-v2 可由宿主显式接可信适配器。见 [API](../services/api/README.md)。 | 双结果应用不是两个服务；默认 `ear-api serve` 不注入真实外部动作适配器。管理状态不是实际进程就绪。 |
| MCP 与实验功能 | 仓库已有 `ear-mcp` stdio 入口，注册证据／人物查询和归属纠正；`habit` 也已进入仓库。见 [MCP 接入](../services/api/README.md#mcpcodex-与-claude-code)、[人物记忆](../services/habit/README.md)。 | 现有 MCP 有写工具，不等于[只读优先提案](../docs/proposals/mcp-interface.md)已采纳或已实现；人物记忆实验代码不等于生产验证。 |

## 待对齐事项从哪里查

- **设计是否已确认**：以[决策索引](../docs/decisions/mvp-confirmed-decisions.md)和[现行设计](../docs/design/design-v1.2.md)为准；候选设计走[提案索引](../docs/proposals/README.md)。不从未完成实现倒推设计已被废弃。
- **接口与权限**：用 `contracts/`、模块测试及当前源码核对。调度接口、历史分配和插件动作交接有单独边界；字段冻结、权限扩大或产品行为改变按仓库规范审核。
- **是否验证过**：用[验证与验收指南](verification.md)确定口径。小样本、隔离容器、真实模型和连续运行分别取证；没有当前证据就不要给出通过结论。
