---
audience: ai
doc-type: reference
based-on: 归属分域设计、存储 core profile、worker 私有 journal 与离线导入器及其隔离测试
---

# 人物与地点写者：部署和离线交接

以下是源码交付的操作协议，不是对任何已有实例的切换授权。**不得把旧配置文件改个 module 名重新启动。** 旧数据库的 `attribution` 身份和新数据库的两个身份不能并行承接同一账号的输入。

## 新建账号 / 保留旧模式

- 已有 `mvp-core-v1` 可继续运行：旧 worker 持有自己的 token、`attribution` 消费者、原来的 state_dir/journal、namespace；原来记录、反馈及重判不需要改写。原位执行 split bootstrap 会失败而不是迁移。
- 新建 `mvp-core-split-v1`：在空库上先执行存储 `migrate`，再以 `bootstrap-core --split-attribution`、`init-core-identities --split-attribution --output <新私有目录内的最终文件>` 初始化。没有颁发旧归属凭据；两个消费者各自获得专用身份。
- 人物侧 `module=consumer=recording_attribution`，只配声纹阈值（及可选的一组完整分差参数），存储类型为 `person`、`person_attribution`；地点侧 `module=consumer=location_attribution`，只配 `gps_threshold_m`，写 `place`、`place_attribution`。各用自己的凭据、独占 0700 state_dir、不同 namespace，禁止共用 journal。两侧都从 [worker 入口](../../../../tools/mvp_worker.py)启动，初次订阅不是从头回放。**在开放任何写入之前先注册两个真实消费者并验就绪；预留 consumer 名称不等于已注册**。不要通过临时开启收件来测试就绪。
- 读取/订阅/重判仍按已授权数据类型和因果来源过滤，不授予另一个领域的读取或写入权限。范围纠正命令仍不受支持，拒绝有回执。`saved`、处理中、完成、用户确认与保护不可混淆。

## 可迁移范围，先判断是否适用

[离线导入器](../../../../tools/import_attribution_archive.py)的 codec 1 **不是通用整库升级**。支持同一个账号的两个独立、专用 PostgreSQL 数据库：源是精确的旧 core profile；目标是预先以新 profile 创建、身份已成功颁发、未启用任何 worker、没有业务数据的新库。操作方必须具有这两个隔离库的部署管理员权限；不使用 API 模块 token 直接改 SQL，不从 Web 提供此入口。

- 可转移旧核心原始记录、旧的 `person` / `place`、按每条声纹或 GPS 记录区分的归属全版本、旧的归属反馈和完成回执、依赖集与边。原 ID、版本号、保护字段和业务 payload 保留。新库的关系类型和 writer 改为所属域；源库保留原始的历史字节。新建两个独立的候选状态记录，沿用已有未知地点 ID 和人物编号计数。旧的反馈/完成事实、原始 outbox/消费标记保留作历史证据，**不向新 broker 重发旧事件或交付旧 journal**。不复制源凭据、私有 session、idempotency token 或 broker token。
- 目标只支持单一旧归属身份和已确认完结的输入。所有旧声纹/GPS 必须有唯一有效归属及真实处理标记；归属反馈必须有最终回执；重判必须有完成记录；outbox 不得待发布，不能有未 ACK / 重试 / 死信、其他活动消费者、未结束的管理/历史作业或快照租约。除旧归属外的业务结果（如活动、笔记、提取运行、传播记录）、未审核扩展、来源交接/用户收件回执或未知下游依赖一律拒绝，不截断或忽略。扫描有逐表上限，超限不分页跳过。
- 已含活动或依赖调度业务存量的部署，**不要冻结、不要另开一个 split 活跃副本**。保留旧完整服务和凭据，在备份副本上制作支持额外数据类型和交付进度的后续迁移，并单独审核。重判未完成/反馈未处理：取回维护窗口，用原身份、原消费者、原 journal 从旧系统真正完成后再试。无法确认的一律停在旧模式。

## check → freeze → apply：每个账号独立执行

