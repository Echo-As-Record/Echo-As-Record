---
audience: human
doc-type: reference
based-on: 入口导航以 dev 的 eb6d9c4 源码和渠道扩展设计为依据；以下为既有历史依据：c5c31f8 的②实现与文档；工作区未提交的②改动（selection.py、source.py、runtime.py、__main__.py 与 test_selection.py、test_locator_safety.py、test_source.py 等，作者读 git diff 与源码核对，只做 pytest --collect-only，未运行测试）；④任务记录 /tmp/ear-mvp-extraction-followup.json 的历史观察（非仓库文件）；任务交接称协调者正在修复 locator fd 与并发路径检查（2026-11-11 晚；2026-11-12 据仓库外日志 /tmp/ear-mvp-adapter-{current,fixed}.log、/tmp/ear-mvp-unified.log、/tmp/ear-mvp-acceptance.log 与对 modules/preprocessing/adapters/tests 的复跑，该修复已完成并通过，见“验证状态”）；用户在本任务中的授权仅为开始 MVP 实施、可用 vm-octopus 音频、在常驻分支实现提交并提 PR 由用户审核；未填写或改动任何 reviewed 字段；2026-11-18恢复增补：697de3b与7f98132合并候选、PR23只读审查及本轮限定文档授权（新说明非功能验收）
---

# ② 适配器

## 入口速查

下表说明仓库里有哪些入口，不表示线上已启用。原生录音和位置预处理彼此独立；GPS 收件、地点归属和逆地理编码也不是同一步。职责见[渠道扩展设计](../../../docs/design/channel-extensions.md)。

