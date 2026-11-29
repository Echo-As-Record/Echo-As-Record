---
audience: human
doc-type: proposal
status: proposed
generated-by: Claude (AI)，应 YijieYing 要求起草
generated-at: 2026-11-30
based-on: origin/dev 85b0a83（#37 合入后）的目录与 pyproject；README.md 第 2 节目录表；docs/adr/0001-storage-and-runtime-modules.md；docs/proposals/phone-recorder-extraction.md（accepted）；docs/modules/phone-client-protocol.md；草稿 PR #39（integration/ear-channels-gps 702f940，含已合入该分支的 #40、#41）的 docs/design/channel-extensions.md 与新增文件；部署目标来自 YijieYing 2026-11-29 的说明；D1～D5 结论与 ay-tony 对四类分法的补充说明（经 YijieYing 转述）来自 2026-11-30；services/adapters/src/ear_adapter/recognition_{process,long}.py 与 tools/ear_legacy_recognition_worker.py（现有识别路径）
---

# 提案：面向服务器部署的仓库结构调整

> **状态：proposed，未采纳。** 本文提议目录与部署边界的调整，不改变①–⑦ 的职责、数据契约或产品行为；模块编号①–⑦ 和模块身份保持不变。第 7 节记录了 D1～D7 的讨论结论（D2、D3、D5、D6 已定，D7 倾向已明，D1、D4 待联动和 Flutter 重构），提案整体仍待正式采纳。涉及他人负责的模块（③④、#37 与 #39 的录音和 Web 代码）须与对应负责人确认后再动代码。搬迁时不改函数语义，只移动位置、改导入和部署配置。

## 1. 背景

部署目标已经变化：**①–⑦ 的基本功能和模型计算服务放到服务器上**，用户侧有**一个 PC 端和一个手机端**。仓库是按“家里一台 Mac + 旧 Ear”的形态长出来的，接入服务器形态时有以下问题。

| # | 现状 | 问题 |
|---|---|---|
| P1 | `services/adapters` 一个包里有 `ear_adapter`、`geo_adapter`、`librechat_adapter` 三个来源适配器，还有模型推理（`recognition_decode/process/long.py`、`native_pipeline.py`）和 #37 加的录音收件队列与常驻 worker（`recording_intake.py`、`recording_worker.py`、`native_worker_cli.py`） | ② 同时承担接收排队和模型计算；几个适配器装在一个包里，无法按插件单独增减 |
| P2 | 模型计算散在多处：② 内的识别代码；`tools/ear_legacy_recognition_worker.py`、`tools/ear_native_once.py`；`deploy/legacy_ear.py`；旧 Ear 仓库（octopus-service-ear）；本地未合入的实时转写 `services/transcription`；#40 又新增 `tools/ear_recording_offline*.py`（含 jail、cuda 版本）与 `deploy/Dockerfile.recording-offline` | 没有一个服务对“ASR / 声纹 / 环境声”负责；无法单独部署到计算节点 |
| P3 | 录音上传入口分在两处：`services/ingest`（手机直连 / 配对 / 中继、Octopus 封口入口）与 ⑥ 的网页上传（#37）；队列代码在 ② | 入口、鉴权和容量限制分在两个服务里；`ear-ingest` 还因此依赖了 `ear-adapter` |
| P4 | `tools/` 里有生产 worker（`mvp_worker.py`、`real_sample_runtime.py`；#39 又加 `ear_recording_preprocess.py`、`ear_module_broker.py`、`ear_channel.py`）；`deploy/` 里有 Python 运行时（`adapter.py`、`runtime.py`、`api_gateway_runtime.py`、`legacy_ear.py`）、7 个用途重叠的 compose 文件，#39 又加 `deploy/systemd/` | 运行代码不在任何模块里，没有负责人和测试归属；不清楚服务器该用哪份部署配置 |
| P5 | 旧 Ear 兼容代码与新代码交织（② 的 Evidence API 读取、旧识别 worker、ingest 的 Brain inbox 模式、`deploy/legacy_ear.py`） | 旧 Ear 退役时无法整块删除 |
| P6 | `services/` 下核心模块、实验插件（`habit`）和端侧入口（`ingest`）平级；#41 拆出的“活动与笔记”“时序记录”两个应用仍在 ⑥ 的包里 | 看不出哪些模块可以插拔 |
| P7 | 根 `tests/` 同时放 e2e、部署镜像检查和单个 worker 的测试 | 测试归属不清 |

