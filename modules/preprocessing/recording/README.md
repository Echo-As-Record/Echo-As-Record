---
audience: human
doc-type: reference
based-on: 录音、位置与 LibreChat 预处理源码、ingest 兼容接线、部署脚本与测试；设计 v1.2 §3、渠道扩展设计、手机客户端协议与 GPS 逆地理编码设计
---

# 录音预处理

录音模块处理音频、转写、环境音、局部说话人、声纹与人物归属。原生音频和旧 Ear 已有识别结果分别走识别与转换路径，输出共用记录格式。

| 路径 | 代码与入口 |
|---|---|
| 原生收件及识别 | [`ear_adapter`](src/ear_adapter/recording_worker.py)、[录音 worker](ai-docs/recording-preprocess.md)。手机材料由[核心收件](../../core/materials/README.md)分派。 |
| 旧 Ear 结果转换 | [旧 Ear 采集](../../collection/legacy_ear/README.md)读取 Evidence，本模块的 [`convert.py`](src/ear_adapter/convert.py)转换结果。 |
| 人物归属 | [`ear_recording_attribution`](src/ear_recording_attribution/voice_matching.py)负责声纹验证、评分、匹配和未命名人物规划。分域写者由[录音归属服务](src/ear_recording_attribution/service.py)维护人物、参考和 `person_attribution`，处理纠正与重判。 |
| Web | 本模块 `web/` 提供清单、上传和结果视图；[API 宿主](../../core/api/README.md#内置预处理视图)处理授权与路由。 |

## 原始录音接入（新版替代路径）

原生渠道接口与 Octopus Brain inbox 文件实现和旧 Evidence 导入并行。`OctopusInboxChannel.load()` 读取显式选定的 `richVoice` 清单，生成统一采集描述；`ingest_native()` 通过 `RecognitionProvider` 编排转写、局部说话人/声纹和环境声，共用现有音频结果转换和逐录音原子入库。输入渠道负责读取；新增目录或清单格式时实现同一渠道接口，由预处理负责写入。原生批次使用 `ear-native/0.1.0` 命名空间，与旧 Evidence 批次分开保存。

显式单条入口：`uv run python tools/ear_native_once.py --config /absolute/private.json`（Linux），默认只写入临时内存库；`--remote` 才使用专用适配器身份写入目标存储。配置字段与保护要求见脚本头部。当前解码范围为单音轨 M4A/MP4（AAC-LC 或 ALAC）及支持的 PCM WAV，归一化后只处理 **1–30 秒**，超限拒绝整段录音。原始音频引用仍指向源文件。处理进程离线桥接仓库之外固定版本的旧模型实现及权重（MOSS、ECAPA、PaNNs），输入来自所选音频文件。

长录音走下述 spool worker。单条 CLI 只处理显式选定的音频。启动器需可信模型资产、无网络、无凭据、私有临时盘和资源隔离，见[离线识别设置与隔离验证](ai-docs/offline-recognition.md)。单机长期运行和生产验收须另行验证。

### 按渠道记录时间与去重

收件端将经核验的具体采集渠道绑定到任务。不同渠道即使上传相同字节、相同开始时间，也不能共用一个任务或录音记录。同一渠道重试复用该渠道的任务。录音区间从上传方提供的开始时间算起，以 worker 完整解码所得时长确定结束时间。声明的结束时间只作校验：手机渠道（`phone:`）的 `audio/mp4` 暂允许与解码结果相差最多 200 ms，其余仍为 1 ms，超出则不发布；同一任务已经保存的两条结束时间声明在 UTC 归一化后须完全一致。

发布的五类时序记录都带 `collection_channel_id`、`preprocessor_id=recording`、实际 `preprocessor_version` 和纯文本 `display_text`。局部说话人标签不是已确认的人名。准确查询、音频引用和跨记录关联仍以结构化 payload 为准。

## 自足录音发行包

**使用者**：选择带本地识别的 CPU 或 CUDA 发行包，在应用管理中启用「录音预处理」。首次检查在后台进行，录音上传页显示准备、可用设备或不可用；检查完成后用一条新录音验证。无需另装模型、FFmpeg、Python、推理服务或填写内部路径。普通精简包没有模型时仍仅收件。CPU 包或没有 NVIDIA 设备时使用 CPU；CUDA 包用 GPU 执行 MOSS 仍要求系统驱动兼容、设备可访问，并允许非特权进程创建用户和网络命名空间（容器默认安全策略可能禁止）。每次 GPU 推理都在独占的空网络命名空间内启动，允许驱动绑定内部抽象 Unix 地址，不允许连接、接受连接或使用 IP 网络；隔离失败不会改在宿主网络上启动。无法加载时不提交假结果。两个版本均面向 Linux x86-64、glibc 和支持 Landlock ABI ≥ 3、seccomp 的内核；模型文件和临时目录应位于本地文件系统。

**发行者**：在[原生构建](../../../deploy/portable/native/release.py)现有参数上添加 `--recording-runtime cpu` 或 `--recording-runtime cuda`；容器使用 `docker compose build --build-arg EAR_RECORDING_RUNTIME=cpu`（或 `cuda`，另需容器运行时提供 GPU）。不与 `--core-only` / `EAR_MODULES=core` 组合。只在联网构建阶段运行[装配器](runtime/build_runtime.py)，离线部署只需完整发行包或镜像。包含独立解释器、[静态解码器及对应源码](runtime/decoder.md)、[锁定权重和代码](runtime/assets.json)、按哈希锁定的私有 wheels、[授权说明](runtime/NOTICE.txt)和 Linux 隔离入口。分发前复核第三方许可，尤其是 CUDA 组件。构建时将 MOSS BF16 精确展开为 FP32，减少推理时的匿名内存分配；CPU 推理对语言解码器和输出层做 INT8 动态量化（PyTorch 判定为基础指令集时使用 QNNPACK），声学编码器保留 FP32，CUDA 路径保持 FP32。关闭常驻时，转写完成后释放转写模型，再加载 ECAPA 和 PaNNs。不同数值路径在结果版本中区分；为权重、依赖和构建临时文件预留数 GB 磁盘。

安装完整发行包即部署者允许使用包内运行时；显式站点授权文件优先（空名单也能禁用）。仍须全局允许、账号启用并验证独立发布身份。设备来源可用时才接入同账号收件箱。切点之前的录音不自动重放。首次执行前校验发行清单并离线试加载；不同账号共用只读模型文件，不共享音频、声纹、可写缓存或发布凭据。停用后不再领取新任务。无需常驻推理服务。

管理员在「应用管理 → 录音预处理」设置以下参数，保存后用于新领取的内置识别任务，不改变外置服务：

- **自动处理上传的录音**（`auto_process`，默认开启）：关闭后仍接收手机和网页上传，不再领取任务，也不会为新任务加载模型。已获准的任务不被中断。重新开启后继续处理切点内的待处理队列，不自动重试失败或入库结果未知的任务。
- **单条录音内常驻模型**（`resident`，默认开启）：一次加载 MOSS、ECAPA、PaNNs。转写下一窗时可同时提取上一窗的声纹和环境音，最多两窗在途。每条录音独享隔离进程和临时目录，任务结束即释放；内存紧张可关闭，改为逐窗加载、串行处理。
- **识别失败时的切分阈值**（`split_threshold`，默认 1 秒，可填 1～30 秒）：单窗识别不完整、推理失败或单窗超时时，时长仍达到阈值就按采样帧二分，两半分别重试。例如 1 秒的失败窗默认再试两个 0.5 秒窗，不补静音。更短且仍失败的区间标为缺口，不影响其他窗。成功片段按原时间线合并，分窗不推断跨窗身份；录音引用注明部分识别，上传结果页可展开缺口时间。全部窗口失败、解码或协议异常、整条超时或超出结果预算仍不发布。
- **按窗口时长调整生成上限**（`dynamic_tokens`，默认开启）：内置 MOSS 按实际采样数计算窗口秒数 `t`，最多生成 `min(单窗口上限, max(128, 64 + 向上取整(t × 每秒预算)))` 个新 token，不含提示词。关闭则使用固定的单窗口上限。
- **每秒音频增加的 token 数**（`tokens_per_second`，默认 32，整数 8～128）：首轮和切分窗口使用同一公式。默认 30 秒为 1024，1.875 秒为 128。模型可以提前结束，不要求生成满额。
- **单窗口生成上限**（`max_new_tokens`，默认 2048，整数 128～2048）：未正常结束的截断结果不作为转写或静音使用，仍按上述规则切分或标记缺口。过低可能增加切分次数。

## 受管模块入口

便携调度通过模块的 `activate`、`receive` 和 `run` 接口接入。模块在独立调度线程中使用宿主提供的账号专用存储通道，验证发布身份与运行环境（自足发行包使用本地隔离进程，外置服务使用两个监听器）后再请求一次授权，不占用网页请求线程。也可通过 `ear-recording-module --once` 及私有管道受权执行。安装模块、初始化账号或切换网页开关均不等同于已授权运行。首次授权时须在可信账号边界内显式建立 Web 与材料各自的接收序号切点；可先启用 Web，后接入设备收件库。重复授权不会移动任一切点。旧材料保留原回执，不自动补跑。模型资产、隔离启动器和专用发布身份仍须单独就绪。接线、停机和恢复限制见[受管单次运行](ai-docs/recording-preprocess.md#managed-single-pass)。

## 独立录音上传预处理（本地、显式启用）

`ear-native-worker` 是 `RecordingIntake` 的唯一 worker 实现；`tools/ear_recording_preprocess.py` 是同一实现的兼容入口。
两个入口都只处理经验证的新音频，领取前必须核验专用发布身份，不接受普通 `adapter` 凭据。
可信运维人员必须先显式建立持久切换点；只有切换后首次接收的新作业可领取。
录音引用、转写、局部说话人、声纹和环境声按采集时序记录契约原子写入，不读取 GPS 或手机状态，
也不负责人物、地点归属。发布回执丢失或不完整时，模块只用原请求标识和批次指纹核对一次存储回执，不重发录音或批次。无法确认的任务仍显示“结果未知”；可信运维人员可逐条核验，匹配后仅恢复成功状态。配置、切换、核验和下游关联方式见[实现说明](ai-docs/recording-preprocess.md)。

受管调度按每次任务绑定录音设备设置。在使用新版离线识别 shim 与服务的主机上，服务端以 `server recognize --model-profile LABEL --task-placements` 显式开放经过部署验证的任务设备路径；MOSS 可选 CPU 或 CUDA，ECAPA 和 PaNNs 在这两条路径均使用 CPU。CPU 路径使用 float32，部署者须确认模型内存和限时足够。旧 daemon 不识别新请求时拒绝，不会把旧 GPU 的结果当作 CPU 成功。原始独立 CLI 不读取账号策略。设置页保存不代表成功；已发布结果的 `preprocessor_version` 带本任务的两个修订号与设备组合。

## 旧 Ear Evidence 导入（兼容入口）

`ear-adapter` 读取旧 Ear 的 Evidence API，不重新识别。音频、转写、局部说话人、声纹、环境声、GPS 和手机上下文按旧适配器规则入库。支持列表扫描，也可指定已知 capture ID；旧服务版本缺少 Evidence 列表时，须传入显式 ID。接口形状见[旧 Ear Evidence 协议](ai-docs/implementation.md#3-旧-ear-evidence-协议)。

```bash
# 先在私有环境中设置旧 Ear 凭据；once / run 另需下述存储配置
uv run ear-adapter dry-run                       # 内存首轮 + 模拟重启重扫；兼容 --dry-run
uv run ear-adapter once                          # 向存储导入一轮
uv run ear-adapter run --interval 60             # 常驻；SIGTERM/SIGINT 完成当前录音后退出
```

- `dry-run`、`once`、`run` 均可重复传入 `--capture-id ID`。指定时先校验、去重、冻结 ID，再逐个读取；非法或显式空选择一律拒绝。读取仍须具备旧 Ear Evidence 授权，返回的 Evidence 须与请求 ID 一致。真实 ID 可能出现在进程列表、shell 历史和运行日志；日志与摘要按私有数据管理，不放进 Git、PR 或共享脚本。
- 首次音频保持一个原子批次，超限不拆批；迟到的 Context 独立追加。存储短暂不可用或提交未知留待下轮；配置、授权或协议错误直接报错。
- 音频定位只在可信只读的 Brain inbox 视图中检查固定目录、媒体类型/扩展名、大小和整文件 SHA-256，拒绝软链接、硬链接和非常规文件。目录身份复核仅作尽力检测；运维须保持挂载与路径稳定。返回的定位结果为路径引用。HTTP 不跟随重定向、不使用环境代理，错误不记录敏感路径或响应。

配置只读环境变量：`EAR_ADAPTER_EAR_URL`（通常为 `http://127.0.0.1:<port>/internal`）、`EAR_ADAPTER_EAR_TOKEN`、`EAR_ADAPTER_DATA_ROOT`（默认 `~/.octopus/local`）；远程另需 `EAR_ADAPTER_STORAGE_URL`（存储根地址，不带 `/v1`）和 `EAR_ADAPTER_STORAGE_TOKEN`。不自动加载 `deploy/.env`，不通过命令参数或日志传凭据。旧 Ear 读凭据须有 `evidence_readers` 和 `embedding_readers`，否则会隐藏声纹。

直接旧 Ear 导入须另设可信的 `EAR_ADAPTER_COLLECTION_CHANNEL_ID`，和受管材料导入的 `--source-id` 指向同一渠道时使用同一值；不从 Evidence 自报的设备名推断。独立 `ear_native_once` 对应的渠道写入私有设置 `collection_channel_id`，不以通用的 `octopus` 代替。

`ear-adapter` 的存储身份是 `adapter`，需要七类读权限：`audio_ref`、`local_speaker`、`voiceprint`、`transcript_segment`、`ambient_sound`、`gps_point`、`phone_info`；不需要订阅。每轮先验证七类读取权限。core 轮廓使用专用 `init-core-identities`；常规 `init-identities` 后须另行签发 adapter 身份。既有库按[存储的部署/身份说明](../../core/storage/ai-docs/deployment.md)核对，由获授权的运维签发或补足 adapter 专用权限。

### 独立运行旧 Ear 识别后端

手机经 `ear-ingest` 接收：兼容通路是 multipart `POST /api/v1/record`（旧实例路径 `/api/v1/instances/{instance}/service/api/v1/record` 仍由 ingest 按设备校验）；`richVoice` 与 `phoneContext` 独立上传，识别和入库状态须在各自环节核对。字段、配对及中继以[手机客户端协议](../../../docs/modules/phone-client-protocol.md#3-上传接口与重传)为准。`EAR_INGEST_EVENT_URL` 配置的定向通知把兼容收件交给旧 Ear 识别进程；预处理 从该进程的 Evidence 接口取结果。这样部署时，Octopus Manager 和原 Octopus 手机 App 均可退出。仍需旧 Ear 的识别代码、FFmpeg、可访问的 MOSS 语音服务及本地 ECAPA/PANNs 模型。以下从本机已有的模型配置建立独立实例，运行目录、数据库、凭据和 inbox 都独立。首次准备在本仓库根目录的 Bash 中执行；遇任何失败即停止，不启动部分配置的实例：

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

读回可使用只读脚本，指定采集渠道 ID 和带时区的起止时间，每行输出一个与区间相交的 `transcript_segment`，包括 `id`、`audio_ref_id` 和 `local_speaker_id`。说话人标签仅在同一 `speaker_scope` 有意义。

```bash
# 先配置 EAR_ADAPTER_STORAGE_URL 和 EAR_ADAPTER_STORAGE_TOKEN
uv run python modules/preprocessing/recording/scripts/read_transcripts.py --collection-channel-id "$collection_channel_id" --start "$start" --end "$end"
```

可配置的 Mac 启动入口与占位 LaunchAgent 见[部署说明](../../../deploy/launchagents/README.md)；隔离回放及其限度见[实现说明 7.4](ai-docs/implementation.md#74-独立识别进程的历史录音回放2026-11-14)。

## 手动旧 Ear 导入纳入模块中心

使用既有的受信任实例、来源账号与存储凭据运行 `uv run ear-adapter module-once --module-state-dir /absolute/private/control --capture-id ID`（可重复传多个 `--capture-id`）。也可用 `uv run python -m ear_adapter` 加同样的参数。每次只导入明确指定的录音；检查启用状态后才连接来源或 Storage。模块中心只控制受管入口的启用状态；导入由上述命令显式运行，停用保留已有记录。内部管理和维护命令仅供受信运维使用，须遵守模块停用状态。

## 旧 Ear 材料收件与分派（可选）

旧流程保持默认。需要显式隔离收件和处理时，`ear-adapter material-accept` 将选定的 Evidence 及必要声纹响应持久收件（每件最多 16 MiB）；`ear-adapter material-deliver` 从收件队列将所选录音交给原处理逻辑入库，复用已保存的 Evidence 和识别结果。两者均要求已启用的旧 Ear 模块，以及相同的 `--materials-root`、`--source-id`、`--module-state-dir` 与显式 `--capture-id`。旧音频文件仍通过已有只读目录访问；缺文件或 Storage 未确认时不确认投递。不使用真实 ID 作为示例或写入日志。
