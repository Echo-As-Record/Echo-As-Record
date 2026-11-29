---
audience: human
doc-type: proposal
status: proposed
generated-by: Claude (AI)，应 YijieYing 要求起草
generated-at: 2026-11-30
based-on: origin/dev 85b0a83（#37 合入后）的目录与 pyproject；README.md 第 2 节目录表；docs/adr/0001-storage-and-runtime-modules.md；docs/proposals/phone-recorder-extraction.md（accepted）；docs/modules/phone-client-protocol.md；部署目标（①–⑦ 与模型计算上服务器，另有 PC 端、手机端）来自 YijieYing 2026-11-29 的说明；D1～D5 结论来自 YijieYing 2026-11-30 的答复；services/adapters/src/ear_adapter/recognition_{process,long}.py 与 tools/ear_legacy_recognition_worker.py（现有识别路径）
---

# 提案：面向服务器部署的仓库结构调整

> **状态：proposed，未采纳。** 本文只提议目录与部署边界的调整，不改变①–⑦ 的职责、数据契约或产品行为。第 6 节记录了 D1～D5 的讨论结论（D2、D3、D5 已定，D1 暂缓，D4 待 EarRecorder 的 Flutter 重构），提案整体仍待正式采纳；涉及他人负责的模块（③④、#37 的录音队列）须与对应负责人确认后再动代码。搬迁时不改函数语义，只移动位置、改导入和部署配置。

## 1. 背景

部署目标已经变化：**①–⑦ 的基本功能和模型计算服务放到服务器上**，用户侧有**一个 PC 端和一个手机端**。仓库是按“家里一台 Mac + 旧 Ear”的形态长出来的，接入服务器形态时有以下问题。

| # | 现状（85b0a83） | 问题 |
|---|---|---|
| P1 | `services/adapters` 一个包里有 `ear_adapter`、`geo_adapter`、`librechat_adapter` 三个来源适配器，还有模型推理（`recognition_decode/process/long.py`、`native_pipeline.py`）和 #37 加的录音收件队列与常驻 worker（`recording_intake.py`、`recording_worker.py`、`native_worker_cli.py`） | ② 的职责是“来源 → 原始记录”，现在同时承担接收排队和模型计算；模型依赖与部署节点被绑在 ② 上 |
| P2 | 模型计算散在五处：② 内的识别代码；`tools/ear_legacy_recognition_worker.py`、`tools/ear_native_once.py`；`deploy/legacy_ear.py`；旧 Ear 仓库（octopus-service-ear）；本地未合入的实时转写 `services/transcription` | 没有一个服务对“ASR / 声纹 / 环境声”负责；无法单独部署到计算节点（如 Ascend 服务器） |
| P3 | 上传入口有三个：`services/ingest`（手机，直连 / 配对 / 中继）、⑥ 的网页上传（#37）、ingest 的 Octopus 封口入口（#37）；三者写同一个队列，但队列代码在 ② | 端侧入口、鉴权和容量限制分在两个服务里；`ear-ingest` 还因此依赖了 `ear-adapter` |
| P4 | `tools/` 里有生产 worker（`mvp_worker.py`、`real_sample_runtime.py`）；`deploy/` 里有 Python 运行时（`adapter.py`、`runtime.py`、`api_gateway_runtime.py`、`legacy_ear.py`）和 7 个用途重叠的 compose 文件 | 运行代码不在任何模块里，没有负责人和测试归属；不清楚服务器该用哪份 compose |
| P5 | 旧 Ear 兼容代码与新代码交织（② 的 Evidence API 读取、旧识别 worker、ingest 的 Brain inbox 模式、`deploy/legacy_ear.py`） | 旧 Ear 退役时无法整块删除 |
| P6 | `services/habit` 是实验插件，与①–⑦ 平级放在 `services/` | 读者难以区分核心模块与插件 |
| P7 | 根 `tests/` 同时放 e2e、部署镜像检查和单个 worker 的测试 | 测试归属不清 |

