---
audience: ai
doc-type: guide
based-on: 已采纳 MVP 工作分解、README 提交前规范与服务端重构 10f8d0d 的 CI、隔离部署说明；增加 C31、多用户正式入口与账号设置的分层验收，不继承旧任务状态或授权
---

# 验证与验收指南

验收目标来自[工作分解](../docs/design/work-breakdown-v1.2.md)，能力清单见[当前实现](status.md)。测试报告或 PR 记录对应提交、命令、开关、日期、结果和限制。结论依据该次完整运行。

## 提交前检查

运行[根 README 的检查项](../README.md#本地开发与验证)，文档变更再用 `uv run python tools/check_docs.py --base origin/dev` 查看人工复核清单。另行核对标题锚点、外链和命令；业务变更走对应审核。

[CI](../.github/workflows/ci.yml) 另跑 Node Web 与导出器测试，并在临时容器中打开集成门控。门控为 `EAR_RUN_POSTGRES_TESTS`、`EAR_RUN_NATS_TESTS`、`EAR_RUN_BACKUP_TESTS`、`EAR_RUN_API_GATEWAY_DEPLOY_TESTS`。镜像标签和命令以 CI 为准；本机没打开开关，或仅通过合成测试时如实说明。测试夹具用专用临时数据库和总线。首次隔离环境看[部署指南](../modules/core/storage/ai-docs/deployment.md)。

## 四个证据维度

| 维度 | 分开记录 | 验证重点 |
|---|---|---|
| 输入 | 合成／真实 | 合成数据检查流程；真实采集另查时间对齐、数据量和长期可靠性。 |
| 模型 | 回放或合成替身／真实调用／不适用 | 回放检查流程与校验；真实调用检查效果、用量及兼容性。 |
| 外部适配器 | 假／真实／不适用 | 假日历检查审核、幂等与未知状态；真实日历验写入及查证。 |
| 平台 | 内存或协议替身／临时真实组件／隔离 Compose／线上 | 按目标分别检查逻辑、真实组件、部署和迁移恢复；报告所用环境。 |

仓库和 CI 使用合成材料与回放。真实录音、GPS、转写、声纹、用户标识和凭据仅留在受控环境。使用真实数据、向外部模型发数据、付费或写真实日历前，须确认当次范围。隔离测试使用独立项目和私有卷；上线单独审批。

## 跨模块验收门槛

| 检查 | 需要哪些证据 |
|---|---|
| G0：隔离环境可重复 | 从空环境按适用轮廓初始化，核对服务健康、身份及业务就绪，隔离重跑可复现；不改常驻实例。 |
| G1：入库与归属 | 验证录音／GPS 分路、时界、重复投递幂等、未知人物／地点和用户确认保护；真实输入另作私有抽验。 |
| G2：提取与可见 | 走活动划分、选规则、Markdown 和建议，确认 API 能读取结果；真实模型与回放分开记录。 |
| G3：纠正与传播 | 验证更正影响哪些输出、无变化是否释放等待、多起因与完成是否可查。未受影响且规则未变的产物保持原文。 |
| G4：审核和外部动作 | 成功、明确未执行、未知暂停、写回前中断、用户确认与显式风险重试分别验；真实外部写入另行确认。 |
| G5：动态插件与多层依赖 | 类型级授权、启停、换凭据、撤权、分叉汇合与拒绝成环；首次启用、主动停用恢复、意外断线分开验。 |
| G6：故障与恢复 | 重启、重复投递、Relay 或存储掉线、提交结果未知、模型结果未知；故障注入和真实服务验证有各自结论。 |
| G7：连续真实使用 | 代表性真实输入在受控环境连续运行一天，记录缺口、积压与恢复。识别准确率和真实外部动作另行验证。 |

G1–G4 对应 MVP 八步业务流；G5–G7 各自取证。对固定证据用提交、CI run 或 PR 链接追溯。

## 第三方模块接入

使用[隔离端到端测试](../modules/core/storage/tests/test_external_module_e2e.py)验收统一清单和 SDK。该测试在仓库外生成模块包，用独立进程和合成数据经真实 PostgreSQL、JetStream 和 HTTP 完成授权、消费与单写，核对模块中心分类、心跳及视图资源。使用 `EAR_RUN_POSTGRES_TESTS=1` 和 `EAR_RUN_NATS_TESTS=1` 定向运行该测试。浏览器的分类与状态另由 API 的 Web 测试覆盖。

## 既有模块的多用户隔离

- [配置生成器测试](../tests/test_account_runtime.py)验证同一镜像和入口复用、配置与挂载隔离及错误资源拒绝。
- [渠道与业务集成](../modules/core/api/tests/test_account_existing_modules.py)用原 LibreChat 命令检验各户取材和时序阅读；另一条链路从配对手机协议出发，跑通通用材料收件、录音/GPS 分派、原生录音 worker、地理编码、归属与显式活动提取，再用 Web API 验证活动和笔记的来源与权限。该层使用内存 Storage/事件和识别、地图、生成替身。
- [事件集成](../modules/core/storage/tests/test_account_event_isolation.py)用同一个 PostgreSQL daemon 的两个数据库及分别带凭据的两个 JetStream 实例，验证相同记录 ID、请求 ID 和订阅名各自独立，凭据双向拒绝；同时启用 `EAR_RUN_POSTGRES_TESTS=1` `EAR_RUN_NATS_TESTS=1`。此项不证明两户已共用同一 JetStream 的认证域。

### 双账号从录音到笔记

[全链路验收](../modules/core/storage/tests/test_account_extraction_flow.py)使用 Linux 隔离夹具、一套真实 Web/API、同一 PostgreSQL 实例的两套库、两个独立 JetStream 实例。两户通过既有录音入口提交合成 WAV，由同一原生录音命令完成解码、转写及原子发布；两户发出同编号的手动提取请求，分别经 Outbox 和 JetStream 递交，原提取 worker 与模型网关产生各自的活动和 Markdown 笔记。测试从音频字节追溯到转写、活动和笔记；交叉访问回执及记录须返回 404。录音识别和生成模型使用固定替身；不启动定时提取或真实渠道。额外打开 `EAR_WORKSPACE_BROWSER=1` 时，真实 Chromium 登录两户，并核对「活动与笔记」渲染的是本轮生成的内容。

```sh
EAR_RUN_POSTGRES_TESTS=1 EAR_RUN_NATS_TESTS=1 EAR_WORKSPACE_BROWSER=1 uv run pytest -q \
  modules/core/api/tests/test_account_existing_modules.py \
  modules/core/storage/tests/test_account_extraction_flow.py \
  modules/core/storage/tests/test_account_configuration_flow.py
```

## 正式双账号端到端验收

[正式入口切换](../deploy/account-runtime/production-cutover.md)与[现有回读范围](status.md#多用户证据与限制)不是双账号录音验收。合成录音测试、预览任务、正式只读回执分开记录；端点可达或开关显示开启不算业务成功。

1. **先验配置边界。** 跑 [正式 API](../modules/core/api/tests/test_production_multiuser.py)、[账号控制](../modules/core/api/tests/test_account_module_controls.py)、[个人模型设置](../modules/core/api/tests/test_account_model_settings.py)、[网关 profile](../modules/core/llm_gateway/tests/test_account_profile.py)及 [Web 设置](../modules/core/api/tests/ui/workspace-flat-browser.test.js)回归。两户不同账号、单独运维身份：核对核心／提取不进入启停列表、个人默认关闭、全局上限不代开、账号修改不串户、过期修订被拒。验证管理员录音设备字段不可由普通账号读写、个人字段只在本户可见、保存不冒充已应用；验证上传准入、旧回执和应用可见性。个人模型验密钥不可读、同 URL 轮换、换 URL 重填、清除后新调用失败，以及未批准地址和未配置无回退。用 `EAR_RUN_POSTGRES_TESTS=1` 跑[隔离配置链路](../modules/core/storage/tests/test_account_configuration_flow.py)验证两个网关实际读取各户快照和审计归属；上游模型用替身，录音止于入队，不是识别或提取验收。
2. **再验受管运行与旧入口。** [单槽测试](../deploy/account-runtime/test_recording_slot.py)覆盖实际原生 CLI 的轮转、刷新失败、停止与未知回执；双账号合成链路把单槽、提取 CLI 和各户网关接在一起，使用识别和模型替身。正式实例仍须验证确切监督器、离线算力和接线。为第二户配独立录音准入、spool、发布凭据、Storage、队列与水位、事件消费、提取 worker 和模型网关；需要真实手机或其他渠道时另验设备及来源绑定。对两户分别验证开启后的实际准入与 worker 就绪、停领与排空、已领／未知任务保全、重启恢复、互拒。验证管理员选的 CPU／GPU 已实际应用，并单独确认共享推理的任务隔离；若替换旧调度，逐项清点旧触发器和新所有者，证明同一任务不会被两边领取，同时保留可回退证据。不要把旧 watcher 被屏蔽当作上述证明。自动排程若纳入验收，应另证明每户只有一个调度者、进度独立且重启不补跑未授权历史；手动提取通过不代替它。
3. **最后授权并跑真实录音。** 用各自普通账号各提交一段经授权的真实录音，分别等到独立的收件回执、识别发布、手动提取及活动／笔记显示；从该户结果追溯到该户录音并检查另一户不能读其业务记录、回执或文件。先在生产形状的隔离环境验证，同时复核原账号历史和水位未被改写；实际正式测试须另行授权，涉及真实模型、外发、付费和真实渠道的范围分别确认。不记正文、密钥、个人标识或录音路径。只记录版本、环境、处理阶段和脱敏结果。

## 自主初始化与第三账号验收

依据 [C32](../docs/design/multiuser.md#账号生命周期与自主初始化)，合成验收从网页上尚不存在的第三账号开始，不能拿提前配好资源的测试账号代替。

1. 管理员用同一个登录会话打开用户管理和系统设置，新建第三个账号；核对普通账号无法调用这些设置，并验证同一个账号升降权后下一次请求使用当前角色。只允许查看自己的个人资料和数据，不能通过管理员角色读取其他账号的录音、笔记或密钥。
2. 第三户登录后在自己的界面发起初始化、配置获准的个人模型、启用录音和笔记模块。验证状态从未就绪推进到可用；中断后继续或重复初始化不得创建重复数据库、凭据、队列或消费者，未就绪时拒绝用其他账号接管。不使用 SSH 手工为第三户创建资源。接入一种合成图片来源时，验证复用同一套收件和账号初始化机制，且无需按户单建队列服务。
3. 第三户上传合成录音，等到看到自己的回执和转写，手动发起提取并读回活动和笔记，验证证据归属和跨户拒绝。两个原有账号在过程中能继续工作。正式真实识别和模型另行确认范围并验收。
4. 停用第三户后，新访问和新领取被拒绝，在途按模块规则收尾，不能串户或重跑。旧登录凭据无效，恢复使用新凭据；移除登录账号不删历史文件。验证最后一位管理员不能被降权、停用或移除，并做一次失败恢复演练。


### C32 隔离验收证据

在 `vm-octopus` 对本地模型路径做了额外合成演练（`656fc85`，2026-12-03 UTC）：43 项通过，包括 Chromium 第三户、真实 PostgreSQL／JetStream 初始化及恢复。临时测试副本只为隔离夹具适配 rootless Docker socket、NATS 容器 UID 和夹具所有权标签；正式服务及工作树未改。识别和生成使用替身，不接远端模型，也不证明原版宿主预置可直接运行在正式 rootless 拓扑。实际本地识别要复用正式 GPU 排他锁，使用合成录音与隔离 Storage 单独验收。

[`test_managed_account_flow.py`](../modules/core/storage/tests/test_managed_account_flow.py) 的真实 Chromium 从「尚无第三户」开始：用管理员会话创建第三户；第三户用自己会话初始化、保存个人网关、打开录音与笔记、上传 WAV、点「提取笔记」、刷新状态并读回笔记。可信宿主通过真实独立 PostgreSQL 库、JetStream、原生录音和提取处理路径完成写入。测试还丢弃一次受理响应，核对重试使用同一请求号；停用后旧令牌被拒、已排队录音不领取，已有笔记保留。识别和模型响应是替身，旧两户测试资源不变；不是正式环境验收。

[`test_managed_runtime.py`](../deploy/account-runtime/test_managed_runtime.py) 用独立进程验证宿主重新接手、复用凭据与 JetStream 消费进度，不自动重建丢失的消费者。[图片材料测试](../deploy/account-runtime/test_provision_materials.py)用一份安装配置为两户初始化和派工，验证同一材料标识在各户互不干扰；未用真实手机入口或 OCR。

```sh
EAR_RUN_POSTGRES_TESTS=1 EAR_RUN_NATS_TESTS=1 EAR_WORKSPACE_BROWSER=1 uv run pytest -q \
  modules/core/storage/tests/test_managed_account_flow.py \
  deploy/account-runtime/test_provision_accounts.py \
  deploy/account-runtime/test_managed_runtime.py
```
