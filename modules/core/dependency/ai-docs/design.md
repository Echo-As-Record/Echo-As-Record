---
audience: ai
doc-type: guide
based-on: 设计 v1.2 §8、信号补充 §3.4 与 §4；ear_dependency 的 service、remote、authority、domain、causal_fields、journal、secure_files 与测试；存储 scheduler_access 和统一 worker
---

# 依赖分析：调度实现与运维边界

本页说明当前实现。[依赖分析接口提案](../../../../docs/proposals/dependency-scheduler-interfaces.md)状态为 `proposed`；当前私有载荷见下表。目标以[设计 v1.2 §8](../../../../docs/design/design-v1.2.md)和[信号补充](../../../../docs/design/signals-supplement.md)为准。

## 1. 代码与接口

| 用途 | 当前实现 |
|---|---|
| 测试路径 | [`DependencyService`](../src/ear_dependency/service.py) 只接受 `MemoryClient`，须显式 `full_visibility=True`；用于进程内调度测试 |
| 远程路径 | [`RemoteDependencyService`](../src/ear_dependency/remote.py) 通过 SDK 接入存储；[`authority.py`](../src/ear_dependency/authority.py) 校验 `scheduler_state()` 与所属方状态 |
| 逐步调度 | `graph.py` 展开有界前向闭包，`causal_fields.py` 复核版本转移，`service.py` 决定是否发布及何时等待上游；业务图决定使用存储快照，远程事件受理和私有记录读取不为每次读取物化全量图 |
| 传播状态 | `domain.py` / `records.py`：`propagation_record` 里 `dependency_core_v1` 对应 `Trigger` / `Step`；`remote.py` 另写 `dependency_runtime_v1` 状态。这两个 `schema_tag` 用于模块内部；`expected_revision` 保护单次修改 |
| 传输回执 | `journal.py` / `secure_files.py`：`CommitJournal(directory, *, namespace)` 预存稳定请求，复用存储的请求 ID 重放 |

## 2. 从事件到完成

1. 只订阅 `data_changed`。先查当前状态，再查消费标记、门控和版本。原始追加、规则编辑与 `skip_history` 均被忽略；已证实的新语义对象仍检查其独立额外起因。归依赖分析的反馈只记 `feedback_not_implemented`。触发记录（含忽略或阻塞原因）与 `MarkProcessed` 同批。
2. `tick()` 先展开已知触发，再推进节点。读当前有效依赖；字段边只有被证明登记字段改变（或发生整体替代）才生效。旧版本不可用或读权限不足分别阻塞为 `causal_versions_unavailable`、`read_denied`。
3. 下游仅等待已知相关上游（包括后续轮次）。发请求前存 intent；`PublishReevaluation` 与 step 进入 `requested` 同批。所属方和 `supports_reevaluation` 从当前 registry 取得；起因在有界范围内合并并保留主、附加起因及上游请求关联。`change_description` 仅含固定短提示。
4. 用 `get_reevaluation_result` 查所属方权威结果。无变化或不适用按对应结果结算；失败、受保护或不可用会阻塞相关下游。超时标 `blocked(timeout)`，继续观察迟到的 Finish。新起因先判断是否被在途请求吸收，需另行处理的由续代保留上游屏障。重启从存储传播记录和本地待决传输恢复，限已授权范围。

两个构造器的默认限额：`max_nodes=200`、`max_records=5000`、`max_depth=64`、`max_generations=5`、`request_timeout=600` 秒。请求至多 257 个起因（含主起因）。超限失败关闭；限额与状态机以 `service.py` 为准。

### 在途读取与限额

`max_records` 限制调度所需的在途闭包，不限制保留的历史审计总量；超限仍失败关闭，不能用部分集合推进或结算。原始追加仍原子写入 `ignored/raw_append` Trigger 与 `MarkProcessed`。沿用 `Trigger`、`Step` 名称和 `dependency_core_v1` 载荷，无新增字段或迁移。

- `load()` / `tick()` / 默认 `records()`：用 `Query.where` 分别读取 open/expanded/waiting Trigger、reason 为 null 的 blocked Trigger，以及无 successor 的 pending/intent/requested/blocked Step。再用 `Query.contains(trigger_ids)` 读取未结算 Trigger 的全部 Step（含终态），按 ID 递归补齐 upstream 和 successor 链。集合去重后计入限额。done 且仍有 pending_causes 的 Step 由未结算 Trigger 恢复；timeout/failed 等 blocked Step 保持现有观察语义。
- `_expand()`：上述集合，加上对闭包内每个 target 的定点查询；扫描该 target 的无 successor Step，以一个候选保留最高 generation，包括终态。历史候选不累积到在途集合，不消耗在途预算；已有活跃输入仍用于跨根屏障。
- `_advance()` / `_followup()`：使用同一闭包，沿 successor 追到当前代；终态上游仍提供完成证据与派生原因。
- `_summarize()`：使用未结算 Trigger 的关联 Step，只统计末代；不能因过滤终态而误判空成功。
- `records(history=True)` 显式提供旧式审计读取，仍受 `max_records` 作为诊断结果条数上限约束；调度路径不调用该模式。大量历史应直接通过 SDK 分页查询。