P2、P4 中标明 #39、#40 的文件只在草稿分支上，尚未进入 dev。

## 2. 目标

- **按四类组织模块。** 采用 #39（草稿）设计中的分法：预处理、活动提取与生成、应用、基础设施。ay-tony 的补充说明：② 适配器与 ③ 归属属于预处理；④ 属于活动提取与生成；上层应用属于应用；数据库、总线、大模型入口等属于基础设施。预处理和应用两类做成插件形式，可以自由增减。
- 模型计算成为可单独部署、可替换后端的服务。
- 手机、PC、网页的录音上传共用一个采集渠道和一份协议。
- 旧 Ear 兼容代码集中到一处，退役时整块删除。
- 运行代码都归到所属模块，`tools/` 和 `deploy/` 只放工具和配置。

**不在范围内：** 不改数据契约、事件、模块身份；不改 EarRecorder 现有的上传协议；不决定服务器选型和网络拓扑的具体参数。

## 3. 模块归类

| 类别 | 模块 | 插件化 |
|---|---|---|
| 预处理 | 录音（上传入口 ingest + 录音预处理，含收件队列）、GPS、LibreChat、微信（提案中）、③ 归属 | 可增减；第三方不能因此取得核心记录的写权 |
| 活动提取与生成 | ④ | 不开放 |
| 应用 | 活动与笔记、时序记录（#41 从 ⑥ 拆出）、habit 人物记忆（暂定） | 可增减 |
| 基础设施 | ① 存储、权限与事件（含 PostgreSQL、NATS）、⑤ 依赖调度与重判分发、⑦ 大模型入口、计算服务 inference、⑥ 的查询 API / MCP / Ear Web 宿主与统一设置 | 不开放 |

- ⑥ 分成两半：查询 API、MCP、Web 宿主和设置属于基础设施；挂在宿主上的结果页面属于应用。
- inference 归基础设施：它和 ⑦ 一样是共享的计算资源，不写 ①，部署在服务器还是本地只是配置不同（3.4、D3）。
- ingest 归预处理：它是“录音上传”这个采集渠道的入口。#39 的设计要求每个渠道维护自己的入口、凭据、进度和失败恢复；手机、PC、网页上传都属于这一个渠道，GPS 是另一个渠道。

## 4. 目标结构

### 4.1 目录（阶段 B，见第 6 节）

```text
contracts/
├── events/ records/ registry/   现有 JSON Schema，不动
└── client-protocol/             新增：录音上传协议的机器向量（从 services/ingest/tests/vectors 移来）
libs/                            不动：ear_contracts、ear_storage_client
services/
├── infra/
│   ├── storage/       ①
│   ├── dependency/    ⑤
│   ├── llm_gateway/   ⑦
│   ├── inference/     计算服务（新增）
│   └── api/           ⑥ 的查询 API、MCP、Ear Web 宿主与设置
├── preprocess/
│   ├── recording/     录音渠道：ingest 入口 + 录音预处理与收件队列（现 ear_adapter 录音部分）
│   ├── gps/           现 geo_adapter 与 #39 的 GPS 收件
│   ├── librechat/     现 librechat_adapter
│   └── attribution/   ③
├── extraction/        ④
└── apps/
    ├── activity-notes/   活动与笔记
    ├── timeline/         时序记录
    └── habit/
deploy/
├── server/       一份 compose，用 profile 区分 core / workers / edge / compute
├── dev/          本机开发与隔离验收（real-sample 等）
└── legacy/       旧 Ear 兼容（legacy_ear.py、Brain inbox 相关配置），整块待删
tools/            只放开发与仓库维护脚本
tests/
└── e2e/          跨模块端到端；单个服务的测试回到所属模块的 tests/
```

- 每个预处理和应用模块是独立的包，带自己的安装清单（#41 的清单机制），可以单独安装和卸载。
- 按类别建一级目录已定（D6）。

### 4.2 服务器上的数据流

```text
手机 / PC / 网页 ──HTTPS──▶ 录音渠道入口 ingest ──收件队列──▶ 录音预处理 ──AppendRaw──▶ ① storage
                                                                │   ▲                     │
                                                                ▼   │                   事件
                                                          inference（识别结果）          ▼
                                                                                   ③ ④ ⑤ 及其他插件
⑥ 查询 API / Web 宿主 ◀── 读 ① ──── 应用（活动与笔记、时序记录…）
④ ──▶ ⑦ llm_gateway ──▶ 模型提供方
```

