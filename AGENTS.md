---
audience: ai
doc-type: guide
based-on: 已确认设计、文档维护规则及项目负责人的仓库协作要求
reviewed-by: aytony
reviewed-at: 2026-10-30
---

# AGENTS.md：仓库协作约束

## 开工与设计边界

- 先核对目标分支和工作区，保留他人的改动。[README](README.md)介绍 Ear 的模型与目录，[文档导航](docs/README.md)指向模块说明和工程资料。按任务查阅相关模块 README、契约、源码和测试；涉及采集时，以[渠道边界](docs/design/channel-extensions.md)和[手机协议](docs/modules/phone-client-protocol.md)核对，不把旧入口、可选入口和线上启用混为一谈。
- 用[已确认决策](docs/decisions/mvp-confirmed-decisions.md)、[主设计](docs/design/design-v1.2.md)、[信号](docs/design/signals-supplement.md)和[插件边界](docs/design/plugins-mvp.md)判断目标。`accepted` 标明设计决定，`proposed` 标明待评审方案，代码现状查[实现状态](ai-docs/status.md)。发现设计、契约和实现的差异时报告。改变功能、模块职责或跨模块保证须获负责人明确批准。
- 守住单写者与权限边界：数据写入与重判由所属方负责，身份来自可信凭据。用存储接口读写，不绕过授权；模型调用走模型网关。记录版本、依赖、事件和追溯字段以现行设计及 `contracts/` 为准。公共契约字段只增不删、不改义，由存储和集成负责人共同审核。

## 文档、数据与凭据

- 按[文档维护规则](docs/README.md)放置内容。业务规则留在设计文档，模块用法放在就近 README，实现与验证放在 `ai-docs/`；引用规范，不重复定义。删除被替代的旧稿与修正引用，不另建历史归档。不得代填或修改 `reviewed-by` / `reviewed-at`，也不将旧审核字段或 CI 通过视作当前批准。
- 真实录音、转写、GPS、手机信息、真实人名、标注和凭据不进 Git、公开日志或测试样本。用合成数据和占位配置；`deploy/.env` 不入 Git。真实数据外发、付费模型调用、真实外部写入和生产切换须另获明确授权。

## Git 与交付

- 只推授权的功能或审阅分支，不直推 `dev` 或 `main`，不强推、不改写已推送历史。功能 PR squash 合入 `dev`，`dev` 通过合并提交进入 `main`；不擅自合并。提交用 Conventional Commits；按 PR 模板说明设计、契约、实现、测试和未验证项，遵循 CODEOWNERS 审核。
- 提交前运行 [README 的检查](README.md#本地开发与验证)。文档变更核对相对链接、受影响的标题锚点与 `tools/check_docs.py --base origin/dev` 的人工复核清单。按[验收指南](ai-docs/verification.md)区分测试维度，如实报告失败和未测范围。