无在途工作的 tick 固定执行 8 次过滤查询，返回 0 条传播记录，不加载 ignored/closed 历史。默认每轮最多受理 100 个事件再 tick，摊薄空轮和 1 秒轮询等待；需要更低调度延迟可显式设为 1。事件受理写批次保持不变。

规模脚本：`uv run python -m modules.core.dependency.tests.scale_raw`。使用带等值索引的合成测试存储，调用真实 `handle()` / `tick()`，每 100 个事件 tick 一次；不包含 HTTP、journal、PostgreSQL 扫描、fsync 或 NATS 成本。本次 20 万条耗时 15.931 秒，审计及 marker 均保留；四段 5 万条分别为 4.184 / 3.857 / 4.086 / 3.803 秒，每轮 8 次查询、0 条返回。实际 PostgreSQL 的 payload 过滤仍可能扫描历史行，业务图 snapshot 也仍有既有限额；此测试不能证明生产总吞吐或数据库执行时间与历史无关。

## 3. 远程启动与故障处置

- 先有[存储的严格核心轮廓及身份](../../storage/ai-docs/deployment.md)，用 `dependency` 凭据。`RemoteDependencyService(client, journal=...)` 在 `subscribe()` 前恢复未决提交；宿主交替拉取和 `tick()`。[`tools/mvp_worker.py`](../../../../tools/mvp_worker.py) 的私有 JSON 要设置 `module: "dependency"`、`consumer: "dependency.changes"`、`storage_url`、`storage_token`、稳定的 `journal_namespace` 与私有 `state_dir`。`poll_seconds` 默认 1 秒，`max_events_per_tick` 默认 100（1–100），`max_records` 默认 5000（1–10000）。Compose 使用 `EAR_MVP_DEPENDENCY_CONFIG_FILE` 指向容器 UID 10001 可读的私有 0600 文件，状态卷挂载到 `/state`；令牌仅经私有配置交付，命令行和日志使用脱敏信息。
- 权威来自 `GET /v1/scheduler/state`：校验 codec、完整覆盖、覆盖修订及所属方 `enabled` / `can_receive` / `revision`，`online` 必须为 null。每轮、每步及发布/重放前复核。覆盖或所有者可接收能力变化则阻塞。公开的 `records()` 在有界读取前后复核覆盖；旧库或覆盖被撤销报 `PermissionDenied`，其他一致性阻塞（如 `scheduler_state_changed`）报 `SchedulerBlocked`。
- `CommitUnknown` 后先用同一 `request_id`、规范化 ops 和 context 恢复，即使事件 marker 已提交。未知发布期间权威变化时保留 pending 和原请求 ID。解除阻塞时保留原 journal 和命名空间。若撤权使存储无法写入阻塞状态，将证据保留在本地。
- journal 使用当前用户私有的 0700 目录和单链接 0600 SQLite 文件，校验不跟随符号链接的祖先链和目录/文件身份；拒绝 fork 和 WAL，使用本地非阻塞文件锁。每套部署、主体、consumer 在同一主机运行单 worker，使用同一目录与命名空间。未知发布按待决传输流程恢复。

## 4. 测试与缺口

```bash
uv run pytest modules/core/dependency/tests
EAR_RUN_POSTGRES_TESTS=1 EAR_RUN_NATS_TESTS=1 uv run pytest modules/core/storage/tests/test_dependency_runtime.py
```

第二条只使用存储的隔离临时容器，规则见[存储验证说明](../../storage/ai-docs/interface.md#7-验证与已知边界)。`test_dependency_runtime.py` 覆盖回环 HTTP 的多层/汇合、权威完成、同请求重放、撤权和重启；`test_mvp_core_runtime.py` 覆盖合成核心回路。`test_plugin_chain_e2e.py` 用固定依赖分析测试驱动。生产容量、持续输入下的处理上限、全程图可串行化和多副本需分别验收。

存储已提供历史列表与请求关联 API；调度器待接入按钮反馈及纠正生效回执、历史分配和补跳、调用导出及阻塞后的自动重试。插件类型必须显式授权，自动授权见[提案 A2](../../../../docs/proposals/dependency-scheduler-interfaces.md)。若推进按钮入口，应从归属的 `feedback.py` 和归属写入代码核对当前 `subject_id` / `target_id` / `new_target_id` 等字段；依赖分析的跨模块按钮契约仍待评审。