- ① 仍是唯一的数据库与事件来源；ingest 和 inference 都不写 ①。
- ingest 只负责“收下并持久化”，写的是收件队列；录音预处理是唯一把录音写成原始记录的模块（与 #37 的写入边界一致）。
- inference 是无状态的 HTTP 服务，录音预处理只通过接口调用它，不 import 模型代码。

### 4.3 部署分层

目录回答“它是什么”，部署 profile 回答“它跑在哪”。

| profile | 包含 | 说明 |
|---|---|---|
| core | PostgreSQL、NATS、① storage、relay、管理 worker | 现 `compose.yaml` |
| workers | 预处理插件、④、⑤ | 现 `compose.mvp-workers.yaml` 并入 |
| edge | ingest、⑥ API 与 Web 宿主 | 对公网的只有这一层，统一 HTTPS 入口 |
| compute | inference、⑦ | 可放在独立计算节点；⑦ 的 New API / Octopus 变体作为配置而不是单独 compose |

### 4.4 计算服务 inference

**作用。** inference 自己运行模型：输入一个音频窗口，返回转写、局部说话人、声纹、环境声和模型版本回执。它不收别人的结果，不写 ①，也不保存数据。录音预处理负责切窗口、调用 inference、把结果写成原始记录。它是设计中“封装现有 Ear 基础处理模块”的服务化形态；“inference”这个名字是 2026-11-29 在本提案讨论中新起的，此前仓库里没有。

**现状对照。** 目前没有这个服务，识别结果有两条来路：

| 路径 | 谁算 | 预处理怎么拿 |
|---|---|---|
| 旧 Ear 路径 | 旧 Ear 自己跑模型 | ② 经 Evidence API 读旧 Ear 已算好的结果 |
| 原生路径（#16、#37，#40 加隔离执行） | ② 为每个 1–30 秒窗口起一个子进程，离线加载旧 Ear `eef64ce` 的 MOSS、ECAPA、PaNNs | 读子进程输出的 JSON |

原生路径每个窗口都可能冷启动模型，模型代码挂在 ② 和 `tools/` 下，不能单独部署。inference 先取代原生路径：模型常驻、只加载一次，经 HTTP 调用，#40 的无网络隔离执行作为 inference 的运行约束保留。旧 Ear 路径随阶段 B 退役。以后换新模型，只换 inference 的后端，预处理不变。

**部署位置。** 默认由服务器提供；对隐私有要求且机器性能足够的用户可部署在本地，录音预处理只改调用地址。只把计算放本地，录音引用、转写和声纹仍写进服务器上的 ①，数据仍在服务器上；要数据不出本机，需要整套本地部署，即设计 v1.2 的“一人一套”。

| 组合 | 数据位置 | 用途 |
|---|---|---|
| 全部在服务器 | 服务器 | 默认 |
| 全部在本地 | 本机 | 隐私要求高的用户 |
| ①–⑦ 在服务器、inference 在本地 | 服务器 | 只省服务器计算资源，不提供隐私保护 |

**服务器部署与本地部署的差别。** 代码和镜像相同，差别在配置与运维：

- 用户数：MVP 前提是一人一套，多用户隔离是“以后”。服务器给多人用时，要么每人一整套，要么提前做多租户（会改 ① 和所有模块）。本提案不做多租户，按每人一套部署。
- 对外入口：服务器需要域名、TLS、令牌签发和撤销；⑥ 的关闭令牌检查测试模式只限回环来源，服务器上不可用。
- 仅本地的功能：⑦ 的 Codex 后备（提案限本地部署）、微信适配器（回环访问 wechat-lens）、LaunchAgent 常驻、手机配对与中继。
- 运维：服务器要做备份、磁盘配额、监控；本地要处理睡眠时收不到上传。
- 计算：服务器需要 GPU / NPU（如 vps-hw 的 Ascend）；本地取决于用户机器。

### 4.5 端侧与联动

**端侧形态。**

- 客户端不放在本仓库（延续 #25）。手机端 EarRecorder 计划改为基于 Flutter 重构，名字不变。PC 端以后可能开麦采集；在此之前，PC 上看结果用的是 Ear Web。
- 客户端只依赖[手机客户端协议](../modules/phone-client-protocol.md)与 `contracts/client-protocol/` 的向量。协议扩为“录音上传协议”，PC 采集也按它实现；Flutter 版 EarRecorder 也实现这份协议，不沿用 Octopus Brain 的上传接口（#37 已指出其段时间字段不统一）。
- 应用按终端分别适配前端（#39 的设计不要求各端同一种界面）。

