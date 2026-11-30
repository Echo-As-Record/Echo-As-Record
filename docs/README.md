---
audience: human
doc-type: guide
---

# 文档导航与维护规则

## 1. 先理解系统，再阅读实现

`docs/` 让人理解系统做什么、为什么、边界在哪里、怎样验收；`ai-docs/` 让 AI 开发时找到代码、理解实现和完成验证。分类与作者无关，也不代表可信程度。人的审核不需要通读全部实现文档，AI 则必须阅读与任务相关的设计。

### 项目负责人和模块负责人

1. [项目总规范](../README.md)：协作、开发和提交规则。
2. [设计 v1.2](design/design-v1.2.md)：当前产品行为与核心逻辑；[渠道扩展设计](design/channel-extensions.md)概览数据流、模块分类和扩展边界。
3. [信号补充](design/signals-supplement.md)：模块通信和处理条件。
4. [工作分解](design/work-breakdown-v1.2.md)、[术语表](glossary.md)：职责、验收和公共标识。
5. ①相关：[存储职责与接口语义](modules/storage.md)。
6. [已确认决策](decisions/mvp-confirmed-decisions.md)、[插件 MVP](design/plugins-mvp.md)、[架构 ADR](adr/0001-storage-and-runtime-modules.md)。

### 手机客户端

- [手机客户端协议与固定测试向量](modules/phone-client-protocol.md)：Android 等新客户端的现状互操作依据。
- [手机采集端入口与双端同步守则](https://github.com/Echo-As-Record/EarRecorder#双端同步守则)（独立仓库 EarRecorder）：各端状态、功能对照、改协议的规则、给 Android 实现者的入门。

### AI 开发入口

阅读 [AGENTS.md](../AGENTS.md)，再从 [工程上下文索引](../ai-docs/README.md) 按需加载模块资料。不要一次加载全部文档，也不要跳过设计只依据代码猜测需求。

## 2. 放在哪里

| 内容 | 位置 | 示例 |
|---|---|---|
| 功能、核心逻辑、模块边界、验收 | `docs/design/`、`docs/modules/` | 依赖什么时候过时、谁能改规则 |
| 待决的产品或跨模块变化 | `docs/proposals/` | 仍待决的行为变化；已决提案若仍是唯一规范则保留，已由现行文档覆盖的旧稿删除 |
| 重要架构决策及取舍 | `docs/adr/` | 存储是服务还是库、数据库和总线选型 |
| 面向人的模块入口 | `services/<模块>/README.md` | 模块职责和设计/实现入口，不重复完整设计 |
| 工程导航、实现和测试 | 根或模块的 `ai-docs/` | 表结构、函数定位、故障排查 |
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

- **proposed**：尚未采纳，不覆盖已采纳行为；进入 `docs/` 或合入 `dev` 不改变状态。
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

链接检查只验证支持的本地 inline 链接是否指向仓库内文件，跳过外链、页内 anchor、受支持的代码块和 inline code；不检查标题 anchor，也不是完整 Markdown 解析器。语法范围见 `tools/check_docs.py` 的说明。CI 不验证人工是否真正理解或批准了设计。

## 5. 如何区分设计、实现与历史


- 当前目标以「先理解系统」一节链接的已采纳设计、工作分解与决策索引为准。旧稿被删除不代表其中所有提议都曾采纳。
- `accepted` 不代表代码已实现或经过新一轮逐字审核。实际行为看对应模块的 README、契约、测试和源码；工程文档中的历史验证只能说明当时的基线。
- 一份文档混有有效指引和过时状态时，保留并核对可操作的部分，删去或纠正过时段落，不按日期或文件名整份删除。
