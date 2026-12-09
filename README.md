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

直角框表示模块，圆角框表示数据。底部的基础设施为整条流程提供公共能力。

#### 例子：一场会议怎样变成笔记

1. **采集得到源材料。** 假设你用手机录下一场项目讨论，手机采集渠道先拿到音频文件，随后由预处理生成转写。同一个渠道也可以产出一批 GPS 点。服务端分别收件，把录音和 GPS 交给对应的预处理模块；没有 GPS，录音也能照常处理。
2. **预处理生成时序记录。** 录音预处理把音频变成带时间的转写、说话人和环境音记录。判断「哪一段是谁说的」也是录音预处理的职责，认不出身份仍可保留转写。位置预处理独立处理 GPS 点和地点归属。
3. **活动提取产生笔记与动作建议。** 提取模块从时序记录中划出「项目讨论」这场活动，再按你的会议规则生成 Markdown 笔记。假如会上约定「周五前发草稿」，Ear 还可以建议创建一条提醒；提醒建议先由你审核，再由系统执行。

如果 Ear 认错了说话人，你可以直接纠正人物归属，原始录音继续保留。依赖分析找出可能受影响的结果，再由各自的负责模块判断是否需要更新。

**演示数据库边界。** 新演示库分别由录音模块写 `person_attribution`、位置模块写 `place_attribution`。请按[存储初始化说明](modules/core/storage/ai-docs/deployment.md#9-mvp-core-轮廓初始化opt-in仅新空库)使用独立新库。本版本不支持旧统一归属数据库，不迁移、接管或自动删除其中的数据。这里的“旧库”不是[旧 Ear 采集渠道](modules/collection/legacy_ear/README.md)：后者仍可读取明确选取的源材料，交给录音模块转换。

### 服务部署位置

![服务部署位置：全流程位于服务端；或由客户端采集并上传源材料；或在客户端采集并预处理后交接时序记录（设计方向，接入方式待定）。双色框代表两端各有一份。](docs/assets/ear-deployment-boundaries.svg)

**试用个人空间（候选版，非生产发布）。** 选一种方式：[Docker Compose](deploy/portable/compose/README.md) 在仓库根执行 `docker compose up`，要求 Linux x86-64、Landlock ABI ≥ 6；[原生 Linux 包](deploy/portable/native/README.md) 解压后进入发行目录，执行 `./ear start`（前台用 `./ear run`），要求 x86-64/glibc 和非特权用户命名空间，无需 Docker。按指南领取首次管理员凭据，打开 `http://127.0.0.1:18186/`。管理员在「设置 → 账号管理」创建普通账号；用户用自己的令牌登录，在「设置 → 账号」点「初始化个人数据环境」，等到显示「个人数据环境已就绪」。

两种候选版已在本地验证双账号开通、私有写入与重启隔离，不代表目标主机或跨版本升级通过。个人空间就绪不包含录音派工、模型调用、推理或 GPU。详见[双发行提案与验收范围](docs/proposals/portable-distributions.md)。

**可选多端同步。** 使用[带设备交换的原生包](deploy/portable/native/README.md#可选多端同步)或 [Compose 设备覆盖](deploy/portable/compose-devices.md)，配置合法的外部 HTTPS 来源。管理员从「设置 → 多端同步」启用；已初始化的用户从「我的设备」配对。支持录音和 Context 分别持久收件，不包含转写。基础包无需私有 SDK，不能只靠填域名开启此功能。

**既有受管宿主部署。** [新服务器部署指南](deploy/fresh-host/README.md)使用独立的宿主准入流程，由受信进程调用 Docker，要求可用的守护进程、用户映射和网络隔离。业务 API 和账号工作进程不应获得宿主 Docker socket。此模式不开录音派工，便携版不接管它的安装或数据。账号边界见[多用户与共享推理](docs/design/multiuser.md#运行边界)。

### 从模块分类看：谁负责什么

**`modules/` 按模块类型设置五个子目录，每种类型对应一个目录。** 下表列出五类职责和它们在本仓库的源码位置。

| 模块类型 | 源码目录 | 职责 |
|---|---|---|
| **基础设施** | `modules/core/` | 服务端为各环节提供收件与分派、数据库、事件总线、权限、依赖分析、模型网关和 Web 宿主。 |
| **采集渠道** | `modules/collection/` | 从设备或外部环境取材，只输出源材料。本目录下的 [`librechat`](modules/collection/librechat/README.md) 与 [`legacy_ear`](modules/collection/legacy_ear/README.md) 各自负责服务端取材；手机、电脑的本地采集代码归各自客户端。客户端负责采集，服务端基础设施统一收件。 |
| **预处理模块** | `modules/preprocessing/` | 在服务端把源材料变成时序记录。分为[录音](modules/preprocessing/recording/README.md)（含人物归属和旧 Ear 已识别结果转换）、[位置](modules/preprocessing/location/README.md)（含地点归属）和 [LibreChat](modules/preprocessing/librechat/README.md)。 |
| **活动提取** | `modules/extraction/` | 在服务端从时序记录中划分活动、选择规则，生成产物和动作建议。这是 Ear 的内置处理模块。 |
| **应用** | `modules/applications/` | 按权限使用时序记录、活动和产物等数据，为用户提供浏览和后续服务。 |

客户端采集、预处理和应用是第三方扩展点。受信的服务端模块用[统一清单与 SDK](docs/modules/third-party-module.md)接入。手机采集端在独立的 [EarRecorder](https://github.com/Echo-As-Record/EarRecorder) 仓库，采用 Flutter 界面和原生录音核心，面向 iOS 与 Android；接收协议见[手机客户端协议](docs/modules/phone-client-protocol.md)。更多职责边界见[架构设计](docs/design/channel-extensions.md)，具体模块入口见[文档导航](docs/README.md#按模块阅读)。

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

`contracts/` 保存公共 Schema、示例与类型登记。Python 接口包随能力提供方维护、可独立安装：框架提供[模块接入 SDK](modules/core/framework/sdk/README.md)，存储提供[客户端](modules/core/storage/ai-docs/interface.md)，录音、位置和 LibreChat 的业务数据契约分别放在对应预处理模块内。调用方依赖公开接口，不导入服务端内部实现。`tests/` 放跨模块测试，模块自身的测试随模块维护；`fixtures/` 为合成样本预留。`deploy/` 放镜像与 Compose 配置；`tools/` 既有检查工具，也有被镜像使用的 worker 和运维入口。CI 额外运行 Web、导出器和隔离集成测试，模型使用回放或替身。[隔离部署](modules/core/storage/ai-docs/deployment.md) · [验证与验收](ai-docs/verification.md)
