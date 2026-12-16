---
audience: human
doc-type: guide
---

# 文档导航与维护规则

## 1. 从问题进入

| 想了解什么 | 入口 |
|---|---|
| 系统如何分工，数据如何流动？ | [架构与规则](#理解架构与规则)：先看数据流，再看主设计。 |
| 为什么要渐进重构，下一步做什么？ | [重构路线图与交接点](proposals/incremental-refactor.md)：里程碑、验收目标与尚待评审的边界。 |
| 我负责的模块怎么用？ | [按模块阅读](#按模块阅读)：先读模块 README，往下找工程说明。 |
| 已做到哪里，怎么验证？ | [当前实现与设计差距](../ai-docs/status.md)、[验证与验收指南](../ai-docs/verification.md)。 |
| 多个用户怎样共用一套服务？ | [多用户与共享推理](design/multiuser.md)：私有空间、框架绑定与双账号预览。 |
| 第三方模块怎么接？ | [开发第三方 Ear 模块](modules/third-party-module.md)：清单、SDK、授权与运行。 |
| 手机客户端怎么接？ | [设备交换与材料提交](modules/device-exchange.md)、[兼容手机客户端协议](modules/phone-client-protocol.md)、[EarRecorder 双端同步守则](https://github.com/Echo-As-Record/EarRecorder#双端同步守则)（独立仓库）。 |
| 某项提议是否生效？ | [已确认决策](decisions/mvp-confirmed-decisions.md)、[专题决策与待评审提案](proposals/README.md)。 |
| AI 开发从哪里开始？ | [AGENTS.md](../AGENTS.md)、[工程文档入口](../ai-docs/README.md)。 |

### 理解架构与规则

> 当前 MVP 不再随上游变更自动重判下游结果。旧设计中的依赖分析、自动重判及相应验收步骤不适用于当前版本；来源登记仍可用于追溯。见[实施边界](../ai-docs/status.md)。

- [主框架与模块的运行边界](design/module-lifecycle.md)：两种最小集合、四类模块、兼容与卸载。
- [数据流与模块边界](design/channel-extensions.md)：采集渠道、源材料、数据处理、记录和应用如何衔接；[术语表](glossary.md)给出词义和代码标识。
- [系统设计 v1.2](design/design-v1.2.md)：产品和业务规则；[模块间信号](design/signals-supplement.md)解释谁发事件、谁处理和如何确认完成。
- [动态插件 MVP](design/plugins-mvp.md)规范授权、生命周期和补处理；[架构决策](adr/0001-storage-and-runtime-modules.md)解释持久化与总线选型。
- [工作分解](design/work-breakdown-v1.2.md)规定模块职责、交付与验收；不据此判断分支或实例状态。

### 按模块阅读

| 领域 | 模块入口 |
|---|---|
| 核心 `modules/core/` | [材料收件与分派](../modules/core/materials/README.md)、[手机上传与兼容传输](../modules/core/ingest/README.md)、[存储](../modules/core/storage/README.md)、[模型网关](../modules/core/llm_gateway/README.md)、[API 与 Web 宿主](../modules/core/api/README.md) |
| 采集 | 手机采集在 [EarRecorder](https://github.com/Echo-As-Record/EarRecorder)；服务端接收格式见[设备交换协议](modules/device-exchange.md) |
| 数据处理 `modules/preprocessing/` | [录音](../modules/preprocessing/recording/README.md)、[位置](../modules/preprocessing/location/README.md) |
| 活动与笔记的内部工具 | [活动提取与生成](../modules/applications/activity_notes/activity/README.md) |
| [客户端辅助服务](design/channel-extensions.md#客户端辅助服务) | [收件记录](../modules/client_support/raw_materials/README.md)查询收件回执。[我的设备](modules/device-exchange.md)由设备交换接线。 |
| 应用 `modules/applications/` | [活动与笔记](../modules/applications/activity_notes/README.md)、[时序记录](../modules/applications/sequential_records/README.md)、[实验性人物记忆](../modules/applications/habit/README.md) |

隔离运行见[存储部署与备份](../modules/core/storage/ai-docs/deployment.md)和[收件配置与验收](../modules/core/materials/ai-docs/operation.md)。

## 2. 放在哪里

| 内容 | 位置 | 示例 |
|---|---|---|
| 功能、核心逻辑、模块边界、验收 | `docs/design/`、`docs/modules/` | 依赖什么时候过时、谁能改规则 |
| 待决的产品或跨模块变化 | `docs/proposals/` | 仍待决的行为变化；已决提案若仍是唯一规范则保留，已由现行文档覆盖的旧稿删除 |
| 重要架构决策及取舍 | `docs/adr/` | 存储是服务还是库、数据库和总线选型 |
| 面向人的模块入口 | `modules/<类别>/<模块>/README.md` | 模块职责和设计/实现入口，不重复完整设计 |
| 工程导航、实现和测试 | 根或模块的 `ai-docs/` | 表结构、函数定位、故障排查 |
| 可复用的验收与当前实现差距 | `ai-docs/verification.md`、`ai-docs/status.md` | 一处定义验证口径、一处标注代码基线；不复制旧 PR 的结果 |
| 机器验证的公共结构 | `contracts/` | Schema、正反例；行为含义由设计解释 |

跨模块 API 的行为保证给人读；参数、代码示例、实现路径给 AI 读。必要时拆分并双向链接，不以“很技术”为由把核心规则藏进工程笔记。

## 3. 元数据和决策状态

除 `.github/` 的 issue/PR 模板外，Markdown 使用简单的单行 front matter：

| 字段 | 要求 |
|---|---|
| `audience` | `human` 或 `ai`；`docs/` 与普通 README 为 human；任意层级 `ai-docs/` 及根 `AGENTS.md` 为 ai |
| `doc-type` | `design`、`proposal`、`decision`、`reference`、`guide`、`status` |
| `status` | design/proposal/decision 必填：`proposed`、`accepted`、`superseded`；其他类型可省，有值也须使用这三者 |
| `superseded-by` | status 为 superseded 时必填，指向相对本文的仓库内替代文件 |
| `based-on` | AI 文档必填，人读汇总建议填写；自由文本注明依据文档、代码提交或授权来源，不作为自动路径校验 |
| `generated-by`、`generated-at` | 可选的起草来源，不决定目录与效力 |
| `reviewed-by`、`reviewed-at` | 可选且成对；保留历史记录，只由本人填写，日期为 YYYY-MM-DD |

- **proposed**：待评审方案。当前行为以已采纳的设计为准。
- **accepted**：负责人已明确采纳。采纳依据应在文档或 PR 中可追溯；不能靠 AI 改字段制造批准。
- **superseded**：不再作为当前决定。将仍有效且未被覆盖的内容并入现行文档，更新引用后删除旧稿，不另设归档目录。确需暂留的旧稿指向现行替代文档；历史通过 Git 追溯。
- guide/reference/status 是导航、说明或现状，不因省略 status 而自动成为生效规范。混合“目标/现状/计划”时必须分节标清。
- 原有 reviewed 字段保留原值。新正文的审核通过 PR 完成，不因继承旧日期就视为已审。

校验器只支持简单单行 `key: value`，不要使用多行 YAML 或复杂集合。文档正文仍可正常使用 Markdown。

## 4. 修改流程

1. 判断是功能/核心语义变化，还是不改义的说明维护、实现同步。
2. 前者先形成 proposed 提案，写明现状、变化、影响模块和验收；负责人明确批准后再同步设计、契约、实现、测试。
3. 后者在授权任务范围内直接维护相应文档，避免重复定义。AI 可以起草人读文档。
4. 将未解决的设计/代码偏差写明，不通过“迁移文档”悄悄决定产品行为。
5. 删除旧稿时，导航链接改指现行入口；仅为说明历史取证而保留的引用可指向固定 Git 提交。更新链接并运行全部提交前检查。`--base origin/dev` 输出人工复核清单，不再强制刷新历史审核字段。

`tools/check_docs.py` 校验受支持的本地 inline 链接是否指向仓库内文件。分别检查外链和标题锚点；设计采纳由负责人确认。

## 5. 如何区分设计、实现与历史

- 当前目标见[架构与规则](#理解架构与规则)和[决策索引](decisions/mvp-confirmed-decisions.md)。
- `accepted` 标记设计决定。实际行为看模块 README、契约、测试和源码；工程验证按注明的基线查阅。
- 一份文档混有有效指引和过时状态时，保留并核对可操作的部分，删去或纠正过时段落，不按日期或文件名整份删除。
