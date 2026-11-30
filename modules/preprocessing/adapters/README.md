---
audience: human
doc-type: reference
based-on: 重构基线 10f8d0d 的 modules/preprocessing/adapters、ingest 兼容接线、部署脚本与测试；设计 v1.2 §3、渠道扩展设计、手机客户端协议与 GPS 逆地理编码设计
---

# 预处理：录音、位置、LibreChat 与旧 Ear

预处理把各采集渠道的源材料转成统一的时序记录，经存储去重、追加入库。旧 Ear Evidence 导入、原生录音上传和 LibreChat 各有独立接入；位置收件使用存储的专用 GPS 入口，预处理的逆地理编码只提供地址证据，人物和地点归属由归属负责。以下描述重构后的仓库能力，不表示任何实例已部署或完成验收。

- **选接入路径**：[渠道边界](../../../docs/design/channel-extensions.md)、[旧 Ear Evidence 导入](#旧-ear-evidence-导入兼容入口)、[录音 worker](#独立录音上传预处理本地显式启用)、[LibreChat](#librechat-源适配器可选)。手机继续按[客户端协议](../../../docs/modules/phone-client-protocol.md)与 [ingest 兼容说明](../../core/ingest/README.md#旧-ear-通知与兼容差异)接收；网页原始字节上传是[另一入口](../../core/api/README.md#原生录音上传默认关闭)。
- **开发与排障**：[实现与验收](ai-docs/implementation.md)、[各类型 payload](ai-docs/payloads.md)、[显式通用证据接入](ai-docs/channel-evidence.md)（不替换现有常驻渠道）。职责验收见[预处理工作分解](../../../docs/design/work-breakdown-v1.2.md)。

## 原始录音接入（新版替代路径）

原生渠道接口与 Octopus Brain inbox 文件实现和旧 Evidence 导入并行。`OctopusInboxChannel.load()` 读取显式选定的 `richVoice` 清单，生成统一采集描述；`ingest_native()` 通过 `RecognitionProvider` 编排转写、局部说话人/声纹和环境声，共用现有音频结果转换和逐录音原子入库。输入渠道不写存储，另一种目录/清单格式实现同一渠道接口即可；这不属于动态业务插件权限体系。原生批次采用 `ear-native/0.1.0` 命名空间，旧 Evidence 批次不改写，也不自动与原生批次合并。

显式单条入口：`uv run python tools/ear_native_once.py --config /absolute/private.json`（Linux），默认只写入临时内存库；`--remote` 才使用专用适配器身份写入目标存储。配置字段与保护要求见脚本头部。当前解码范围为单音轨 M4A/MP4（AAC-LC 或 ALAC）及支持的 PCM WAV，归一化后只处理 **1–30 秒**，超限拒绝而非只导入前 30 秒。原始音频引用仍指向源文件。处理进程桥接固定版本的旧模型实现（MOSS、ECAPA、PaNNs），不启动旧 Ear 服务，不读其数据库或调用 Evidence API，也不把模型代码和权重复制进本仓库。

单条 CLI 的 1–30 秒限制不同于下述 spool worker 的长录音路径。启动器需可信模型资产、无网络、无凭据、私有临时盘和资源隔离；不自动发现、扫历史、接侧车 GPS 或切换旧库。[离线识别设置与隔离验证](ai-docs/offline-recognition.md)不代表单机长期运行或生产验收。

### 共享上传的时间与去重

网页与手机以相同录音字节和相同 UTC 开始时间共用一个任务。新发布的录音区间从上传方提供的开始时间算起，以 worker 完整解码所得时长确定结束时间。手机提供的结束时间只作校验：与实际媒体相差超过 1 ms 则失败，不发布录音；已经保存的两条结束时间声明在 UTC 归一化后必须完全一致，不使用这项容差。

手机先上传时，不提供结束时间的网页上传可以直接取得同一任务的当前状态。网页先上传时，只有等 worker 保存了已验证的结束时间，才可接收匹配的手机声明；此前显式拒绝，可在有验证结果后重试。旧作业没有保存这一验证信息时也会拒绝，不离线补算或重跑。重复接收不改既有发布区间，也不重启作业；接收回执不代表入库。实现见[共享录音接入](ai-docs/recording-intake.md)。

## 独立录音上传预处理（本地、显式启用）

`ear-native-worker` 是 `RecordingIntake` 的唯一 worker 实现；`tools/ear_recording_preprocess.py` 只是兼容入口。
两个入口都只处理经验证的新音频，领取前必须核验专用发布身份，不接受普通 `adapter` 凭据。
可信运维人员必须先显式建立持久切换点；切换前已接收的任务以及重复上传不会被自动领取。
录音引用、转写、局部说话人、声纹和环境声按现有原始数据格式原子写入，不读取 GPS 或手机状态，
也不负责人物、地点归属。配置、切换、结果未知处理和下游关联方式见[实现说明](ai-docs/recording-preprocess.md)。

## 旧 Ear Evidence 导入（兼容入口）

`ear-adapter` 读取旧 Ear 的 Evidence API，不重新识别。音频、转写、局部说话人、声纹、环境声、GPS 和手机上下文按旧适配器规则入库。支持列表扫描，也可指定已知 capture ID；若外部服务版本不提供列表，使用显式 ID，而不是改用主人的录音列表。接口形状见[旧 Ear Evidence 协议](ai-docs/implementation.md#3-旧-ear-evidence-协议)。

```bash
# 先在私有环境中设置旧 Ear 凭据；once / run 另需下述存储配置
uv run ear-adapter dry-run                       # 内存首轮 + 模拟重启重扫；兼容 --dry-run
uv run ear-adapter once                          # 向存储导入一轮
uv run ear-adapter run --interval 60             # 常驻；SIGTERM/SIGINT 完成当前录音后退出
```

- `dry-run`、`once`、`run` 均可重复传入 `--capture-id ID`。指定时不调用列表，只读所选 ID，且先校验、去重、冻结；非法或显式空选择不会变成“全部”。这是范围选择，不是授权；Evidence 仍须与请求 ID 一致。真实 ID 可能出现在进程列表、shell 历史和运行日志；日志与摘要按私有数据管理，不放进 Git、PR 或共享脚本。
- 首次音频保持一个原子批次，超限不拆批；迟到的 Context 独立追加。存储短暂不可用或提交未知留待下轮；配置、授权、协议错误不当作“待处理”。
- 音频定位只在可信只读的 Brain inbox 视图中检查固定目录、媒体类型/扩展名、大小和整文件 SHA-256，拒绝软链接、硬链接和非常规文件。目录身份复核是尽力检测，不防恶意挂载替换或任意竞态；返回路径引用，不是持久文件句柄。HTTP 不跟随重定向、不使用环境代理，错误不记录敏感路径或响应。

配置只读环境变量：`EAR_ADAPTER_EAR_URL`（通常为 `http://127.0.0.1:<port>/internal`）、`EAR_ADAPTER_EAR_TOKEN`、`EAR_ADAPTER_DATA_ROOT`（默认 `~/.octopus/local`）；远程另需 `EAR_ADAPTER_STORAGE_URL`（存储根地址，不带 `/v1`）和 `EAR_ADAPTER_STORAGE_TOKEN`。不自动加载 `deploy/.env`，不通过命令参数或日志传凭据。旧 Ear 读凭据须有 `evidence_readers` 和 `embedding_readers`，否则会隐藏声纹。

`ear-adapter` 的存储身份是 `adapter`，需要七类读权限：`audio_ref`、`local_speaker`、`voiceprint`、`transcript_segment`、`ambient_sound`、`gps_point`、`phone_info`；不需要订阅。每轮先验证七类读取权限。常规 `init-identities` 不签发 adapter 身份；显式 core 轮廓与 `init-core-identities` 是另一部署路径。既有库按[存储的部署/身份说明](../../core/storage/ai-docs/deployment.md)核对，由获授权的运维签发/补权，不借用管理员凭据。

### 独立运行旧 Ear 识别后端

手机经 `ear-ingest` 接收：兼容通路是 multipart `POST /api/v1/record`（旧实例路径 `/api/v1/instances/{instance}/service/api/v1/record` 仍由 ingest 按设备校验）；`richVoice` 与 `phoneContext` 独立上传，收件不是识别或入库完成。字段、配对及中继以[手机客户端协议](../../../docs/modules/phone-client-protocol.md#3-上传接口与重传)为准。`EAR_INGEST_EVENT_URL` 配置的定向通知把兼容收件交给旧 Ear 识别进程；预处理 从该进程的 Evidence 接口取结果。这样部署时，Octopus Manager 和原 Octopus 手机 App 均可退出。仍需旧 Ear 的识别代码、FFmpeg、可访问的 MOSS 语音服务及本地 ECAPA/PANNs 模型。以下从本机已有的模型配置建立独立实例，运行目录、数据库、凭据和 inbox 都独立。首次准备在本仓库根目录的 Bash 中执行；遇任何失败即停止，不启动部分配置的实例：

```bash
original="${EAR_LEGACY_SOURCE:?设置旧 Ear 源码目录}"
profile="${EAR_LEGACY_CONFIG:?设置已有模型配置}"
recognition="${EAR_LEGACY_RUNTIME_DIR:?设置新的专用识别运行目录}"
service_dir="${EAR_LEGACY_SERVICE_DIR:?设置与旧 Ear 服务身份对应的目标服务数据目录}"
umask 077
mkdir -p "$recognition"
git clone --no-local "$original" "$recognition/source" &&
git -C "$recognition/source" checkout --detach 7b21bb81c8f6caacd95bccd61584d1a81d88a066 &&
uv sync --project "$recognition/source" --frozen --no-default-groups --group speaker --group environment &&
"$recognition/source/.venv/bin/python" deploy/legacy_ear.py \
  --config "$profile" --service-dir "$service_dir"
```

两个目录均使用绝对路径；`service_dir` 须对应 `$recognition/data/local/service/` 下旧源码定义的服务身份。准备脚本把已配置的模型端点、检查点路径和对应的模型服务凭据复制到新实例，为预处理签发独立的只读凭据。已有的目标实例会受到保护。模型权重沿用配置中的路径，源模型服务必须能直连。启动命令可跨进程重启复用：

```bash
(cd "$recognition/source" && OCTOPUS_DATA_HOME="$recognition/data" HF_HUB_OFFLINE=1 NO_PROXY='*' no_proxy='*' \
  .venv/bin/python -m uvicorn ear.standalone:app --host 127.0.0.1 --port 8794)
```

`GET http://127.0.0.1:8794/internal/api/health` 可检查后端存活。为隔离回放，另起接收进程，用独立 token 和端口（例如 8795），把 `EAR_INGEST_INBOX_ROOT` 设为 `$recognition/data/local/inbox/brain`，将 `EAR_INGEST_EVENT_URL` 指向 `http://127.0.0.1:8794/internal/api/ingest/brain-event`。预处理 的 `EAR_ADAPTER_DATA_ROOT` 设为 `$recognition/data/local`，`EAR_ADAPTER_EAR_URL` 设为 `http://127.0.0.1:8794/internal`。`EAR_ADAPTER_EAR_TOKEN` 从独立数据目录内 `local/service/<owner>/octopus-service-ear/secrets/gateway.json` 的 `service_tokens.adapter` 读取。

隔离回放时，使用接收端的 `EAR_INGEST_TOKEN`，明确选择同一段的两份元数据。下例中，`device` 是 inbox 的设备目录名，`context_metadata` 和 `audio_metadata` 分别指向该段的 `phoneContext`、`richVoice` 元数据 JSON。两个命令各发送一份附件，先发送 Context 的顺序用于测试旧 Ear 等待音频的行为。

```bash
uv run python modules/core/ingest/scripts/replay_record.py --device "$device" --url http://127.0.0.1:8795 "$context_metadata"
uv run python modules/core/ingest/scripts/replay_record.py --device "$device" --url http://127.0.0.1:8795 "$audio_metadata"
```

切换在用手机链路时，同步切换在用接收服务的 inbox 和事件目标，并让负责正式数据的预处理指向同一实例；只启动隔离实例，手机仍沿用已有接收端。旧识别后端属于兼容依赖，将来由自有识别实现接替。

常驻预处理可配置 `EAR_ADAPTER_DELIVERY_DB=<inbox>/.ear-ingest/delivery.sqlite3`。Context 晚于首次音频入库时，下一轮扫描按回执补写新增 GPS 和手机状态，保留原转写与声纹。

读回可使用只读脚本，指定手机和带时区的起止时间，每行输出一个与区间相交的 `transcript_segment`，包括 `id`、`audio_ref_id` 和 `local_speaker_id`。说话人标签仅在同一 `speaker_scope` 有意义。

```bash
# 先配置 EAR_ADAPTER_STORAGE_URL 和 EAR_ADAPTER_STORAGE_TOKEN
uv run python modules/preprocessing/adapters/scripts/read_transcripts.py --device "$device" --start "$start" --end "$end"
```

可配置的 Mac 启动入口与占位 LaunchAgent 见[部署说明](../../../deploy/launchagents/README.md)；隔离回放及其限度见[实现说明 7.4](ai-docs/implementation.md#74-独立识别进程的历史录音回放2026-11-14)。不要依据模板推断某台主机上的服务、频率或端口正在运行。

## GPS 逆地理编码

`geo_adapter` 已实现为同一 uv 项目下的独立进程，依据[已采纳提案](../../../docs/proposals/gps-reverse-geocoding.md)。读取存储的待编码 `gps_point`，写追加式 `gps_geocode`，供活动提取作为原始证据使用；不创建归属的 `place`，不访问旧 Ear。

```bash
uv run geo-adapter dry-run
uv run geo-adapter once
uv run geo-adapter run --interval 60
```

- `dry-run` 只读取存储并报告待处理数量，不调用地图服务、不写存储；仍校验配置和两类读授权。
- `once` 扫描至待处理集合为空或一个点的瞬态重试耗尽；`run` 轮间默认等待60秒（1–86400），SIGTERM/SIGINT 在当前点的有限请求/写入完成后退出。并发持续导入时一轮可能持续处理新点。
- 高德用于本地中国陆地掩膜内坐标，先将 WGS84 换算为 GCJ-02；其他坐标用 Nominatim 兼容 `/reverse`。仅配置一个 provider 时全部使用它。掩膜为粗分辨率，不保证边境、海岸和小岛精度，数据来源及限制见[实现说明](ai-docs/implementation.md#8-gps-逆地理编码实现)。原生 Photon API 不是 Nominatim `/reverse`，不能直接填入。
- 地图结果提供地址和最近楼宇：高德取200米内商务住宅类别的最近 AOI/POI；Nominatim 仅取明确的楼宇名称，距离为 null。具体字段及筛选规则见[已采纳提案第3节](../../../docs/proposals/gps-reverse-geocoding.md#3-payload草案以契约为准)。两个 provider 的解析缓存均已升级 v2，旧缓存不会复用；已写入存储的记录不会自动重查。
- 瞬态重试耗尽立即结束本轮，不再请求剩余点；未超过最长等待不写记录，下一轮重试。仅当 UTC 墙钟距点的 `ingested_at` 超过最长等待时写 `failed`。非法坐标不请求地图，直接写 `provider=invalid`、`status=failed`，其余地图字段为 null，继续后续点。明确无结果写 `no_result`；已写的三种状态均结束活动提取的地名等待。配置/鉴权错误退出2，不写失败记录。存储临时不可用或提交结果未知留待下轮，`once` 返回1。正常或仅推迟返回0；`once` 写入 failed 返回1。`deferred` 为因瞬态故障结束本轮时仍待处理的总点数（包括未请求的后续页），不表示请求失败次数。

配置仅取环境变量（模板见 [deploy/.env.example](../../../deploy/.env.example)）：

| 环境变量 | 含义/默认值 |
|---|---|
| `GEO_ADAPTER_STORAGE_URL`、`GEO_ADAPTER_STORAGE_TOKEN` | 必填，存储根地址与 adapter 身份令牌；不回退 EAR_ADAPTER 配置 |
| `GEO_ADAPTER_AMAP_KEY` | 高德 Web 服务 key；与下一项至少配置一个 |
| `GEO_ADAPTER_NOMINATIM_URL` | Nominatim 兼容服务根地址，可带路径前缀，不带 `/reverse`、查询参数或凭据 |
| `GEO_ADAPTER_DATA_ROOT` | 缓存目录，默认 `~/.local/share/ear/geo` |
| `GEO_ADAPTER_DELAY` | HTTP 请求起点最小间隔，默认1秒，范围0–60；包括重试，单进程限速 |
| `GEO_ADAPTER_TIMEOUT` | HTTP 超时，默认10秒，范围0.1–60 |
| `GEO_ADAPTER_ATTEMPTS` | 每点最大尝试次数，默认3，整数1–5 |
| `GEO_ADAPTER_MAX_WAIT_SECONDS` | 从点入库起允许等待的秒数，默认21600（6小时），有限非负数；0表示首次耗尽且入库时间已过去就写 failed |

`geo_adapter` 仍使用 `adapter` 身份，单独令牌至少授予 `read_types=["gps_point", "gps_geocode"]`，不需订阅；若两进程共享令牌，则在旧 Ear 的七类基础上增加 `gps_geocode`，共八类。旧 `ear-adapter` 仍只检查其七类输入。活动提取 extraction 身份须额外读取 `gps_geocode`。已有存储部署需由运维核对 `gps_geocode` 的登记和读取授权；根据所用轮廓按存储指南处理，普通启动不补登记或授权。常规 `init-identities` 不负责签发这些身份。

日志仅输出计数、状态和异常类，不输出凭据、坐标或地名。缓存包含地点数据，置于被忽略的数据目录，`geo-cache.sqlite3*` 也全局忽略。运行单个 geo-adapter 进程，按所用地图服务的限速要求配置间隔。

## LibreChat 源适配器（可选）

`librechat_adapter` 是可选的独立适配器（不是分析插件），把**一个个人 LibreChat 账号**的会话、消息和附件真实字节导入 Ear：文件字节进 Ear 私有文件卷，`chat_session` / `chat_message` / `chat_attachment` 原始记录经与其他适配器相同的 AppendRaw 写入 存储，不新增数据库或服务。来源侧是只读、按版本核对的导出器（`tools/librechat_export.mjs`），编辑以追加修订表达，源端删除不会删除 Ear 里的数据。

```bash
uv run librechat-adapter dry-run --from-file export.ndjson
uv run librechat-adapter once
uv run librechat-adapter run --interval 300
```

新数据类型须先在共享登记表登记并给 adapter 身份读权限（`librechat-adapter registry` 打印定义）。数据流、契约字段、版本边界、最小权限设置和合成测试见[实现说明](ai-docs/librechat-source.md)。

默认仍直接处理。可在固定账号和卷上通过 `EAR_LIBRECHAT_MATERIAL_ROOT` 显式让使用受信导出命令的 `once` 走[共享持久收件](../../core/materials/README.md)。队列只收完整的原生导出（含附件字节），最多 512 MiB；已有待处理导出时仅重试该份，不取更新的快照。业务写入和文件落盘确认前不推进水位。不会增加计划任务；启用后，同一设备不能自动退回直写。操作限制见[持久分派设置](ai-docs/librechat-source.md#51-显式持久分派仅-once)。

## 手动旧 Ear 导入纳入模块中心

使用既有的受信任实例、来源账号与存储凭据运行 `uv run ear-adapter module-once --module-state-dir /absolute/private/control --capture-id ID`（可重复传多个 `--capture-id`）。也可用 `uv run python -m ear_adapter` 加同样的参数。每次只导入明确指定的录音；检查启用状态后才连接来源或 Storage。模块中心只控制受管入口，不执行导入、不扫描、不启用转写，不撤销已有记录。现有内部管理和维护命令不注册为可从网页启动的任务；部署人员不要把这些命令用来绕过停用。

## 旧 Ear 材料收件与分派（可选）

旧流程保持默认。需要显式隔离收件和处理时，`ear-adapter material-accept` 将选定的 Evidence 及必要声纹响应持久收件（每件最多 16 MiB），不写业务；`ear-adapter material-deliver` 只投递所选录音至原处理逻辑，不访问旧 API 或重跑识别。两者均要求已启用的旧 Ear 模块，以及相同的 `--materials-root`、`--source-id`、`--module-state-dir` 与显式 `--capture-id`。旧音频文件仍通过已有只读目录访问；缺文件或 Storage 未确认时不确认投递。不使用真实 ID 作为示例或写入日志。
