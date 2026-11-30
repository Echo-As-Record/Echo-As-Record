---
audience: human
doc-type: reference
based-on: 设计 v1.2 §8、信号补充 §3.4 与 §4；ear_dependency 当前代码与测试、存储严格调度接口、tools/mvp_worker.py
---

# 依赖分析模块

输入变化后找出确实过时的结果，等相关上游完成，再请求所属模块重新判断。依赖分析是“请求重新判断”事件的唯一发出方，只写自己的传播记录，不代写业务结果或插件登记。

- 目标与验收：[设计 v1.2 第 8 节](../../../docs/design/design-v1.2.md)、[信号补充](../../../docs/design/signals-supplement.md)、[工作分解 v1.2](../../../docs/design/work-breakdown-v1.2.md)
- 当前实现：[调度、持久化与测试](ai-docs/design.md)、[存储 SDK 与严格调度](../storage/ai-docs/interface.md)
- 未采纳的跨模块格式和反馈接口：[依赖分析接口提案](../../../docs/proposals/dependency-scheduler-interfaces.md)（`proposed`；不是当前私有记录格式）

## 两个入口

| 入口 | 目标与现状 |
|---|---|
| 已有数据修改或整体替代 | 已有内存测试路径与远程实时路径：先查当前状态，按历史门控筛选，等待已知相关上游，再请求所属方处理确实过时的依赖。新原始数据、规则编辑本身、`skip_history` 拦截的变化不触发重判 |
| “重新判断其他相关记录”反馈（API按钮或 MCP） | 目标见[信号补充 §6.3](../../../docs/design/signals-supplement.md#63-参考门控与多层插件链)。当前识别属于 `dependency` 的反馈后记为 `blocked` / `feedback_not_implemented`，不冒充已处理纠正联动，也不实现提案中的两种请求格式 |

## 运行边界

- 远程 worker 使用 `RemoteDependencyService` 和专用持久 journal；[统一 worker](../../../tools/mvp_worker.py)及[可选 Compose](../../../deploy/compose.mvp-workers.yaml)提供宿主。需要存储的严格核心轮廓、显式完整覆盖和可接收重判的所属方身份。覆盖不全、撤权或状态变更时阻塞，不把裁剪后的依赖图当作完整图。内存路径的 `full_visibility=True` 仅供测试，不能在远程使用。
- 依赖分析依据存储权威的完成记录推进，不以队列 marker 或事件沉默判断完成。无法核实的版本、失败或不可用的上游会阻塞相关下游；旧结果保留。请求超时后只观察迟到的完成，不盲目重发。
- `propagation_record` 目前是模块私有的版本化数据，不是对外 Schema。历史任务分配、追赶/跳过、关联 `llm_call` 的导出与统计，以及未知请求的自动重规划均未接入。每套部署只运行一个 worker；本地锁不提供跨主机协调。合成与隔离集成覆盖不等于生产验收。