| 用途 | 入口 | 状态与边界 |
|---|---|---|
| 接收新的录音 | [网页录音](../../core/api/README.md#内置预处理视图)或[手机原生接入](../../core/ingest/README.md#原生自动接入可选) → [共享收件队列和 `ear-native-worker`](#独立录音上传预处理本地显式启用) | **原生，显式启用。** 收件不等于识别完成；worker 处理切换点之后的新收件，不依赖旧 Ear Evidence API。网页保留 `/recording-upload/`，与录音模块视图共用收件路径。 |
| 验证一条原始录音 | [`tools/ear_native_once.py`](#原始录音接入新版替代路径) | **单条验证入口。** 读取明确选择的 Octopus Brain inbox 清单，默认写临时内存库；不是上传队列 worker。 |
| 上传 GPS 点与归属 | [位置模块视图](../../core/api/README.md#内置预处理视图) → [存储 GPS 收件](../../core/storage/src/ear_storage/location_upload.py) → [归属模块](../attribution/README.md) | **独立收件。** 收件不等于归属完成，不读取录音；地点由归属模块处理。 |
| 为 GPS 点补地名 | [`geo-adapter`](#gps-逆地理编码) | **独立可配置。** 从已入库的 `gps_point` 生成 `gps_geocode`，不接收上传、不创建地点或执行地点归属。 |
| 导入 LibreChat | [`librechat-adapter`](#librechat-源适配器可选) | **可选来源。** 导入会话、消息和附件，不负责活动提取。 |
| 导入旧 Ear 已处理录音 | [`ear-adapter module-once`](#手动旧-ear-导入纳入模块中心)；维护旧部署见 [Evidence 兼容入口](#旧-ear-evidence-导入兼容入口) | **旧系统兼容。** 读取现有 Evidence；导入本身不重新识别。旧识别后端和历史常驻扫描不是原生上传的依赖。 |
| 提交选定的通用渠道证据 | [`tools/ear_channel.py`](ai-docs/channel-evidence.md) | **可选、显式提交。** 读取已有标准化记录，不收原始音频、不替换现有导入或 worker。 |

`ear-native-worker` 是当前安装入口；仓库脚本 [`tools/ear_recording_preprocess.py`](../../../tools/ear_recording_preprocess.py) 是同一 worker 的兼容别名，不是另一个处理流程。

## 原始录音接入（新版替代路径）

本节只说明选定一条 Octopus Brain inbox 录音的原生接入；新上传的常驻处理见[独立录音上传预处理](#独立录音上传预处理本地显式启用)。

`OctopusInboxChannel.load()` 读取显式选定的 `richVoice` 清单，生成统一采集描述；`ingest_native()` 通过 `RecognitionProvider` 编排转写、局部说话人/声纹和环境声，共用现有音频结果转换和逐录音原子入库。输入渠道不写①，另一种目录/清单格式实现同一渠道接口即可；这不属于动态业务插件权限体系。原生批次采用 `ear-native/0.1.0` 命名空间，旧 Evidence 批次不改写，也不自动与原生批次合并。

显式单条入口：`python tools/ear_native_once.py --config /absolute/private.json`，默认只写入临时内存库；`--remote` 才使用专用适配器身份写入目标①。配置字段与保护要求见脚本头部。当前解码范围为单音轨 M4A/MP4（AAC-LC 或 ALAC）及支持的 PCM WAV，归一化后只处理 **1–30 秒**，超限拒绝而非只导入前 30 秒。原始音频引用仍指向源文件。处理进程桥接固定版本的旧模型实现（MOSS、ECAPA、PaNNs），不启动旧 Ear 服务，不读其数据库或调用 Evidence API，也不把模型代码和权重复制进本仓库。

2026-11-27 的隔离验证使用真实 MOSS、ECAPA、PaNNs 权重：Linux 验证 AAC/M4A 归一化与真实结果入临时内存库，Mac 用独立模型包验证 CPU 识别，两段用同一份规范 WAV 和原始模型回执衔接。没有接触用户录音或旧 Ear API，不代表单机、长期或部署验收。窗口化 provider 已经用替代进程验证长音频，单条 CLI 仍限定 1–30 秒。启动器必须提供可信模型资产、无网络、无凭据、私有临时盘及资源隔离；目前没有自动发现、历史扫描队列、侧车 GPS/上下文接入或旧库切换。详见[离线识别验收和设置](ai-docs/offline-recognition.md)。

## 独立录音上传预处理（本地、显式启用）

`ear-native-worker` 是 `RecordingIntake` 的唯一 worker 实现；`tools/ear_recording_preprocess.py` 只是兼容入口。
两个入口都只处理经验证的新音频，领取前必须核验专用发布身份，不接受普通 `adapter` 凭据。
可信运维人员必须先显式建立持久切换点；切换前已接收的任务以及重复上传不会被自动领取。
录音引用、转写、局部说话人、声纹和环境声按现有原始数据格式原子写入，不读取 GPS 或手机状态，
也不负责人物、地点归属。配置、切换、结果未知处理和下游关联方式见[实现说明](ai-docs/recording-preprocess.md)。

### 共享上传的时间与去重

网页与手机以相同录音字节和相同 UTC 开始时间共用一个任务。新发布的录音区间从上传方提供的开始时间算起，以 worker 完整解码所得时长确定结束时间。手机提供的结束时间只作校验：与实际媒体相差超过 1 ms 则失败，不发布录音；已经保存的两条结束时间声明在 UTC 归一化后必须完全一致，不使用这项容差。

手机先上传时，不提供结束时间的网页上传可以直接取得同一任务的当前状态。网页先上传时，只有等 worker 保存了已验证的结束时间，才可接收匹配的手机声明；此前显式拒绝，可在有验证结果后重试。旧作业没有保存这一验证信息时也会拒绝，不离线补算或重跑。重复接收不改既有发布区间，也不重启作业；接收回执不代表入库。实现见[共享录音接入](ai-docs/recording-intake.md)。

## 旧 Ear Evidence 导入（兼容入口）

这一兼容路径通过 `ear-adapter` 从旧 Ear 的只读 Evidence API 取回已处理的录音、转写、局部说话人、声纹、环境声、GPS 和手机信息，再转为 Ear 记录写入①。它不重新识别，也不代表原生收件队列的数据来源。手动导入指定录音见[受管入口](#手动旧-ear-导入纳入模块中心)；下述单轮和常驻命令供旧部署维护。

- [职责与验收](../../../docs/design/work-breakdown-v1.2.md)（② 适配器一节）
- [数据流、导入规则与验收方法](ai-docs/implementation.md)
- [各类型 payload 字段](ai-docs/payloads.md)，供 ③④ 使用

`ear-adapter dry-run` 使用内存并模拟重启重扫（兼容 `--dry-run`）；`ear-adapter once` 向①导入一轮；`ear-adapter run --interval 60` 常驻扫描，SIGTERM/SIGINT 在当前录音处理结束后退出。①临时不可用、提交结果未知均留待下轮，配置/授权错误退出非零。首次音频导入保持一个原子批次，超限不会拆批；迟到 Context 独立追加。

### 2026-11-18 合并候选说明（历史记录）

下文“工作区未提交/未部署”等表述是当时的记录，不描述当前分支或部署。该轮合并候选以 `697de3b` 和当时的 `origin/dev`（`7f98132`）为基线，不以旧验收证明新候选通过。保留显式capture选择、locator加固及验证失败/修复记录，同时保留下面独立geo-adapter、`gps_geocode`与楼宇/provider v2缓存说明，不把地名当作③地点。

④读授权与新core profile仍有显式兼容门槛；查看已有数据不应隐式启动地图服务、转写或模型。远端dev更新范围、最小运行时及分工见[恢复交接](../../../ai-docs/plans/real-sample-web-mcp.md)，MCP仍是[proposed设计](../../../docs/proposals/mcp-interface.md)，不是本模块新输入渠道已上线。

**工作区里未提交的增补（不是 c5c31f8 的内容；2026-11-11 晚仍在修复，2026-11-12 已修复并通过，见“验证状态”）**

- **按已知 ID 显式导入**：`ear-adapter dry-run`、`once`、`run` 可重复传 `--capture-id <id>`（对应 `Runner.run_once(capture_ids=…)`）。显式选择时不调用旧 Ear 的列表接口，只对所选 ID 读 Evidence；不传则仍是原来的列表扫描。ID 必须是非空字符串，不含空白、控制字符、`/`、`\`，也不能是 `.` 或 `..`；先校验、去重、冻结，再做任何读写，非法输入以退出码 2 结束，提示固定、不回显输入，显式的空选择会被拒绝而不是当成“全部”。显式选择只是**选择条件，不是授权**：读权限预检、readiness、降级与缺声纹引用的规则都照旧，Pending 只在所选 ID 内重试；请求的 capture id 必须与响应里外层和内层 capture 记录一致，否则按协议错误处理。命令行参数会出现在进程列表和 shell 历史里，真实 capture ID 清单属于不入 Git、PR、日志的私有信息，使用前先评估，不要写进脚本或文档。
- **音频定位加固**：`InboxAudioLocator` 只在固定深度 `inbox/brain/<实例>/<手机日期>/<collection>/<时间>__<组 id>/` 下找文件；用 POSIX `dir_fd` 加 `O_NOFOLLOW` 逐级打开，根路径各级也不允许符号链接或 `..`，系统不支持时失败关闭；拒绝符号链接、硬链接、目录、FIFO、套接字等非常规文件；媒体类型须在白名单内且扩展名对应；大小与整文件 SHA-256 须同时匹配，读取过程中文件变化即拒绝；不打开同目录的转写、JSON 等其他文件。部署必须是可信的只读视图：它不抵抗挂载替换；对目录被并发搬出根只做尽力检测（每级目录打开后核对身份、失败路径关闭 fd，并在列目录与读哈希前后重新核对祖先目录链），不是文件系统锁，不保证没有竞争窗口，返回的是路径引用，不是永久文件句柄。检查失败（`AudioAccessError`）或旧 Ear 协议错误（`SourceProtocolError`）让命令以退出码 2 结束，不记录路径、文件名或响应正文。`HttpEarSource` 不使用环境代理、不跟随任何重定向，HTTP 错误不带 URL、头或正文。
- **验证状态（2026-11-11 晚记录，保留为历史）**：据任务交接，协调者正在修复 locator 的 fd 处理与并发路径检查，并把 ⑤ 接入根配置。作者对 `modules/preprocessing/adapters/tests` 只做了 `--collect-only`（197 项），没有运行任何测试；④ 的任务记录曾在 2026-11-11T20:05Z 观察到 `test_source.py` 有 26 项失败，当时 ② 正被并行修改，那是历史观察，不是当前结果。**当时**修复与统一检查完成之前，不要把中间输出当作 ② 全绿，也不要把这些增补当作已验证。显式 ID 导入没有对现场旧 Ear 验证；Compose 上命令行真跑与常驻模式的掉线恢复仍没做。汇总见[跑通计划第 2.1 节](../../../ai-docs/plans/mvp-runnable.md)。
- **验证状态（2026-11-12 更新）**：`test_source.py` 的 26 项失败已不再出现。仓库外日志：23:22Z `/tmp/ear-mvp-adapter-current.log` 为 189 passed、5 failed、3 skipped，5 项失败全在 `test_locator_safety.py`（目录 fstat 失败时 fd 未关闭 1 项、已打开的目录被搬出根仍被读取 4 项）；23:43Z `/tmp/ear-mvp-adapter-fixed.log` 为 194 passed、3 skipped，退出码 0；23:49Z 无开关的全仓运行 `/tmp/ear-mvp-unified.log` 为 1842 passed、651 skipped，退出码 0；四开关整体验收（退出码 0，2026-11-12T00:12:56Z 结束，2485 passed、11 skipped）也包含本模块，其间 `modules/preprocessing/adapters` 没有被修改。本次对 `modules/preprocessing/adapters/tests` 复跑同为 194 passed、3 skipped，跳过的 3 项是需要 `EAR_RUN_POSTGRES_TESTS`、`EAR_RUN_NATS_TESTS` 的 `test_storage_integration.py`。输入合成｜模型不适用｜外部不适用｜平台替身或测试夹具起的临时容器（本次整体验收与复核都只用合成数据；上面 2026-11-11 的真实旧 Ear 数据试跑是另一件事，不是这里的证据）。**没变的限制**：没有记录显示显式 ID 导入与加固后的 locator 在现场旧 Ear 或真实音频上跑过；Compose 上命令行真跑、常驻掉线恢复、adapter 正式身份仍没做；仍是工作区未提交、未提 PR、未部署。汇总见[跑通计划第 2.2 节](../../../ai-docs/plans/mvp-runnable.md)。

配置只读环境变量：`EAR_ADAPTER_EAR_URL`、`EAR_ADAPTER_EAR_TOKEN`、可选 `EAR_ADAPTER_DATA_ROOT`（默认 `~/.octopus/local`）；远程模式另需 `EAR_ADAPTER_STORAGE_URL`、`EAR_ADAPTER_STORAGE_TOKEN`。凭据不进入命令参数和日志，保存在被忽略的 `deploy/.env`。

`ear-adapter` 身份为 `adapter`，写权限由登记表 `writer=adapter` 决定；必须显式授予 `read_types=["audio_ref", "local_speaker", "voiceprint", "transcript_segment", "ambient_sound", "gps_point", "phone_info"]`，不需要订阅。每轮扫描先验证全部七种读权限，无授权不会被当作尚未导入。①当前 `init-identities` 只签发 api 管理员和 manage-worker，**没有 adapter 身份的签发流程**；正式部署由①负责人 / I 决定，本地测试用部署内 `AuthOperator.issue_principal("adapter", read_types=[...])`，不修改①部署脚本。

真实①联调测试已加入 PostgreSQL/NATS 双门控，2026-11-11 本机运行通过；同日真实旧 Ear 数据经 `Runner` 写入测试夹具起的临时①：384 段导入、重扫无重复、4008 个声纹事件的引用全部可读（[实现说明 7.3](ai-docs/implementation.md)）。该轮使用临时①的 Runner。独立识别进程配合常驻②的后续实测见[实现说明 7.4](ai-docs/implementation.md#74-独立识别进程的历史录音回放2026-11-14)。正式链路的 24 小时运行另行验收。② 的 `Runner`（显式 capture id、合成 Evidence）已被 `modules/core/storage/tests/test_attribution_runtime.py`（测试夹具起的临时 PostgreSQL/NATS/①）与 `tests/e2e/test_core_memory_loop.py`（`MemoryStorage`）用于合成入库联调，不是完整业务联调，也不是真实数据。旧 Ear 的列录音接口历史状态与 2026-11-05 内存试运行结果也保留在实现说明中。

### 独立运行旧 Ear 识别后端

以下是旧识别后端的兼容部署说明，不用于启用原生录音。手机可通过 ear-ingest 直接把录音交给旧 Ear 的识别进程；② 从该进程的 Evidence 接口取结果。这样部署时，Octopus Manager 和原 Octopus 手机 App 均可退出。仍需旧 Ear 的识别代码、FFmpeg、可访问的 MOSS 语音服务及本地 ECAPA/PANNs 模型。以下从本机已有的模型配置建立独立实例，运行目录、数据库、凭据和 inbox 都独立。首次准备在本仓库根目录执行：

```bash
original="${EAR_LEGACY_SOURCE:?设置旧 Ear 源码目录}"
profile="${EAR_LEGACY_CONFIG:?设置已有模型配置}"
recognition="$HOME/Library/Application Support/EarRecognition"
umask 077
mkdir -p "$recognition"
git clone --no-local "$original" "$recognition/source"
git -C "$recognition/source" checkout --detach 7b21bb81c8f6caacd95bccd61584d1a81d88a066
uv sync --project "$recognition/source" --frozen --no-default-groups --group speaker --group environment
"$recognition/source/.venv/bin/python" deploy/legacy_ear.py \
  --config "$profile" --service-dir "$EAR_LEGACY_SERVICE_DIR"
```

准备脚本把已配置的模型端点、检查点路径和对应的模型服务凭据复制到新实例，为②签发独立的只读凭据。已有的目标实例会受到保护。模型权重沿用配置中的路径，源模型服务必须能直连。启动命令可跨进程重启复用：

```bash
(cd "$recognition/source" && OCTOPUS_DATA_HOME="$recognition/data" HF_HUB_OFFLINE=1 NO_PROXY='*' no_proxy='*' \
  .venv/bin/python -m uvicorn ear.standalone:app --host 127.0.0.1 --port 8794)
```

`GET http://127.0.0.1:8794/internal/api/health` 可检查后端存活。为隔离回放，另起接收进程，用独立 token 和端口（例如 8795），把 `EAR_INGEST_INBOX_ROOT` 设为 `$recognition/data/local/inbox/brain`，将 `EAR_INGEST_EVENT_URL` 指向 `http://127.0.0.1:8794/internal/api/ingest/brain-event`。② 的 `EAR_ADAPTER_DATA_ROOT` 设为 `$recognition/data/local`，`EAR_ADAPTER_EAR_URL` 设为 `http://127.0.0.1:8794/internal`。`EAR_ADAPTER_EAR_TOKEN` 从独立数据目录内 `local/service/<owner>/octopus-service-ear/secrets/gateway.json` 的 `service_tokens.adapter` 读取。

隔离回放时，使用接收端的 `EAR_INGEST_TOKEN`，明确选择同一段的两份元数据。下例中，`device` 是 inbox 的设备目录名，`context_metadata` 和 `audio_metadata` 分别指向该段的 `phoneContext`、`richVoice` 元数据 JSON。两个命令各发送一份附件，先发送 Context 的顺序用于测试旧 Ear 等待音频的行为。

```bash
uv run python modules/core/ingest/scripts/replay_record.py --device "$device" --url http://127.0.0.1:8795 "$context_metadata"
uv run python modules/core/ingest/scripts/replay_record.py --device "$device" --url http://127.0.0.1:8795 "$audio_metadata"
```

切换在用手机链路时，同步切换在用接收服务的 inbox 和事件目标，并让负责正式数据的②指向同一实例；只启动隔离实例，手机仍沿用已有接收端。旧识别后端属于兼容依赖，将来由自有识别实现接替。

常驻②可配置 `EAR_ADAPTER_DELIVERY_DB=<inbox>/.ear-ingest/delivery.sqlite3`。Context 晚于首次音频入库时，下一轮扫描按回执补写新增 GPS 和手机状态，保留原转写与声纹。

该兼容部署记录中的本机入口共用上述独立识别实例，MOSS 在配置的模型服务器上做归档转写与说话人分离。Mac 上的 `com.prts.ear-archive-adapter` 每 30 秒从识别实例向①导入。正式逐句数据类型是 `transcript_segment`。用只执行读取的脚本指定手机和带时区的起止时间，返回与区间相交的句子，每行一个 JSON。说话人标签仅在同一个 `speaker_scope` 内有效。

```bash
# 先配置 EAR_ADAPTER_STORAGE_URL 和 EAR_ADAPTER_STORAGE_TOKEN
uv run python modules/preprocessing/adapters/scripts/read_transcripts.py --device "$device" --start "$start" --end "$end"
```


Mac 的用户 LaunchAgent `com.prts.ear-recognition` 在登录或 8794 退出后按 30 秒周期启动识别实例，使用独立数据目录，并限制该进程连接 Octopus Manager。已在监听的实例可继续处理队列。

可配置的仓库内启动入口与占位 LaunchAgent 见[部署说明](../../../deploy/launchagents/README.md)。读回脚本逐句返回 `id`、`audio_ref_id` 和 `local_speaker_id`，便于核对稳定引用。

## GPS 逆地理编码

`geo_adapter` 已实现为同一 uv 项目下的独立进程，依据[已采纳提案](../../../docs/proposals/gps-reverse-geocoding.md)。读取①的待编码 `gps_point`，写追加式 `gps_geocode`，供④作为原始证据使用；不创建③的 `place`，不访问旧 Ear。

```bash
uv run geo-adapter dry-run
uv run geo-adapter once
uv run geo-adapter run --interval 60
```

- `dry-run` 只读取①并报告待处理数量，不调用地图服务、不写①；仍校验配置和两类读授权。
- `once` 扫描至待处理集合为空或一个点的瞬态重试耗尽；`run` 轮间默认等待60秒（1–86400），SIGTERM/SIGINT 在当前点的有限请求/写入完成后退出。并发持续导入时一轮可能持续处理新点。
- 高德用于本地中国陆地掩膜内坐标，先将 WGS84 换算为 GCJ-02；其他坐标用 Nominatim 兼容 `/reverse`。仅配置一个 provider 时全部使用它。掩膜为粗分辨率，不保证边境、海岸和小岛精度，数据来源及限制见[实现说明](ai-docs/implementation.md#8-gps-逆地理编码实现)。原生 Photon API 不是 Nominatim `/reverse`，不能直接填入。
- 地图结果提供地址和最近楼宇：高德取200米内商务住宅类别的最近 AOI/POI；Nominatim 仅取明确的楼宇名称，距离为 null。具体字段及筛选规则见[已采纳提案第3节](../../../docs/proposals/gps-reverse-geocoding.md#3-payload草案以契约为准)。两个 provider 的解析缓存均已升级 v2，旧缓存不会复用；已写入①的记录不会自动重查。
- 瞬态重试耗尽立即结束本轮，不再请求剩余点；未超过最长等待不写记录，下一轮重试。仅当 UTC 墙钟距点的 `ingested_at` 超过最长等待时写 `failed`。非法坐标不请求地图，直接写 `provider=invalid`、`status=failed`，其余地图字段为 null，继续后续点。明确无结果写 `no_result`；已写的三种状态均结束④的地名等待。配置/鉴权错误退出2，不写失败记录。①临时不可用或提交结果未知留待下轮，`once` 返回1。正常或仅推迟返回0；`once` 写入 failed 返回1。`deferred` 为因瞬态故障结束本轮时仍待处理的总点数（包括未请求的后续页），不表示请求失败次数。

配置仅取环境变量（模板见 [deploy/.env.example](../../../deploy/.env.example)）：

| 环境变量 | 含义/默认值 |
|---|---|
| `GEO_ADAPTER_STORAGE_URL`、`GEO_ADAPTER_STORAGE_TOKEN` | 必填，①根地址与 adapter 身份令牌；不回退 EAR_ADAPTER 配置 |
| `GEO_ADAPTER_AMAP_KEY` | 高德 Web 服务 key；与下一项至少配置一个 |
| `GEO_ADAPTER_NOMINATIM_URL` | Nominatim 兼容服务根地址，可带路径前缀，不带 `/reverse`、查询参数或凭据 |
| `GEO_ADAPTER_DATA_ROOT` | 缓存目录，默认 `~/.local/share/ear/geo` |
| `GEO_ADAPTER_DELAY` | HTTP 请求起点最小间隔，默认1秒，范围0–60；包括重试，单进程限速 |
| `GEO_ADAPTER_TIMEOUT` | HTTP 超时，默认10秒，范围0.1–60 |
| `GEO_ADAPTER_ATTEMPTS` | 每点最大尝试次数，默认3，整数1–5 |
| `GEO_ADAPTER_MAX_WAIT_SECONDS` | 从点入库起允许等待的秒数，默认21600（6小时），有限非负数；0表示首次耗尽且入库时间已过去就写 failed |

`geo_adapter` 仍使用 `adapter` 身份，单独令牌至少授予 `read_types=["gps_point", "gps_geocode"]`，不需订阅；若两进程共享令牌，则在旧 Ear 的七类基础上增加 `gps_geocode`，共八类。旧 `ear-adapter` 仍只检查其七类输入。④ extraction 身份须额外读取 `gps_geocode`。已有①部署需由运维显式运行可信 `bootstrap` 更新核心登记表并补授权，普通启动不自动登记；现有 `init-identities` 不负责签发这些身份。

日志仅输出计数、状态和异常类，不输出凭据、坐标或地名。缓存包含地点数据，置于被忽略的数据目录，`geo-cache.sqlite3*` 也全局忽略。运行单个 geo-adapter 进程，按所用地图服务的限速要求配置间隔。

## LibreChat 源适配器（可选）

`librechat_adapter` 是可选的独立适配器（不是分析插件），把**一个个人 LibreChat 账号**的会话、消息和附件真实字节导入 Ear：文件字节进 Ear 私有文件卷，`chat_session` / `chat_message` / `chat_attachment` 原始记录经与其他适配器相同的 AppendRaw 写入 ①。来源侧是只读、按版本核对的导出器（`tools/librechat_export.mjs`），编辑以追加修订表达，源端删除不会删除 Ear 里的数据。

```bash
uv run librechat-adapter dry-run --from-file export.ndjson
uv run librechat-adapter once
uv run librechat-adapter run --interval 300
```

默认仍直接处理。可在固定账号和卷上通过 `EAR_LIBRECHAT_MATERIAL_ROOT` 显式让使用受信导出命令的 `once` 走[共享持久收件](../../core/materials/README.md)。队列只收完整的原生导出（含附件字节），最多 512 MiB；已有待处理导出时仅重试该份，不取更新的快照。业务写入和文件落盘确认前不推进水位。不会增加计划任务；启用后，同一设备不能自动退回直写。操作限制见[持久分派设置](ai-docs/librechat-source.md#51-显式持久分派仅-once)。

新数据类型须先在共享登记表登记并给 adapter 身份读权限（`librechat-adapter registry` 打印定义）。数据流、契约字段、版本边界、最小权限设置和合成测试见[实现说明](ai-docs/librechat-source.md)。

## 手动旧 Ear 导入纳入模块中心

使用既有的受信任实例、来源账号与存储凭据运行 `ear-adapter module-once --module-state-dir /absolute/private/control --capture-id ID`（可重复传多个 `--capture-id`）。也可用 `python -m ear_adapter`。每次只导入明确指定的录音；检查启用状态后才连接来源或 Storage。模块中心只控制受管入口，不执行导入、不扫描、不启用转写，不撤销已有记录。现有内部管理和维护命令不注册为可从网页启动的任务；部署人员不要把这些命令用来绕过停用。

## 旧 Ear 材料收件与分派（可选）

旧流程保持默认。需要显式隔离收件和处理时，`ear-adapter material-accept` 将选定的 Evidence 及必要声纹响应持久收件（每件最多 16 MiB），不写业务；`ear-adapter material-deliver` 只投递所选录音至原处理逻辑，不访问旧 API 或重跑识别。两者均要求已启用的旧 Ear 模块，以及相同的 `--materials-root`、`--source-id`、`--module-state-dir` 与显式 `--capture-id`。旧音频文件仍通过已有只读目录访问；缺文件或 Storage 未确认时不确认投递。不使用真实 ID 作为示例或写入日志。