1. 计划停机，先备份并验证可恢复：含账号 DB、部署及凭据包、所有私有 worker 状态和 journal、材料文件、broker 数据及消费者位置。确认是同一账号的源和空目标；禁止从两个账号混配。确认旧身份仅在待关闭的原 worker 使用，盘点所有 journal。未知路径、失联副本、已轮转凭据不能视作已排空。不要用 SQLite 客户端手删 pending 或清理 WAL。
2. 暂停该账号所有外部入口、定时任务、API 写入和材料投递。旧归属、存储、relay/broker 暂时保留，待反馈、重判和所有投递真正完成。停止全部旧 worker 和 API，关闭数据库客户端连接。对未知 commit，必须用原 worker、原目标 storage URL、原凭据、相同 namespace 和 state_dir 重放同一 request_id/body；冲突由原消费者正常重读重算。可用 `python tools/mvp_worker.py --config <原始配置> --check-attribution-journal` 本地预检，但孤立的绿色预检不能授权切换。
3. 在能够使用原 worker 配置/原有 0700 runtime 目录、并可访问两个专用数据库的受信维护环境执行。通过受保护的进程环境注入 `EAR_ATTRIBUTION_ARCHIVE_SOURCE_DSN`、`EAR_ATTRIBUTION_ARCHIVE_TARGET_DSN`，不要在命令历史或报告中打印。目标应已初始化、已保存好新凭据，但没有对业务开放。格式示例：

   ```sh
   python tools/import_attribution_archive.py check --legacy-config /private/old-worker.json
   ```

   `check` 实际在目标事务内投影并回滚。必须持有原进程锁和已存在 journal 的目录/inode 锁，namespace 一致且 pending 为空；缺失状态不能初始化一个空 journal 代替。检查拒绝出错时源不冻结、目标不写入。输出只包含对象数、commit 序号与 `source_binding`、`target_binding` 等非秘密字段；与隔离账号部署清单独立核对，两串不应对调。`check` 会短暂取得专用库的写门闩，所以也必须在停机窗口执行。
4. **freeze 是破坏性账号级切换：会撤销源库里的全部凭据（含 API、存储客户端、模型/提取和旧归属，不只是归属），并在数据库层拒绝重新颁发/激活该库凭据。** 还会暂停目标库的全套凭据，防止两阶段之间有写入。取得对该账号的明确批准，并确认第 1 步的备份已经做过恢复演练之后，才可执行：

   ```sh
   python tools/import_attribution_archive.py freeze --legacy-config /private/old-worker.json \
     --confirm-source "$SOURCE_BINDING" --confirm-target "$TARGET_BINDING" \
     --confirm-backup-verified --confirm-fence-all-source-principals
   ```

   此步重复完整演练，然后先使目标不可写，再使源永久不可写；凭据和数据库约束与事务一起提交。中断时不要猜测结果，不得手动修改约束或凭据。保留两库、配置和 journal，用原配对重新检查：若仅目标暂存，源仍是原权威库，复查停机条件后可重试 `freeze`；若源已冻结，不能用旧 worker 重启写入。
5. 确认同一对数据库和备份，不要让外部 API 或 worker 抢先启动：

   ```sh
   python tools/import_attribution_archive.py apply --legacy-config /private/old-worker.json \
     --confirm-source "$SOURCE_BINDING" --confirm-target "$TARGET_BINDING"
   ```

   `apply` 要求源端持久围栏绑定本目标、源 commit 未动，目标受暂存约束、仍空，且身份/授权未变。所有业务投影和目标重新启用一起提交。任何错误或结果未知都不能手工补齐。重复向已有成功导入目标写入会拒绝，而不是覆盖。提交结果未知时先隔离目标，用源/目标 commit、对象、ID/版本、凭据冻结状态和留存日志核实，未核实前不要接流量。
6. 只在目标启两个新消费者，用各自的真实凭据核对拒绝跨域写、旧确认保持保护、旧 ID/版本与旧回执可查、设置页面和业务入口可用。确认新 broker 均已订阅，并准备好各自独立的 state/journal 后，再仅向目标恢复该账号写入。旧库、旧 broker 和旧状态继续作为隔离归档留存，不能再作为在线数据源。

**回退边界**：尚未 freeze 时撤销维护窗口，继续旧模式即可。已 freeze 且目标尚无新业务写入时，用已验备份在隔离环境恢复全套旧账号，先确保目标凭据和入口均不可用，再恢复唯一旧来源。已有新业务写入时，旧备份不含这段历史，不支持快捷回退；停止两边，保全新数据后单独制定补偿迁移。绝不把拆开的 journal 改个名字交回旧进程。

## 验证入口

- [双数据库及真实 JetStream 演练](../../../core/storage/tests/test_attribution_archive.py)：真实旧 worker 写入并确认、真实 relay 发布；演练回滚、凭据围栏、版本/保护字段保持，以及目标继续归属；两侧按实际受管 tick 最多领取一项。
- [独立授权和恢复门](../../../core/storage/tests/test_split_attribution_writers.py)：跨域写拒绝、错误 profile 禁止启动、未知/错 namespace/pending/锁冲突拒绝、反馈与受保护重判。
