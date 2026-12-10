---
audience: human
doc-type: proposal
status: accepted
generated-by: Claude (AI)，应 YijieYing 要求起草，用于征求存储与依赖分析负责人意见
generated-at: 2026-12-04
based-on: origin/dev a383a37 的 ear_storage reader.py（Query.where/contains 的 SQL）、schema.py create_module（模块三张通用表与唯一的 (data_type,event_start,id) 索引）、location_upload.py 与 source_evidence.py（已有的手写表达式索引）、contracts/registry/data-types.json；PR #52 分支 fix/dependency-active-set 的 ear_dependency records.py；2026-12-03 vps-hw ear_core 实测（EXPLAIN ANALYZE、pg_stat_user_tables）
---

# 按 payload 字段查询的声明式索引（方案 A）

> **状态：accepted，采用方案 A。** 依据：① 负责人 ay-tony 在 [#53 review](https://github.com/Echo-As-Record/Echo-As-Record/pull/53) 回复「同意按 A 修改」，用户于 2026-12-10 批准实施。第 6 节记录授权决定；方案 B 仅保留为未采用的比较。工程实现见[存储指南](../../modules/core/storage/ai-docs/persistent-service-plan.md#声明式字段索引)。

## 1. 问题（提案前基线）

### 数据怎么存

- ① 给每个模块建一个 schema，里面有三张通用表：`raw_records`、`versions`、`system_records`（见 `schema.py` 的 `create_module`）。
- 每一行是一个对象的一个版本：`id`、`seq`、`data_type`、`record_text`、`payload_text`、`event_start`、`event_end`、`source_user`、`superseded`、`commit_seq`。
- 业务字段整体存为规范 JSON 文本 `payload_text`。更新会追加 `seq+1` 的新行，旧行保留；当前版本由 `storage.identity.current_seq` 指出。
- 每张表只有一个二级索引 `(data_type, event_start, id)`。

### 按字段查询没有索引

- `Query(where={...})` 被翻译成 `(r.payload_text::json -> 'key')::text = '<规范 JSON 值>'`，`contains` 用 `json_array_elements` 展开比较（`reader.py`）。
- 数据库只能借 `data_type` 定位到该类型的全部行，再逐行解析 JSON 判断条件。所以查询耗时随该类型的总行数（含历史版本）线性增长，与命中多少行无关。

### ⑤ 是第一个被它卡住的模块

- ⑤ 收到每条原始数据的变化，都会写一条状态为 `ignored`、原因为 `raw_append` 的 Trigger（`propagation_record`）。这是有意保留的「收到过」的凭据。
- #52 之后，⑤ 每轮只按 status 查在途记录。但数据库仍要逐行看完全部传播记录，其中绝大多数是已忽略的。
- vps-hw 实测（2026-12-03）：
  - 传播记录 4206 行时，单次查询 64 ms，`EXPLAIN ANALYZE` 显示顺序扫描并过滤掉全部 4206 行。
  - ⑤ 每轮约 8 次这样的查询。
  - 历史导完约 20 万行，单次估计约 3 秒。
  - 日常每段录音再增加几百行，持续增长。
- 读写锁（另一 PR）落地后，这些查询不再阻塞其他读取，但每次仍要让排队的写入等待相应时长。

### 其他模块已经有同样的需求

- 现有 `where` 用法：
  - `Query("attribution", where={"target_id": …})`
  - `Query("extraction_run", where={"status": "succeeded"})`
  - `Query("llm_call", where={"caller_module": …, "root_feedback_id": …})`
  - `contains` 用于 `person.references`
- ① 里已经有两处为特定模块手写的表达式索引：
  - `location_upload.py`：`ear_m_attribution.versions ((payload_text::jsonb ->> 'subject_id')) WHERE data_type='attribution' AND NOT superseded`
  - `source_evidence.py`：在 `storage.raw_records` 上按来源字段建索引
- 也就是说，「为某类型的某字段建索引」已经在零散地做，只是没有统一机制，通用 `Query.where` 也用不上它们。

## 2. 方案 A：在类型登记里声明可查询字段，由 ① 建索引（已采纳）

### 做法

1. **登记格式**：类型登记增加可选字段，例如 `indexed_fields: ["status", "schema_tag"]`，只允许 payload 顶层字段。最多 4 个，重复或非法字段名拒绝。
   - 核心类型写在 `contracts/registry/data-types.json`。
   - 插件类型经管理反馈动态登记。
2. **建索引**：① 为每个声明的字段建部分表达式索引。
   - 表达式与 `reader.py` 生成的谓词逐字一致：`((payload_text::json -> 'status')::text)`。
   - 条件为 `WHERE data_type = '<类型>'`，建在该类型 kind 对应的表上。
   - 本次实现选择 HASH 等值索引方法，避免 B-tree 单项大小上限影响合法的大字段写入；表达式和部分条件不变。
   - 索引名由模块、类型名和字段名确定性生成，重复执行幂等。
3. **查询生成**：对已声明的字段，`reader.py` 把字段名作为校验过的 SQL 字面量写进语句，不用 `%s` 参数传入。这样规划器在任何执行计划下都能匹配索引。值仍然参数化。未声明的字段保持现有写法。
4. **建索引的时机**：
   - 登记生效时建；已有数据的表用 `CREATE INDEX CONCURRENTLY`，避免长时间持锁。
   - `CONCURRENTLY` 不能在事务里执行，所以「受理登记」和「建索引」要分两步，索引就绪前查询照常走顺序扫描，结果不变。
   - 失败或中断后留下的无效索引，由 ① 检测并重建。
5. **撤销声明**：删除对应索引，不影响数据和查询结果。
6. **手写索引不收编**：`location_upload.py` 的 `attribution.subject_id` 使用 jsonb `->>` 和 `NOT superseded`，与通用查询不同；它及 `source_evidence` 索引均保留原样。

### 对 ⑤

只需在 `propagation_record` 的登记上声明 `status`。⑤ 的代码和已有数据都不用改，建好索引后旧行自动覆盖。

### 代价与风险

- 改动 ① 的登记契约和管理流程，属于 ① 的架构变更。
- 每个索引都会增加写入开销和磁盘占用，所以只为声明的字段建，不自动猜。
- 需要处理大表上建索引的耗时和失败恢复。
- 索引覆盖所有版本行，包括已被替代的旧版本，因为当前版本由 `identity` 决定，部分索引条件里表达不了。效果是「只看状态匹配的行」，不是「只看当前版本」。对 ⑤ 已经足够：处于在途状态的行很少。

## 3. 方案 B：已忽略的 Trigger 改用单独的数据类型

### 做法

- 登记一个新的系统记录类型，例如 `propagation_ignored`，writer 为 `dependency`。
- ⑤ 把 `ignored/raw_append` 的 Trigger 写进这个类型，其余传播记录不变。
- ⑤ 查在途记录时只查 `propagation_record`。现有 `(data_type, …)` 索引直接跳过所有已忽略的行。

### 好处

① 一行不改；⑤ 改动小，可以很快上线。

### 代价

- 只解决 ⑤ 这一处，其他模块的 `where` 查询照旧随数据量变慢。
- 已写入的已忽略记录改不了类型（存储只追加），会一直留在 `propagation_record` 里。现在约 4200 行，代价有上限。
- 新增数据类型要改登记契约。⑥ 等需要浏览传播记录的读者要补这个类型的读授权，⑤ 的统计要把两个类型合起来算。
- `propagation_record` 里已结束的 Trigger、Step 和它们的历史版本仍要逐行扫描，只是增长慢得多：只随真实的语义变化增长。

## 4. 不采用的做法

- **已忽略的 Trigger 按批聚合计数，不逐条写**：会改变「每个收到的事件都有一条传播记录」的设计。YijieYing（12-03）认为日常量可接受，不做。
- **给所有模块的通用表加固定列（如 `state`）再建索引**：要改所有模块的写入契约并迁移已有表，收益不比方案 A 多。

## 5. 对比

| | A 声明式字段索引 | B 已忽略换类型 |
|---|---|---|
| 改哪里 | ① 登记契约、建索引流程、`reader.py` 查询生成 | ⑤ 写入路径、登记表新增类型、读授权 |
| 受益范围 | 所有按字段查询的模块和以后的应用 | 只有 ⑤ |
| 已有数据 | 建索引后全部覆盖 | 旧的已忽略行留在原类型 |
| 工作量 | 中，需要处理大表建索引和恢复 | 小 |
| 是否需要 ① 负责人批准 | 是 | 只涉及登记表新增类型 |

**选择 A 的理由**：需求已经出现在多个模块，① 里也已经有零散的手写索引，统一成声明式机制，比每遇到一个模块就绕开一次更省事。B 可以作为 A 落地前的临时缓解，但会留下一个以后要合并回来的类型，不建议两个都做。

## 6. 已定决定（2026-12-10）

1. 采用 A，不实施 B。可选 `indexed_fields: [字段名…]` 属于现有类型登记，核心 JSON 与 `DEFAULT_REGISTRY` 保持同步；插件管理反馈走相同校验。只允许 payload 顶层 `^[a-z][a-z0-9_]*$` 字段，最多 4 个，重复拒绝。
2. 部分表达式索引使用 `((payload_text::json -> '字段')::text)`，条件只有 `data_type = '类型'`；按 kind 建在 reader 实际扫描的 raw_records、versions 或 system_records 上。模块、类型、字段共同决定索引名；截断并附短哈希，重复执行幂等。
3. 已声明字段名作为经校验的 SQL 字面量；值始终参数化。类型也写为安全字面量，使 generic prepared plan 能证明部分索引条件。未声明字段保留原 SQL 参数形式；contains 保持数组展开语义，本索引不承诺加速 contains。
4. 登记受理只记录声明。存储服务启动和登记变化后的后台维护以独立 autocommit 连接 `CREATE INDEX CONCURRENTLY`，不进入登记事务或业务写闸。就绪前结果不变；检测 `pg_index.indisvalid=false` 后并发删除重建。撤销声明以 `DROP INDEX CONCURRENTLY` 删除。
5. 不收编上述两处手写索引。首个使用者只为 `propagation_record` 声明 `status`，⑤ 代码不改。
6. 现状差异：`Query.where` 原本没有字段名正则校验，因此仅收紧声明，保留未声明字段的兼容查询。已有 bootstrap 不允许覆盖规格，提供只改索引声明的受信运维入口；不隐式改写旧库。⑤ 的 Step 查询用 `state`，不在本次 status 索引的加速范围内。

## 7. 验收

- **索引生效**：合成数据下，`propagation_record` 达到 20 万行、在途记录少于 100 行时，⑤ 的 status 在途查询 `EXPLAIN` 显示使用新索引，单次耗时不随已忽略行数增长。
- **结果一致**：查询结果与改动前逐条一致，包括 `where` 对 null、缺失字段、数组和对象值的处理，以及 `contains`。
- **方案 A 的建索引过程**：建索引期间查询结果不变；中断后能检测并重建；撤销声明后索引被删除、查询仍正确；重复维护幂等。
- **登记校验**：非法字段名、超过 4 个和重复字段均被拒绝，不建任何索引。
- **原有测试**：存储、依赖分析和 API 的现有测试全部通过。
