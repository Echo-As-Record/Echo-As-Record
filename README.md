---
audience: human
doc-type: guide
reviewed-by: aytony
reviewed-at: 2026-10-30
---

# Ear（Echo As Record）

Ear 是面向个人部署的活动建模系统。它把录音、位置和聊天等不同来源的材料整理成可回看的时序记录，再从中识别活动，按你的规则生成笔记和动作建议。

## Ear 的模型

### Ear 的数据流

![Ear 的数据流：采集渠道获得源材料，预处理模块生成时序记录，活动提取生成笔记与动作建议。](docs/assets/ear-data-flow.svg)

直角框表示模块，圆角框表示数据。基础设施为各环节提供支持，不是流程的最后一步。

#### 例子：一场会议怎样变成笔记

1. **采集得到源材料。** 假设你用手机录下一场项目讨论，手机采集渠道得到的是音频文件，不是转写。同一个渠道也可以产出一批 GPS 点。服务端分别收件，把录音和 GPS 交给对应的预处理模块；没有 GPS，录音也能照常处理。
2. **预处理生成时序记录。** 录音预处理把音频变成带时间的转写、说话人和环境音记录。判断「哪一段是谁说的」也是录音预处理的职责，认不出身份仍可保留转写。位置预处理独立处理 GPS 点和地点归属。
3. **活动提取产生笔记与动作建议。** 提取模块从时序记录中划出「项目讨论」这场活动，再按你的会议规则生成 Markdown 笔记。假如会上约定「周五前发草稿」，Ear 还可以建议创建一条提醒；建议不是实际提醒，执行前还须由你审核。

如果 Ear 认错了说话人，你可以纠正人物归属，而不用改写原始录音。依赖分析找出可能受影响的结果，再由各自的负责模块判断是否需要更新，不必重跑全天的数据。

### 从模块分类看：谁负责什么

**`modules/` 按模块类型设置五个子目录，每种类型对应一个目录。** 下表列出五类职责和它们在本仓库的源码位置；目录不代表独立的部署单元。

| 模块类型 | 源码目录 | 职责 |
|---|---|---|
| **基础设施** | `modules/core/` | 服务端为各环节提供收件与分派、数据库、事件总线、权限、依赖分析、模型网关和 Web 宿主。它支撑整个流程，不是最后一步。 |
| **采集渠道** | `modules/collection/` | 从设备或外部环境取材，只输出源材料。本目录放服务端采集代码，如 LibreChat 或旧 Ear 拉取；手机、电脑的本地采集代码归各自客户端。客户端上传由基础设施接收，不另设一个手机采集模块。 |
| **预处理模块** | `modules/preprocessing/` | 在服务端把源材料变成时序记录。录音预处理包括人物归属，位置预处理包括地点归属；LibreChat 和旧 Ear 则各有自己的转换逻辑。 |
| **活动提取** | `modules/extraction/` | 在服务端从时序记录中划分活动、选择规则，生成产物和动作建议。它单列是为了清楚说明数据如何从记录变成结果，不是第三方可替换的入口。 |
| **应用** | `modules/applications/` | 按权限使用时序记录、活动和产物等数据，为用户提供浏览和后续服务。 |

