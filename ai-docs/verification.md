---
audience: ai
doc-type: guide
based-on: 已采纳 MVP 工作分解、README 提交前规范与服务端重构 10f8d0d 的 CI、隔离部署说明；从旧跑通计划提取验收门槛和证据维度，不继承旧任务状态或授权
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
  modules/core/storage/tests/test_account_extraction_flow.py
```