**手机与 PC 联动的方向（待细化，D1）。** 以下是阶段 B 的设计方向，现在不实现，只保证阶段 A 的改动不堵死它：

1. **设备登记。** 同一个用户部署下，每台设备有自己的设备身份和可单独撤销的上传令牌，用扫码等方式绑定到服务器。服务器有固定域名后，这一步取代现在的 mDNS 配对（与 D4 一起定）。
2. **各自采集、各自上传。** 两端独立录音，不依赖对方在线，也不在两端之间直连；都经录音上传渠道交给服务器。
3. **统一时间。** 两端都上报绝对时间（会话起点加段偏移），上传时附带设备时钟相对服务器的偏差。精细对齐（毫秒级）在服务器上由预处理做，例如两路音频的互相关。
4. **两路记录分开保存。** 遵循 #39 设计“不把时间接近或文字相似的材料视为同一来源”，两台设备的录音各自成为独立的时序记录，不在入口处合并。
5. **双重印证作为以后的预处理插件。** 它读取时间重叠的两路记录，判断是否同一场景，用于说话人判断（离哪支麦更近）、转写互补和置信度；只写自有结果，不覆盖原始记录。
6. **控制联动（可选，更晚）。** 一端开始录音时经服务器通知另一端，而不是端到端直连。
7. **两端代码分开，协议共用（D7）。** PC 采集端和 EarRecorder 不共用工程，只实现同一份录音上传协议，并用同一组测试向量验证。

## 5. 搬迁对照

| 现位置 | 去处 | 阶段 |
|---|---|---|
| `services/ingest/tests/vectors` | `contracts/client-protocol/`，接收端测试改为引用这里 | A |
| `tools/mvp_worker.py`、`tools/real_sample_runtime.py`、#39 的 `ear_recording_preprocess.py`、`ear_module_broker.py`、`ear_channel.py` | 对应模块的入口或 `deploy/dev/`，以实际调用方为准逐个确认 | A |
| `deploy/adapter.py`、`runtime.py`、`api_gateway_runtime.py` | 对应模块的入口；部署目录只留配置 | A |
| `deploy/compose.*.yaml`（7 个）、#39 的 `deploy/systemd/` | `deploy/server/`（带 profile）+ `deploy/dev/` | A |
| `deploy/legacy_ear.py` 与 Brain inbox 配置 | `deploy/legacy/` | A |
| `recognition_decode.py`、`recognition_process.py`、`recognition_long.py`、`native_pipeline.py` 的模型调用部分；`tools/ear_legacy_recognition_worker.py`、`tools/ear_native_once.py`；#40 的 `tools/ear_recording_offline*.py`、`Dockerfile.recording-offline` | `services/inference`（原生）或 `deploy/legacy/`（依赖旧 Ear 的部分）；切窗口和转原始记录的部分留在录音预处理 | A |
| ⑥ `recording_upload.py` 的接收与暂存 | ingest；⑥ 只保留页面（D2） | A |
| 根 `tests/` 下单服务测试 | 所属模块的 `tests/`；`tests/e2e/` 保留 | A |
| `services/adapters` 的三个适配器、`recording_intake.py`、`recording_worker.py` | 拆成 `preprocess/recording`、`gps`、`librechat` 三个独立包，各带清单；收件队列与 ingest 同属录音模块 | B |
| `services/attribution` | `preprocess/attribution` | B |
| `services/storage`、`dependency`、`llm_gateway`、`api` | `infra/` 下 | B |
| ⑥ 内“活动与笔记”“时序记录”的页面与适配器、`services/habit` | `apps/` 下各自独立的包 | B |

## 6. 分步实施

PC 与手机的联动还没做好，现在是 demo 阶段，因此分两个阶段。每一步单独一个 PR，CI 全通过后再做下一步。

**阶段 A：现在就能做，不受联动影响。** 等 #39 合入 dev 后开始，避免与它的 1.6 万行冲突。