手机协议已有人读规范 [phone-client-protocol.md](../modules/phone-client-protocol.md)，但机器可校验的测试向量仍在 `services/ingest/tests/vectors`，PC 端和 Android 没有一个与接收端实现解耦的对照位置。

## 2. 目标

- 目录一眼能看出“部署在哪一层”：核心存储、处理 worker、端侧入口、计算。
- ①–⑦ 的分工保持不变，只把不属于它们的东西搬出去。
- 模型计算成为可单独部署、可替换后端的服务。
- 端侧（手机、PC、网页）共用一个入口和一份协议。
- 旧 Ear 兼容代码集中到一处，退役时整块删除。

**不在范围内：** 不改数据契约、事件、模块身份；不改 EarRecorder 的上传协议；不合并或拆分①–⑦；不决定服务器选型和网络拓扑的具体参数（见 D3）。

## 3. 目标结构

```text
contracts/
├── events/ records/ registry/   现有 JSON Schema，不动
└── client-protocol/             新增：端侧上传协议的机器向量（从 services/ingest/tests/vectors 移来）
libs/                            不动：ear_contracts、ear_storage_client
services/
├── storage/      ①  不动
├── adapters/     ②  只留"来源 → 原始记录"：录音（读收件队列 + 调 inference）、GPS、LibreChat、微信
├── attribution/  ③  不动
├── extraction/   ④  不动
├── dependency/   ⑤  不动
├── api/          ⑥  对外查询、页面、MCP；网页上传页面保留，但上传请求转给 ingest（见 D2）
├── llm_gateway/  ⑦  不动
├── ingest/       端侧统一入口：手机 / PC / 网页上传 → 持久收件队列（recording_intake 从 ② 搬来）
└── inference/    新增：模型计算服务（ASR、声纹、环境声，之后含实时转写）
plugins/
└── habit/        实验插件，从 services/ 移来
deploy/
├── server/       一份 compose，用 profile 区分 core / workers / edge / compute
├── dev/          本机开发与隔离验收（real-sample 等）
└── legacy/       旧 Ear 兼容（legacy_ear.py、Brain inbox 相关配置），整块待删
tools/            只放开发与仓库维护脚本；生产 worker 回到所属服务的入口
tests/
└── e2e/          跨模块端到端；单个服务的测试回到 services/<模块>/tests
```

### 3.1 服务器上的数据流

```text
手机 / PC / 网页 ──HTTPS──▶ ingest ──收件队列──▶ ② adapters ──AppendRaw──▶ ① storage
                                                   │    ▲                       │
                                                   ▼    │                    事件
                                                inference（识别结果回 ②）    ▼
                                                                       ③ ④ ⑤ workers
                                                                            │
                                       ⑥ api ◀── 读 ① ────────────────────┘
                                       ④ ──▶ ⑦ llm_gateway ──▶ 模型提供方
```

- ① 仍是唯一的数据库与事件来源；`ingest` 和 `inference` 都不写 ①。
- `ingest` 只负责“收下并持久化”，写入的是收件队列，不是原始记录；② 仍是唯一把录音写成原始记录的模块（与 #37 当前的写入边界一致）。
- `inference` 是无状态的 HTTP 服务：输入音频窗口，返回转写、声纹、环境声和模型回执。② 只通过接口调用它，不 import 模型代码。这样计算层可以在另一台机器上（如 vps-hw 的 Ascend），也可以换后端。

### 3.2 部署分层

| profile | 包含 | 说明 |
|---|---|---|
| core | PostgreSQL、NATS、① storage、relay、管理 worker | 现 `compose.yaml` |
| workers | ② ③ ④ ⑤ | 现 `compose.mvp-workers.yaml` 并入 |
| edge | ingest、⑥ api、前端 | 对公网的只有这一层，统一 HTTPS 入口 |
| compute | inference、⑦ llm_gateway | 可放在独立计算节点；⑦ 的 New API / Octopus 变体作为配置而不是单独 compose |

### 3.3 端侧

