---
audience: ai
doc-type: guide
based-on: 设计 v1.2 §8、信号补充 §3.4 与 §4；ear_dependency 的 service、remote、authority、domain、causal_fields、journal、secure_files 与测试；存储 scheduler_access 和统一 worker
---

# 依赖分析：调度实现与运维边界

本文只说明当前代码。原实施草案不作为规范；[依赖分析接口提案](../../../../docs/proposals/dependency-scheduler-interfaces.md)仍为 `proposed`，不定义当前私有 payload。目标以[设计 v1.2 §8](../../../../docs/design/design-v1.2.md)和[信号补充](../../../../docs/design/signals-supplement.md)为准。

## 1. 代码与接口

| 用途 | 当前实现 |
|---|---|
| 测试路径 | [`DependencyService`](../src/ear_dependency/service.py) 只接受 `MemoryClient`，须显式 `full_visibility=True`；不提供部署授权或持久性证明 |
| 远程路径 | [`RemoteDependencyService`](../src/ear_dependency/remote.py) 通过 SDK 接入存储；[`authority.py`](../src/ear_dependency/authority.py) 校验 `scheduler_state()` 与所属方状态；不接收 `full_visibility` |
| 逐步调度 | `graph.py` 展开有界前向闭包，`causal_fields.py` 复核版本转移，`service.py` 决定是否发布及何时等待上游；业务图决定使用存储快照，远程事件受理和私有记录读取不为每次读取物化全量图 |
| 传播状态 | `domain.py` / `records.py`：`propagation_record` 里 `dependency_core_v1` 对应 `Trigger` / `Step`；`remote.py` 另写 `dependency_runtime_v1` 状态。这些 `schema_tag` 是私有实现，不能当作API或其他模块的接口。用 `expected_revision` 保护单次修改，不是分布式租约 |
| 传输回执 | `journal.py` / `secure_files.py`：`CommitJournal(directory, *, namespace)` 预存稳定请求，复用存储的请求 ID 重放 |

## 2. 从事件到完成

1. 只订阅 `data_changed`。先查当前状态，再查消费标记、门控和版本。原始追加、规则编辑与 `skip_history` 均被忽略；已证实的新语义对象不会凭空使边过时，但仍检查其独立额外起因。归依赖分析的反馈只记 `feedback_not_implemented`。触发记录（含忽略或阻塞原因）与 `MarkProcessed` 同批。
2. `tick()` 先展开已知触发，再推进节点。读当前有效依赖；字段边只有被证明登记字段改变（或发生整体替代）才生效。旧版本不可用或读权限不足分别阻塞为 `causal_versions_unavailable`、`read_denied`，不冒充有变化或无变化。
3. 下游等待已知相关上游（包括后续轮次），不是全局暂停。发请求前存 intent；`PublishReevaluation` 与 step 进入 `requested` 同批。所属方和 `supports_reevaluation` 从当前 registry 取得；起因在有界范围内合并并保留主、附加起因及上游请求关联。`change_description` 是固定短提示，不传载荷新旧值。
4. 用 `get_reevaluation_result` 查所属方权威结果；无变化 / 不适用不凭空制造变化，失败、受保护或不可用不会冒充成功。超时标 `blocked(timeout)` 并继续观察迟到的 Finish，不重发。新来起因不能改写在途请求：重新判断是否已被吸收，否则以续代保留上游屏障。重启从存储传播记录和本地待决传输恢复，不扩大到未授权历史。

两个构造器的默认限额：`max_nodes=200`、`max_records=5000`、`max_depth=64`、`max_generations=5`、`request_timeout=600` 秒。请求至多 257 个起因（含主起因）。超限失败关闭，不截断成“已完成”；限额与状态机以 `service.py` 为准。

## 3. 远程启动与故障处置

- 先有[存储的严格核心轮廓及身份](../../storage/ai-docs/deployment.md)，用 `dependency` 凭据。`RemoteDependencyService(client, journal=...)` 在 `subscribe()` 前恢复未决提交；宿主交替拉取和 `tick()`。[`tools/mvp_worker.py`](../../../../tools/mvp_worker.py) 的私有 JSON 要设置 `module: "dependency"`、`consumer: "dependency.changes"`、`storage_url`、`storage_token`、稳定的 `journal_namespace` 与私有 `state_dir`。`poll_seconds` 默认 1 秒，`max_events_per_tick` 默认 1（1–100），`max_records` 默认 5000（1–10000）。Compose 使用 `EAR_MVP_DEPENDENCY_CONFIG_FILE` 指向容器 UID 10001 可读的私有 0600 文件，状态卷挂载到 `/state`；不要将令牌写进命令行或日志。
- 权威来自 `GET /v1/scheduler/state`：校验 codec、完整覆盖、覆盖修订及所属方 `enabled` / `can_receive` / `revision`，`online` 必须为 null。每轮、每步及发布/重放前复核。覆盖或所有者可接收能力变化则阻塞；旧库不会回落为过滤图。公开的 `records()` 在有界读取前后复核覆盖；旧库或覆盖被撤销报 `PermissionDenied`，其他一致性阻塞（如 `scheduler_state_changed`）报 `SchedulerBlocked`。
- `CommitUnknown` 后先用同一 `request_id`、规范化 ops 和 context 恢复，即使事件 marker 已提交。未知发布期间权威变化时保留 pending，不换新 ID。不删除 journal、变更命名空间或新建空 journal 来解除阻塞。若撤权使存储无法写入阻塞状态，保留本地证据而非绕过权限。
- journal 使用当前用户私有的 0700 目录和单链接 0600 SQLite 文件，校验不跟随符号链接的祖先链和目录/文件身份；拒绝 fork 和 WAL，使用本地非阻塞文件锁。每套部署、主体、consumer 使用同一目录与命名空间，只能单 worker；不提供跨主机围栏或未知发布的操作员对账入口。它与模型网关使用 WAL 的 journal 不同。

## 4. 测试与缺口

```bash
uv run pytest modules/core/dependency/tests
EAR_RUN_POSTGRES_TESTS=1 EAR_RUN_NATS_TESTS=1 uv run pytest modules/core/storage/tests/test_dependency_runtime.py
```

第二条只使用存储的隔离临时容器，规则见[存储验证说明](../../storage/ai-docs/interface.md#7-验证与已知边界)。`test_dependency_runtime.py` 覆盖回环 HTTP 的多层/汇合、权威完成、同请求重放、撤权和重启；`test_mvp_core_runtime.py` 覆盖合成核心回路。`test_plugin_chain_e2e.py` 用固定依赖分析测试驱动，不可替代远程调度测试。未证实生产容量、持续输入下的处理上限、全程图可串行化或多副本。

存储已提供历史列表与请求关联 API，但本调度器不调用；按钮反馈/纠正生效证明、历史分配和补跳、调用导出，以及阻塞后的自动重试仍不是当前实现。插件类型必须显式授权，是否自动授权仍看[提案 A2](../../../../docs/proposals/dependency-scheduler-interfaces.md)。若推进按钮入口，应从归属的 `feedback.py` 和归属写入代码核对当前 `subject_id` / `target_id` / `new_target_id` 等字段；已有实现字段不等于依赖分析的按钮契约已获采纳。