采集渠道、预处理模块和应用是扩展点，可以按模块增加或替换；这不意味着现已支持任意第三方插件或热安装。手机采集端在独立的 [EarRecorder](https://github.com/Echo-As-Record/EarRecorder) 仓库。更多职责边界见[架构设计](docs/design/channel-extensions.md)。

## 五类源码目录

| 目录 | 职责与代码位置 |
|---|---|
| `modules/core/` | 公共能力：[`storage`](modules/core/storage/README.md) 管数据库、权限和事件，[`dependency`](modules/core/dependency/README.md) 调度依赖重判，[`llm_gateway`](modules/core/llm_gateway/README.md) 统一调用模型，[`materials`](modules/core/materials/README.md) 收件与分派，[`ingest`](modules/core/ingest/README.md) 接收手机上传及兼容旧传输，[`api`](modules/core/api/README.md) 提供 API、设置和 Web 宿主。 |
| `modules/collection/` | 服务端主动采集。[`pull`](modules/collection/pull/README.md) 从 LibreChat 或旧 Ear 获取源材料；不负责把它们写成 Ear 业务记录。 |
| `modules/preprocessing/` | **[录音预处理](modules/preprocessing/recording_upload/README.md)** 产出转写、环境音、局部说话人及声纹，人物归属判断「是谁」；**[位置预处理](modules/preprocessing/location_upload/README.md)** 产出时序 GPS 记录，地点归属判断「在哪里」，逆地理编码提供地址和楼宇证据。另有 **LibreChat 转换**和**旧 Ear Evidence 转换**（不重新识别）。转换和识别源码仍共用 [`adapters`](modules/preprocessing/adapters/README.md) 包，人物与地点两条预处理路径复用 [`attribution`](modules/preprocessing/attribution/README.md) 的归属实现和写入身份；录音与位置视图分别在 `recording_upload/web/` 和 `location_upload/web/`。 |
| `modules/extraction/` | [`activity`](modules/extraction/activity/README.md) 划分活动、选择规则、生成产物与动作建议，不直接执行外部动作。 |
| `modules/applications/` | [活动与笔记](modules/applications/activity_notes/README.md)和[时序记录](modules/applications/sequential_records/README.md)的视图各随自己的模块维护，构建时装入同一个 API 镜像；[`habit`](modules/applications/habit/README.md) 是实验性人物记忆扩展。 |

源码目录不决定部署进程或写入权限。人物归属和地点归属属于各自的预处理路径，目前共用归属实现和写入身份。

## 接入与兼容

- **统一收件如何工作。** 采集端声明产出的材料类型和版本，预处理端声明能接收的类型和版本。材料带有来源内稳定 ID、采集时间和载荷；服务端核验来源，按来源和类型配置唯一去向。无兼容去向则拒收；处理端暂时离线时，材料和去向持久保存后仍可回执。**已收件不等于已处理。** 原样重传返回同一回执 ID 和当前状态；同一来源、同一类型下，复用材料 ID 却改变内容会被拒收。变更路由不改派已收件的材料。
- **目前哪些入口接通。** 服务端的版本化源材料收件默认关闭。启用后，配对设备可以分别提交录音和 GPS；旧手机协议与网页入口保留。LibreChat 单轮导入和指定旧 Ear 录音可显式走持久收件，原有默认路径不变，不自动回填。服务端实现不代表 iOS 已联调或线上已启用。

[分派规则](docs/design/channel-extensions.md#采集与收件的边界) · [手机上传协议](docs/modules/phone-client-protocol.md) · [收件配置与验收](modules/core/materials/ai-docs/operation.md) · [实现状态](ai-docs/status.md)

## 系统约定

- **数据所有权。** 每种业务数据只有一个写入方，重判也由所属方执行。模块通过存储 SDK 读写，权限来自可信凭据；插件按类型获批读取和订阅，只写自身获准的数据，不能直连数据库或写核心数据。核心不依赖插件数据。
- **版本与依赖。** 原始记录只追加；语义记录用不变的 ID 和不可改写的历史版本。整体替代追加 `superseded` 终止版本。必须登记依赖的结果与完整依赖同批提交，当前依赖图不允许成环。无变化的重判不制造业务版本或事件，但仍刷新依赖并记录完成。
- **事件与反馈。** 存储发布 `data_changed`，依赖分析发布 `reevaluation_requested`。消费者收到事件先查当前状态，重复投递不能重复产生业务效果。数据库读写和模型调用走直接接口；所有大模型调用经模型网关。用户与管理员操作先写结构化反馈，再由所属模块处理；受理不等于生效。
- **提取与外部动作。** 活动划分及活动名称、描述只使用原始记录；人物、地点语义可用于后续选规则和产物生成。产物为纯 Markdown。改规则不自动重扫历史；因其他原因重判时使用当前规则。外部动作必须先审核，结果未知时暂停自动重试，等待核对。
- **公共格式。** 代码标识用英文；业务记录 ID 为小写 UUIDv7，版本从 1 开始；业务时间统一为 UTC，区间用 `[start, end)`。写入沿用触发操作的 `root_feedback_id` 和 `depth`，系统根源为 `"system"`；结构化日志还带 `module` 和 `event_id`。

这些是系统的设计约束，不表示全部已实现。行为保证见[主设计](docs/design/design-v1.2.md)、[模块间信号](docs/design/signals-supplement.md)和[插件设计](docs/design/plugins-mvp.md)；存储采用 PostgreSQL，同库按模块划分 schema，可靠事件投递使用 NATS JetStream 与 Outbox/Relay，选型见 [ADR-0001](docs/adr/0001-storage-and-runtime-modules.md)。

## 本地开发与验证

后端使用 Python 3.12 和 `uv` workspace。安装依赖与提交前钩子：

```bash
uv sync --locked
uv run pre-commit install
```

提交前运行：

```bash
uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest
uv run python tools/check_docs.py --base origin/dev
```

`contracts/` 保存公共 Schema、示例与类型登记；`libs/` 提供 Python 契约和存储 SDK；`tests/` 放跨模块测试，模块自身的测试随模块维护；`fixtures/` 为合成样本预留。`deploy/` 放镜像与 Compose 配置；`tools/` 既有检查工具，也有被镜像使用的 worker 和运维入口。CI 额外运行 Web、导出器和隔离集成测试，模型使用回放或替身。[隔离部署](modules/core/storage/ai-docs/deployment.md) · [验证与验收](ai-docs/verification.md)

## 协作与文档维护

- `dev` 是集成分支，功能分支提 PR 到 `dev` 并 squash 合并；`main` 是稳定分支，由 `dev` 提 PR 并以合并提交合入。两者均不直推、不强推、不改写已推送历史。提交用 Conventional Commits；PR 说明设计、契约、代码与测试的变动，由对应负责人审核，CI 通过不能替代人工审核。
- 真实录音、转写、GPS、手机信息、真实人名、标注与凭据不进仓库。`deploy/.env` 不入 Git；示例用 [`deploy/.env.example`](deploy/.env.example)，其他运行凭据放受保护的配置。真实数据外发、付费模型调用及真实外部写入须另行确认。
- 本 README 是人和 AI 的仓库总规范。`docs/` 写行为与决策，模块 README 写职责和用法，`ai-docs/` 写实现和验证。`accepted` 是已采纳的目标，不是已实现；`proposed` 不改变现行规则。旧稿整份被替代时，保留其中仍有效的内容、修正链接并删除旧稿，历史从 Git 追溯。
- 改变功能、模块职责或跨模块保证，须负责人批准；否则写成提案。公共契约字段只增不删、不改义，由存储负责人和集成负责人共同审核。保留原 `reviewed-by` / `reviewed-at`，只由审定人填写；AI 可起草和维护，但不代为批准。设计、契约与实际行为冲突时报告，不静默改义。

[文档导航与维护规则](docs/README.md) · [已确认决策](docs/decisions/mvp-confirmed-decisions.md) · [专题与待评审提案](docs/proposals/README.md) · [AI 协作约束](AGENTS.md)