1. 协议向量移到 `contracts/client-protocol/`。不改运行行为。
2. 整理 `deploy/` 和 `tools/`：合并部署配置为 profile，运行代码归入所属模块，建 `deploy/legacy/`。服务器部署从这一步起有唯一入口。
3. 拆出 inference：先定接口（输入窗口、输出与回执格式），录音预处理改为经 HTTP 调用；保留进程内后端作测试替身。
4. 网页上传请求改发 ingest（D2），ingest 去掉对 ② 的依赖。

**阶段 B：手机与 PC 联动稳定后再细化。**

5. 按四类重排目录，把 ② 拆成独立的预处理插件包，把应用从 ⑥ 中拆成独立包（D6）。
6. 定 ingest 和设备登记的最终形态，决定配对与中继的去留（D4），实现 4.5 的联动方向（D1）。
7. 旧 Ear 退役：服务器链路验收后删除 `deploy/legacy/`、② 的 Evidence API 读取和 ingest 的 Brain inbox 模式。

阶段 A 的第 2、3、4 步和阶段 B 的第 5 步会碰 ay-tony 的录音与 Web 代码，须先与他确认；碰 ③④ 的只有路径和导入，须告知现负责人。

## 7. 决定与待定事项

“已定”是 YijieYing 2026-11-30 在讨论中的答复，提案整体仍为 proposed，待正式采纳。

| # | 问题 | 结论 |
|---|---|---|
| D1 | PC 端做什么，手机与 PC 怎么联动 | **方向已列（4.5），细节暂缓。** PC 以后可能开麦采集，与手机录音互相印证；等 PC 和手机做好联动再细化。阶段 A 只保证每台设备带自己的设备身份、两路记录分开保存 |
| D2 | 网页上传归谁 | **已定：** 页面留在 ⑥，上传请求直接发给 ingest；⑥ 不再接收和暂存大文件 |
| D3 | 计算部署在哪 | **已定：** 默认由服务器提供；对隐私有要求且机器性能足够的用户可部署在本地。隐私需要整套本地部署，见 4.4 |
| D4 | 手机配对与中继 | **待定，取决于 EarRecorder 的 Flutter 重构。** 保留、改写还是删除，看 Flutter 架构与录音上传协议的兼容情况，与 4.5 的设备登记一起定。在此之前 ingest 保留现有配对与中继 |
| D5 | inference 的名字与位置 | **名字已定为 `inference`**（含义见 4.4，并已写入[术语表](../glossary.md)），归基础设施。先放本仓库，接口稳定后可按 README“基础处理模块在各自仓库维护”的说法拆出；README 的表述在采纳时统一 |
| D6 | 是否按类别建一级目录 | **已定：** 按 4.1 建 `infra/`、`preprocess/`、`extraction/`、`apps/`，目录即类别；安装清单仍各自声明类别。一次性改很多路径，放在阶段 B |
| D7 | PC 采集端是否与 Flutter 版 EarRecorder 共用工程 | **倾向不共用，待确认。** 两端的采集方式、权限和后台运行限制差别大，发布节奏和负责人也可能不同，共用工程会互相牵制。两端只共用录音上传协议，各自用 `contracts/client-protocol/` 的向量验证兼容；PC 端技术栈定下后，若两端都用 Dart，可以再考虑抽一个只含协议与时间处理的小包 |

## 8. 影响与验收

- **影响模块**：阶段 A 主要影响 ②（移出推理）、⑥（上传）、ingest 和部署；阶段 B 会改动所有模块的路径，但不改职责和身份。
- **术语**：与 #39 的“采集渠道、源材料、输入预处理、时序记录、活动提取与生成、应用、基础设施”保持一致，不另起同义词。[术语表](../glossary.md)已有“端侧、计算与部署形态（提案，未采纳）”一节；#39 合入后，该节与 #39 的“采集到应用”一节合并核对。
- **文档同步**：README 第 2 节目录表、`docs/README.md` 的手机客户端入口、各模块 README 与 `ai-docs`、`ai-docs/plans/mvp-implementation.md`，随各步一起改。
- **每步验收**：README 的提交前检查全部通过；e2e 8 步流程通过；第 2 步后用 `deploy/server` 在隔离环境起全栈；第 3 步后经 HTTP 调 inference 的结果与进程内一致（用 #37 的确定性识别器对照）；第 4 步后录音上传协议向量全部通过，且手机、网页两个入口的去重结果与现状一致；第 5 步后每个预处理和应用插件都能单独卸载，其余模块照常运行。
- **不验收**：真实模型吞吐、真机上传、手机与 PC 的实际联动（属上线前另行验收）。