- 客户端各自一个仓库，本仓库不放客户端代码（延续 #25）。手机端 EarRecorder 计划改为基于 Flutter 重构，名字不变；PC 端形态见 D1。
- 客户端只依赖 [手机客户端协议](../modules/phone-client-protocol.md) 与 `contracts/client-protocol/` 的向量。协议改名为“端侧上传协议”，PC 端采集也按它实现。Flutter 版 EarRecorder 也实现这份协议，不沿用 Octopus Brain 的上传接口（#37 已指出其段时间字段不统一）。
- 服务器有固定域名和证书后，手机直连 HTTPS 即可。ingest 里的 mDNS 配对、自签证书和 vps 加密中继是“家里 Mac 作接收端”的产物，去留见 D4。
- 每台采集设备带自己的设备身份，不把两台设备的录音合成一路，为以后 PC 与手机录音互相印证留出余地（D1）。

### 3.4 计算服务 inference

**作用。** inference 自己运行模型：输入一个音频窗口，返回转写、局部说话人、声纹、环境声和模型版本回执。它不收别人的结果，不写①，也不保存数据。② 负责切窗口、调用 inference、把结果写成原始记录。它就是设计中“封装现有 Ear 基础处理模块”的服务化形态；“inference”这个名字是 2026-11-29 在本提案讨论中新起的，此前仓库里没有。

**现状对照。** 目前没有这个服务，识别结果有两条来路：

| 路径 | 谁算 | ② 怎么拿 |
|---|---|---|
| 旧 Ear 路径 | 旧 Ear 自己跑模型 | ② 经 Evidence API 读旧 Ear 已算好的结果 |
| 原生路径（#16、#37） | ② 为每个 1–30 秒窗口起一个子进程，运行 `tools/ear_legacy_recognition_worker.py`，离线加载旧 Ear `eef64ce` 的 MOSS、ECAPA、PaNNs | 读子进程输出的 JSON |

原生路径每个窗口都可能冷启动模型，模型代码也挂在 ② 和 `tools/` 下，不能单独部署。inference 先取代原生路径：模型常驻、只加载一次，② 经 HTTP 调用；旧 Ear 路径随第 5 步退役。以后换新模型，只换 inference 的后端，② 不变。

**部署位置。** 默认由服务器提供；对隐私有要求且机器性能足够的用户可部署在本地，② 只改调用地址。注意：只把计算放本地，录音引用、转写和声纹仍写进服务器上的 ①，数据仍在服务器上。要数据不出本机，需要整套本地部署（①–⑦ 加 inference），即设计 v1.2 的“一人一套”。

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

## 4. 搬迁对照

| 现位置 | 去处 | 备注 |
|---|---|---|
| `services/adapters/src/ear_adapter/recording_intake.py`、`recording_worker.py` 的队列部分 | `services/ingest` | 队列由入口拥有；② 改为读队列。`ear-ingest` 不再依赖 `ear-adapter`，反过来 ② 依赖 ingest 提供的读接口 |
| `recognition_decode.py`、`recognition_process.py`、`recognition_long.py`、`native_pipeline.py` 的模型调用部分 | `services/inference` | ② 留下“按窗口切、调接口、把结果转成原始记录”的部分 |
| `tools/ear_legacy_recognition_worker.py`、`tools/ear_native_once.py` | `services/inference`（原生）或 `deploy/legacy/`（旧 Ear） | 按是否依赖旧 Ear 区分 |
| ⑥ `recording_upload.py` 的接收与暂存 | `services/ingest` | ⑥ 只保留页面；见 D2 |
| `services/habit` | `plugins/habit` | 包名不变 |
| `tools/mvp_worker.py`、`tools/real_sample_runtime.py` | 对应服务的 `__main__` 或 `deploy/dev/` | 以实际调用方为准，逐个确认 |
| `deploy/adapter.py`、`runtime.py`、`api_gateway_runtime.py` | 对应服务的入口 | 部署目录只留配置 |
| `deploy/legacy_ear.py` 与 Brain inbox 配置 | `deploy/legacy/` | |
| `deploy/compose.*.yaml`（7 个） | `deploy/server/compose.yaml`（带 profile）+ `deploy/dev/` | |
| `services/ingest/tests/vectors` | `contracts/client-protocol/` | 接收端测试改为引用这里 |
| 根 `tests/` 下单服务测试 | 对应 `services/<模块>/tests` | `tests/e2e/` 保留 |

