---
audience: human
doc-type: guide
reviewed-by: aytony
reviewed-at: 2026-10-30
---

# Ear（Echo As Record）

Ear 是面向个人部署的数据采集与应用平台。录音、位置和聊天等来源可以转成时序记录，供获得授权的应用使用。例如「活动与笔记」可从记录识别活动，按你的规则生成笔记和动作建议。

## Ear 的模型

### Ear 的数据流

![Ear 的数据流：采集渠道获得源材料，数据处理生成记录，应用按授权使用记录。](docs/assets/ear-data-flow.svg)

直角框表示功能环节，圆角框表示数据对象。底部的基础设施为整条流程提供公共能力。

#### 例子：一场会议怎样变成笔记

1. **采集得到源材料。** 手机录下一场项目讨论，得到音频文件。同一个采集渠道也可以交付一批 GPS 点，服务端分别确认收件。
2. **数据处理生成记录。** 转写、声纹和环境音处理器可处理同一份音频。GPS 由位置处理器处理。记录保留事件时间、来源和各自的结构化内容。
3. **应用使用记录。** 「活动与笔记」通过内部工具从记录中划分出「项目讨论」，按会议规则生成 Markdown 笔记，也可以根据「周五前发草稿」的约定生成待你审核的提醒建议。

如果 Ear 认错了说话人，你可以直接纠正人物归属，原始录音继续保留。纠正不会自动重写已有的活动、笔记或提醒建议。

**演示数据库边界。** 新演示库分别由录音模块写 `person_attribution`、位置模块写 `place_attribution`。请按[存储初始化说明](modules/core/storage/ai-docs/deployment.md#9-mvp-core-轮廓初始化opt-in仅新空库)使用独立新库。本版本不支持旧统一归属数据库，不迁移、接管或自动删除其中的数据。

### 服务部署位置

![服务部署位置：全流程位于服务端；或由客户端采集并上传源材料；或在客户端采集并处理后交接记录（设计方向，接入方式待定）。双色框代表两端各有一份。](docs/assets/ear-deployment-boundaries.svg)

**试用个人空间（候选版，非生产发布）。** 选一种方式：[Docker Compose](deploy/portable/compose/README.md) 先准备授权设备镜像和外部 HTTPS 来源，再在仓库根执行 `docker compose up`（不装 EarLink 时用 `docker compose -f compose.yaml up`），要求 Linux x86-64、Landlock ABI ≥ 6；[原生 Linux 包](deploy/portable/native/README.md) 解压后进入发行目录，执行 `./ear start`（前台用 `./ear run`），要求 x86-64 或 ARM64（CPU）、glibc 和非特权用户命名空间，无需 Docker。按指南领取首次管理员凭据，打开 `http://127.0.0.1:18186/`。管理员在「设置 → 账号管理」创建普通账号；用户用自己的令牌登录，在「设置 → 账号」点「初始化个人数据环境」，等到显示「个人数据环境已就绪」。

两种候选版已在 x86-64 本地验证双账号开通、私有写入与重启隔离，不代表目标主机或跨版本升级通过。个人空间就绪不包含录音派工、模型调用、推理或 GPU。详见[双发行提案与验收范围](docs/proposals/portable-distributions.md)。

**多端同步默认安装、默认停用。** [原生包](deploy/portable/native/README.md#可选多端同步)、[Compose](deploy/portable/compose-devices.md) 和[受管宿主](deploy/fresh-host/README.md)新装都需要授权的 EarLink 制品，缺少来源不会自动降级。无需设备交换时，分别在制包时传 `--without-earlink`、显式选择单个基础文件或在新站点设置 `device_exchange=false`。使用时须配置合法的外部 HTTPS 来源。管理员从「设置 → 多端同步」启用；已初始化的用户从「我的设备」配对。支持录音和 Context 分别持久收件，不包含转写。基础包无需私有 SDK，不能只靠填域名开启此功能。

**既有受管宿主部署。** [新服务器部署指南](deploy/fresh-host/README.md)使用独立的宿主准入流程，由受信进程调用 Docker，要求可用的守护进程、用户映射和网络隔离。业务 API 和账号工作进程不应获得宿主 Docker socket。此模式不开录音派工，便携版不接管它的安装或数据。账号边界见[多用户与共享推理](docs/design/multiuser.md#运行边界)。

### 模块与数据的职责

采集、数据处理和应用是三类功能模块。源材料与记录是它们交接的数据对象。基础设施提供收件与分派、存储、权限、事件、模型网关和 Web 宿主。[客户端辅助服务](docs/design/channel-extensions.md#客户端辅助服务)提供收件查询和设备管理等配套接口。

采集模块可以在仓库之外交付，例如 [EarRecorder](https://github.com/Echo-As-Record/EarRecorder)。处理器接收相容的源材料，生成应用可按授权使用的记录。平台提供预装应用，第三方可用[统一清单与 SDK](docs/modules/third-party-module.md)开发自己的处理器或应用。设计与代码入口见[架构设计](docs/design/channel-extensions.md)和[文档导航](docs/README.md#按模块阅读)。手机接入格式见[手机客户端协议](docs/modules/phone-client-protocol.md)。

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

`contracts/` 保存公共 Schema、示例与类型登记。框架提供[模块接入 SDK](modules/core/framework/sdk/README.md)，存储提供[客户端](modules/core/storage/ai-docs/interface.md)。录音与位置契约分别随所属模块维护；已归档聊天记录的[载荷契约](modules/core/framework/contracts/src/ear_contracts/chat.py)保留在公共契约包，不提供采集器。`tests/` 放跨模块测试，模块自身的测试随模块维护。`deploy/` 放镜像与部署配置，`tools/` 放开发和运维工具。[隔离部署](modules/core/storage/ai-docs/deployment.md) · [验证与验收](ai-docs/verification.md)
