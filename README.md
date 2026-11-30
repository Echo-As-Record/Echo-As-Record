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

采集渠道、预处理模块和应用是扩展点，可以按模块增加或替换；这不意味着现已支持任意第三方插件或热安装。手机采集端在独立的 [EarRecorder](https://github.com/Echo-As-Record/EarRecorder) 仓库。更多职责边界见[架构设计](docs/design/channel-extensions.md)，具体模块入口见[文档导航](docs/README.md#按模块阅读)。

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