## 5. 分步实施

每一步单独一个 PR，CI 全通过后再做下一步，顺序按风险从低到高：

1. **协议向量与插件位置**：建 `contracts/client-protocol/`、移 `plugins/habit`。不改运行行为。
2. **部署与工具整理**：合并 compose 为 profile，移动 `deploy/` 和 `tools/` 里的运行代码，建 `deploy/legacy/`。服务器部署从这一步起有唯一入口。
3. **拆出 inference**：先定接口（输入窗口、输出与回执格式），② 改为经 HTTP 调用；保留进程内后端作测试替身。
4. **收拢端侧入口**：收件队列搬到 ingest，⑥ 上传转给 ingest，ingest 去掉对 ② 的依赖。
5. **旧 Ear 退役**：服务器链路验收后删除 `deploy/legacy/` 和 ② 的 Evidence API 读取、ingest 的 Brain inbox 模式。

第 3、4 步会碰 #37 新合入的代码，须先与 ay-tony 确认；碰 ③④ 的只有导入路径（若有），须告知现负责人。

## 6. 决定与待定事项

以下“已定”是 YijieYing 2026-11-30 在讨论中的答复，提案整体仍为 proposed，待正式采纳。

| # | 问题 | 结论 |
|---|---|---|
| D1 | PC 端做什么 | **暂缓。** 以后可能开麦采集，并与手机录音互相印证，较复杂，以后再定。本提案只保证 PC 采集能按端侧上传协议接 ingest，且每台设备带自己的设备身份 |
| D2 | 网页上传归谁 | **已定：** 页面留在 ⑥，上传请求直接发给 ingest；⑥ 不再接收和暂存大文件 |
| D3 | 计算部署在哪 | **已定：** 默认由服务器提供；对隐私有要求且机器性能足够的用户可部署在本地。隐私需要整套本地部署，见 3.4 |
| D4 | 手机配对与中继 | **待定，取决于 EarRecorder 的 Flutter 重构。** 手机端将基于 Flutter 重构，仍叫 EarRecorder；配对与中继保留、改写还是删除，看 Flutter 架构与端侧上传协议的兼容情况再定。在此之前 ingest 保留现有配对与中继 |
| D5 | inference 的名字与位置 | **名字已定为 `inference`**（含义见 3.4，并已写入[术语表](../glossary.md)）。位置：先放本仓库 `services/inference`，接口稳定后可按 README“基础处理模块在各自仓库维护”的说法拆出；README 的表述在采纳时统一 |

## 7. 影响与验收

- **影响模块**：②（移出队列与推理）、⑥（上传）、ingest、部署；①③④⑤⑦ 仅可能有导入路径或 compose 变化。
- **文档同步**：[术语表](../glossary.md)已加入“端侧、计算与部署形态（提案，未采纳）”一节，采纳后去掉“未采纳”并与实际目录核对；README 第 2 节目录表、`docs/README.md` 的手机客户端入口、各模块 README 与 `ai-docs`、`ai-docs/plans/mvp-implementation.md`。
- **每步验收**：README 的提交前检查全部通过；e2e 8 步流程通过；第 2 步后用 `deploy/server` 在隔离环境起全栈；第 3 步后 ② 经 HTTP 调 inference 的结果与进程内一致（用 #37 的确定性识别器对照）；第 4 步后 EarRecorder 的协议向量全部通过，且手机、网页两个入口去重结果与现状一致。
- **不验收**：真实模型吞吐、真机上传（与 #37 相同，属上线前另行验收）。
