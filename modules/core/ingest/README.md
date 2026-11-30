---
audience: human
doc-type: reference
---

# 核心收件：手机上传与兼容传输

接收手机 multipart 上传。默认写入旧 Ear 已有的 Brain inbox 布局，可按单条事件通知旧 Ear 转写和处理上下文；另可显式切换到预处理的原生录音接收队列。本服务不写存储，不修改旧 Ear，不承担音频处理或 Octopus 服务发现。

[手机录音链路设计](../../../docs/proposals/phone-recorder-extraction.md)说明职责；这里的旧格式、覆盖重传和本机时间目录属于外部 inbox 兼容边界，不改变存储的只追加及 UTC 数据契约。本页是接收端配置指南，不是任何主机的在线部署清单。

跨平台实现请先读[手机客户端协议与固定测试向量](../../../docs/modules/phone-client-protocol.md)；其中单列当前 iOS 与接收端的不一致和待定项。

它不是第二个手机采集模块。[版本化源材料入口](../../../docs/modules/phone-client-protocol.md#11-独立源材料上传服务端可选)可选启用，配对客户端可分别提交录音与 GPS，在通用材料队列取得独立回执。以下旧 multipart、配对、设备回执和 Context 路径不变。

## 启动

在仓库根执行；环境变量由部署环境注入，凭据保存在被忽略的 `deploy/.env`，服务不会自动读取 dotenv：

```sh
uv sync --locked
uv run ear-ingest serve --host 0.0.0.0 --port 8791
```

| 环境变量 | 含义 |
|---|---|
| `EAR_INGEST_TOKEN` | 必需的共享 bearer token；未配置或全空白时启动失败 |
| `EAR_INGEST_INBOX_ROOT` | 仅旧模式使用，默认 `~/.local/share/ear/inbox/brain`；旧部署可显式设为 `~/.octopus/local/inbox/brain`；测试务必使用临时目录 |
| `EAR_INGEST_EVENT_URL` | 推荐配置。旧 Ear 可直连的单条事件完整 URL，例如 `http://127.0.0.1:8794/internal/api/ingest/brain-event` |
| `EAR_INGEST_NOTIFY_URL` | 兼容旧部署，可选的 `/api/ingest/reconcile` 完整 URL。与 EVENT_URL 互斥 |
| `EAR_INGEST_NATIVE_ROOT` | 预处理原生队列的私有绝对路径。HTTP 进程还必须同时设置以下两个 PHONE 变量才会启动原生模式。与两种旧通知 URL 均互斥；不读写旧 inbox |
| `EAR_INGEST_NATIVE_PHONE_DEVICE_ID` | 原生 HTTP 唯一允许的设备 ID，大小写无关。必须是操作者拥有且已核验使用 EarRecorder 会话时钟的设备，不是任意 iOS 设备 |
| `EAR_INGEST_NATIVE_PHONE_AFTER` | 原生 HTTP 的固定启用时刻，使用带已知偏移的时间（建议 UTC `Z`）。以**实际段起点**为准，从该时刻起接收，不补旧段 |
| `EAR_INGEST_NATIVE_MAX_BYTES` | 原生上传的请求正文上限（含 multipart 开销），默认 134217728 字节，允许 1–536870912；预处理仍可按媒体类型施加更小的附件上限 |

`GET /health` 无需鉴权，返回 `{"ok": true}`；不检测旧 Ear、磁盘空间或通知连接。CLI 默认绑定 `127.0.0.1:8791`，可用 `--host`、`--port` 修改。文件锁采用 POSIX `flock`，支持本机 macOS/Linux；部署文件系统须支持该锁与原子 rename。

## 原生自动接入（可选）

默认仍为旧模式。仅在已核验设备上启用原生 HTTP：用可信渠道确认操作者持有的设备及 EarRecorder 版本，核对非首段上传的 `timestamp` 与独立记录的会话起点一致，并且加上段偏移后与实际段起点一致。仅向该客户端发放用于该接收端的上传凭据，不与 Octopus 或未核验的客户端共用；设备头不是客户端证明，持有同一凭据的其他客户端也能声称自己是该设备。无法核验或隔离凭据时，不要开启原生 HTTP。升级或更换采集端后重新核验。

为同一接收地址处理上传的所有进程（普通、配对、加密中继）配置相同的 `EAR_INGEST_NATIVE_ROOT` 和两个 PHONE 变量，同时去掉两种旧通知 URL；缺失、无效或混用的配置拒绝启动。选择启用时的固定时间，不要用每次重启的当前时间，也不要为接收积压而把时间回拨。仅配置 PHONE 变量、未设 ROOT 时仍是旧模式。路径及其父级需符合预处理原生队列的安全要求，现有父目录不可经软链接，队列为运行用户所有的私有目录（参见[预处理录音接收实现](../../preprocessing/adapters/ai-docs/recording-intake.md)）。配置旧 `EAR_INGEST_INBOX_ROOT` 不会让原生模式回退或双写。不用旧 Ear、旧 inbox 或旧交付数据库，也不扫描或迁移历史。

- 地址、两条上传路由、Bearer 鉴权、配对、`/health` HMAC 和加密中继协议不变；HTTPS 回退仍需把同一请求转给该接收端。原生上传先鉴权，再比较当前请求唯一的 `X-Device-Id`，非配置设备返回 403，不读取 multipart 正文。中继在鉴权并解出录音请求的元数据后执行同一设备限制，再读取剩余正文并检查正文与帧开销；验证结束帧后才转入接收端。外层设备不符（403）或超限（413）不产生中继回执。长度、设备范围限制不应用到旧模式、配对、健康检查和实时转写。
- `timestamp` 必须是 `YYYY-MM-DDTHH:MM:SS[.小数]Z` 或带明确 `±HH:MM` 的会话起点。先规整到 UTC，再加相对毫秒。以计算出的段起点与固定启用时刻比较：早于启用即返回 400，不入队、不归档、无持久确认，即使段结束晚于启用；会话较早但段起点达到启用时刻的段可以接收。同一设备（统一小写）、组、段号和类型构成稳定键。不从客户端的 `source`、`X-User-Id`、文件名、设备名前缀、路由或中继 ticket 推断时间基准。
- `richVoice` 必须是预处理支持的音频，原生队列只对音频安排识别。`phoneContext` 独立归档，不等音频，不表示已提取 GPS 或手机状态。接收端将 `phoneIMU`、`phoneNotes` 分别交给预处理的 `imu`、`notes` 归档类型；**所用 `RecordingIntake` 必须支持相应类型才会成功**。不支持的类型和坏文件返回非 2xx，不回退到旧 Ear，也不伪装成音频或 Context。
- 仅在共享 intake 确认持久化后返回 `{"ok":true,"record_id":"…","path":"…"}`。原生 `record_id` 是 intake ID；`path` 仍为绝对诊断路径，但指向真实队列目录，不是 Brain JSON。重试相同内容可得到原回执；共享 intake 判定冲突返回 409，不覆盖已受理数据。成功只确认队列或归档，不代表识别成功、数据已写入存储或下游可用。

这一步是**同主机、同一受信任本地持久卷**的自动交接：ingest 生产，预处理消费，二者须由部署者明确配成看到同一队列。分主机不假设有挂载，生产使用前需要经过鉴权的加密 store-and-forward、可靠重试和持久确认；现有手机中继不会替代该服务间交接。

容量：为共享 spool 使用专用、有配额的持久卷并监控剩余空间。HTTP multipart 的大附件和加密中继的解密正文仍使用进程的临时目录；启动原生进程前，将 `TMPDIR` 指向预先创建的服务私有、有限额且容量足够的目录（不要依赖容器的小 `/tmp`）。按并发预留直接上传的 multipart 暂存和 spool 写入；中继再多一份解密正文。请求字节上限不是卷容量或并发上限。

### Octopus 手机上传和独立落地

- **Octopus iOS 不可直连原生 HTTP**，旧 Brain 路由兼容不代表时钟兼容。已核对的 Octopus iOS `6786977` 在部分分段上传段起始的绝对时间，也可能回退到会话起点（见[原生接入时的兼容记录](https://github.com/Echo-As-Record/Echo-As-Record/blob/eb6d9c408819de4f8bec5dc566996a7fdc820f16/services/ingest/README.md#octopus-手机上传和独立落地)）；无法由 HTTP 字段可靠区分，重复加偏移会移动记录时间。请继续使用旧模式，或仅在独立核验原始段时间和真实封口之后使用下述 finalized 入口；不接管 Octopus Manager、PC 发现或登录。
- 对仍落在其它 Octopus 接收端的文件，`ear-ingest octopus-finalized` 仅提供一个**本机可信生产者**的单次入口。上游必须在真正封口后主动调用并提供最终字节、原始段时间和事件时间；不要把此命令直接暴露给网络或不受信任的调用者。它不接受文件路径，不搜索旧 inbox、目录或历史清单。
- 额外显式配置 `EAR_INGEST_OCTOPUS_DEVICE_ID`（唯一允许设备，大小写无关）和 `EAR_INGEST_OCTOPUS_FINALIZED_AFTER`（固定启用时间，带时区）。这两个变量只授权可信封口事件，不会启用原生 HTTP；仅运行封口入口不需要 PHONE 变量。输入为一行 UTF-8 JSON（含 LF 最多 8192 字节），后接该条附件的原始字节并立即 EOF。对象字段必须恰好如下，字段顺序任意：

  ```text
  event="record.finalized.v1", device, group_id, segment_index, type, media_type,
  started_at, ended_at, finalized_at, size, sha256
  ```

  起止时间为**绝对时间**；无结束时间只允许第 0 段会话 Notes（`ended_at: null`）。结束（无结束用起点）与可信封口时间均不能早于启用时间；封口时间不能超前或超过 24 小时。`size` 为正整数字节数且受原生上限约束，`sha256` 为 64 位小写十六进制。独立校验长度和摘要后才入队；退出 0 且输出 JSON 代表已持久确认，非零不确认。生产者负责保留附件、在允许窗口内重试以及观察非零退出。与 HTTP 路径使用同样的身份，不应同时配置两路投递，尤其是两路时间基准未对齐时。

- `ear-ingest octopus-bridge` 可由操作者单次运行，从 Octopus 拥有的专用原始封口导出读取有界批次，校验后通过同一 finalized 入口入队；也可以只输出一条已校验的 wire frame，交给异机接收端。不安装 Octopus 钩子，不读取旧 Ear，不调度或补扫历史。前置条件、导出格式和重试见 [Octopus 封口导出接入](octopus-bridge.md)。若只有旧 Ear 拥有的挂载，或上游无法提供确切的物理段时间及封口事件，则不能激活。

## macOS 登录后常驻

如需在 macOS 登录后常驻，可由操作者配置用户 LaunchAgent `~/Library/LaunchAgents/com.prts.ear-ingest.plist`，标签为 `com.prts.ear-ingest`（下方隔离脚本要求此标签和监听参数）。在已同步的仓库工作环境中，由启动器从私有 `deploy/.env` 注入 `EAR_INGEST_TOKEN` 等所需变量，再从仓库根运行 `uv run --locked --no-sync ear-ingest serve --host 0.0.0.0 --port 8791`。如需在退出后重启，在 launchd 配置中显式启用。用户 LaunchAgent 在登录后运行，Mac 睡眠期间无法接收。以下命令用于已安装该配置的主机。

```sh
launchctl print "gui/$(id -u)/com.prts.ear-ingest"
curl --noproxy '*' --fail http://127.0.0.1:8791/health
# 修改口令后重启
launchctl kickstart -k "gui/$(id -u)/com.prts.ear-ingest"
```

手机与 Mac 网络互通时，在手机填 `http://<LocalHostName>.local:8791` 并保存口令。Mac 上用 `scutil --get LocalHostName` 查看名称。Mac 上的健康检查只覆盖本机路径。可在手机 Safari 打开相同地址的 `/health` 验证网络，再用获准的测试上传核对接收目录中的音频和 Context 两条记录。

### 插线测试公网回退

在 Mac 保持 USB 调试连接，手机关闭 Wi-Fi 并开启蜂窝数据。先确认备用 HTTPS 入口能访问本机接收端。以下命令使本机接收端在指定时间内仅监听回环地址，USB 和 Wi-Fi 客户端都无法直连 8791；本机隧道仍可转发到接收端。命令会短暂重启接收进程，请在测试分段封口前运行。

```sh
python3 modules/core/ingest/scripts/isolate_direct.py --seconds 600
```

脚本适用于上面记录的 macOS 用户 LaunchAgent，使用临时配置，计时结束或按 Ctrl-C 后重新加载原配置并验证监听。隔离期间检查 Mac 的局域网 IP 请求失败、备用入口健康，然后用手机的 `upload_probe`、`upload_dispatch` 和真实 inbox 验收。该方法隔离的是接收端直连路径；单凭这三个结果无法识别手机公网请求使用的无线接口。

## 上传协议

以下详细的旧格式、覆盖重传、无总量限制和文件路径指默认旧模式；原生模式的差异见上文。

- `POST /api/v1/record`；兼容 `POST /api/v1/instances/{instance}/service/api/v1/record`，其中 instance 必须与 `brain___<X-Device-Id>` 大小写无关地一致。
- `Authorization: Bearer <token>` 必需，常量时间比较，失败 401；在解析上传体前鉴权。
- `X-Device-Id` 必需，满足 `^[A-Za-z0-9._-]{1,128}$` 且不能为 `.` 或 `..`，落盘统一小写；缺失或非法返回 400。
- `X-User-Id` 可选，以 `user_id` 写入 record；它只是元数据，不是另一套用户授权。
- multipart 字段：`name`、`text`（可为空）、`type`（`richVoice` / `phoneContext` / `phoneIMU` / `phoneNotes`）、`source`、`group_id`、`segment_meta`、`segment_start_ms`、`segment_end_ms`、`timestamp`、一个 `file`；`context` 可选。
- `segment_meta` 是 JSON 对象字符串，`segmentIndex` 必须为非负整数；若包含 `segmentStartMs` / `segmentEndMs`，须与顶层毫秒字段一致。`source` 等额外 meta 内容原样保留。
- 时间偏移为非负整数毫秒，end 必须大于 start；会话级 `phoneNotes` 可按原 Octopus 格式使用 segmentIndex/start/end 全 0；`timestamp` 为会话开始 ISO8601。推荐明确时区；无时区按服务本机时区解释，与 brain 一致。
- `group_id` 使用与 device 相同的安全字符及长度限制，保留大小写。路径型附件名、重复/未知字段和不合法数据返回 400。

成功返回 `{"ok": true, "record_id": "…", "path": "绝对 record JSON 路径"}`。请求体由 Starlette multipart 解析器流式接收，较大文件暂存磁盘，再按 1 MiB 块复制到 inbox 临时文件；不会整读上传到内存。文本字段限制为每字段 1 MiB，不设置录音总大小上限；部署需给临时目录与 inbox 预留空间。

## 文件与重传

```text
<inbox>/<device>/<会话开始的本机日期>/phone/<HH-MM-SS>__<group_id>/
  segment_1_richVoice_from_20-51-29_to_21-21-29.json
  segment_1_from_20-51-29_to_21-21-29__01__segment_0002.m4a
```

record 保留上传字段，增加 `id` 和 `files` 清单，JSON 使用 UTF-8、两空格缩进、不转义中文、无结尾换行。目录和文件名按会话起始时间加相对偏移转换为本机时间；record 的 timestamp 保留输入时区并规范化为 ISO8601。

同一 `(device, group_id, type, segmentIndex)` 保留首次 record id，重传替换文件和 record；附件名、偏移甚至会话 timestamp 改变时，也删除旧版本文件。按 device 用隐藏 `.ingest.lock` 串行，锁文件保留，不影响旧 Ear 的 glob。附件先原子替换，record 后原子替换，再清理旧文件；这保证每个文件不会暴露半写内容，**不是多个文件的事务**。定向投递模式会记录尚未完成的替换计划，重启时先修复；单纯落盘模式依靠同条重传清理中断的替换。无 fsync 断电持久性保证。inbox 应由服务管理，禁止不受信任进程并发更换目录/软链接。

## 旧 Ear 通知与兼容差异

配置 `EAR_INGEST_EVENT_URL` 后，接收端独立保存每个附件，再异步 POST 一条 `brain.record.received` 到指定的旧 Ear。两端须看到相同绝对路径的 inbox，通常都在 Mac 上。上传响应只确认文件和投递状态已保存。旧 Ear 暂停、离线或重启期间，手机仍可持续上传。接收端重启后继续待办，不扫描其他来源的记录，也不追发启用前就存在的文件。

| 类型 | 定向投递行为 |
|---|---|
| `richVoice` | 单独投递，受理后保存 capture ID 和可选 pipeline run ID。音频可先于任何附件受理 |
| `phoneContext` | 单独投递。若对应音频尚未受理，保留待办。相同 device、group、segmentIndex 的音频受理后立即唤醒重试，旧 Ear 负责验证实际匹配 |
| `phoneIMU` | 独立保存并标记 archived。旧 Ear 的音频扫描能识别部分同段 IMU sidecar，当前没有确认晚到 IMU 的单条补挂接口 |
| `phoneNotes` | 独立保存并标记 archived。旧 Ear 没有已确认的消费接口 |

状态保存在 `<inbox>/.ear-ingest/delivery.sqlite3`。查看队列和已受理事件可执行以下只读查询。每个消费者保存自己的 seq 游标；receipt 表示旧 Ear 受理，不表示 ASR 或适配器已完成。

```sql
SELECT kind, state, reason, count(*) FROM jobs GROUP BY kind, state, reason;
SELECT seq, instance, record_id, kind, capture_id, pipeline_run_id, accepted_at
FROM receipts WHERE seq > 0 ORDER BY seq;
```

网络错误、无效响应及旧 Ear 的 `retry` 会退避 1 秒至 5 分钟，再次投递同一条。旧 Ear 明确返回 `rejected` 才终止该版本。相同内容的重传保留受理状态，修改后的 record 或附件会重新投递。远端接受与本地写回之间发生崩溃可导致重复调用，依赖旧 Ear 的 capture / Context 幂等规则。上传 token 不发给旧 Ear。切换独立部署时要同时选用该部署的 inbox 和队列。

历史部署可单独配置 `EAR_INGEST_NOTIFY_URL`。它在上传后后台 POST 一次全 inbox reconcile（5 秒超时），失败只记录日志。此旧接口可绕过自动摄取暂停开关；定向事件遵守暂停状态。两个变量均未设置时只写 inbox。接收端不依赖旧 Ear 有周期补扫；不要用历史通知路径替代定向投递的持久重试。

与 brain channel 的已知差异：

- 只实现上述手机 multipart 接口；不提供列表、附件下载、远端同步和 Octopus 事件。
- 不写 `attachments` 中指向 Octopus 下载接口的 URL，避免记录无效地址；旧 Ear 直接读取 `files[].stored_name`，`attachments` 默认空列表可解析。
- 首次 id 同样为 UUID4 hex；重传保留 id，且按四元组清理旧路径，比 brain 按文件名覆盖更严格。
- 对路径、meta、时间和重复字段严格拒绝；brain 对部分非法输入会宽容转换或回退。
- 四种类型都走 phone 布局。兼容基线的 Brain registry 对 `source=local` 的前三种走 phone，未收录 `phoneNotes`；ingest 额外接收该类型。旧 Ear 尚无已确认的 Notes 消费链，保存成功不代表 Notes 已被处理。
- 同名附件若已归另一条 record，返回 400，避免不同类型覆盖彼此的内容。

实现依据、边界及验证命令见[实现说明](ai-docs/implementation.md)。

## 临时 inbox 的 curl 验收

在允许本地监听的独立终端执行；先确认回环端口 `18791` 空闲。示例使用合成 token 和临时 inbox，不连接旧 Ear、原生队列或实时转写：

```sh
(
set -eu
INGEST_SMOKE_DIR=$(mktemp -d)
unset EAR_INGEST_EVENT_URL EAR_INGEST_NOTIFY_URL EAR_INGEST_NATIVE_ROOT EAR_TRANSCRIPTION_URL
export EAR_INGEST_TOKEN=synthetic-smoke-token
export EAR_INGEST_INBOX_ROOT="$INGEST_SMOKE_DIR/inbox"
printf 'synthetic-audio' > "$INGEST_SMOKE_DIR/segment_0002.m4a"
uv run ear-ingest serve --host 127.0.0.1 --port 18791 &
INGEST_SMOKE_PID=$!
trap 'kill "$INGEST_SMOKE_PID" 2>/dev/null || true' EXIT
# 等待 /health 成功后，再上传；失败则停止，不向其他服务提交。
INGEST_SMOKE_READY=0
for attempt in 1 2 3 4 5; do
  if curl --noproxy '*' --fail --silent http://127.0.0.1:18791/health; then
    INGEST_SMOKE_READY=1
    break
  fi
  sleep 1
done
if [ "$INGEST_SMOKE_READY" = 1 ] && kill -0 "$INGEST_SMOKE_PID" 2>/dev/null; then
  curl --noproxy '*' --fail-with-body http://127.0.0.1:18791/api/v1/record \
    -H "Authorization: Bearer $EAR_INGEST_TOKEN" \
    -H 'X-Device-Id: IOS-SMOKE' \
    -F 'name=PhoneVoice' -F 'text=' -F 'type=richVoice' -F 'source=local' \
    -F 'group_id=synthetic-session' \
    -F 'timestamp=2026-11-12T11:21:29.157Z' \
    -F 'segment_meta={"segmentIndex":1,"segmentStartMs":1800000,"segmentEndMs":3600000,"source":"phone_local_auto"}' \
    -F 'segment_start_ms=1800000' -F 'segment_end_ms=3600000' \
    -F "file=@$INGEST_SMOKE_DIR/segment_0002.m4a;type=audio/mp4"
  find "$EAR_INGEST_INBOX_ROOT" -type f
else
  echo "Smoke receiver did not become ready" >&2
  exit 1
fi
kill "$INGEST_SMOKE_PID" 2>/dev/null || true
wait "$INGEST_SMOKE_PID" 2>/dev/null || true
trap - EXIT
)
```

此字节串只验证传输与落盘，不是可解码的录音。公网、真机、识别与预处理入库需分别验证，见[验证边界](../../../ai-docs/verification.md)。


### 手机的备用 HTTPS 入口

直连和备用入口须转发到同一接收端，保留请求路径、Authorization 和 multipart 正文。普通 `GET /health` 仍返回 `{"ok":true}`。手机探测时调用 `GET /health?challenge=<32位小写十六进制随机数>`；返回的 `proof` 是以接收 token 为密钥，对 UTF-8 字符串 `ear-health-v1:<challenge>` 计算的 HMAC-SHA256 小写十六进制值。使用随机高熵 token。更改接收端配置后重启进程使配置生效。接收服务和 Mac 都需要在线，手机离线时保留文件。临时隧道适合联调，换域名后需在手机重新保存备用地址。

固定公网备用入口可使用 Mac 已登录的 Tailscale Funnel。首次启用时由 tailnet 管理员确认 CLI 提供的授权页。在 Mac 上运行：

```sh
tailscale funnel status
tailscale funnel --bg --https=443 http://127.0.0.1:8791
tailscale funnel status
```

先确认 443 根路径可供本接收服务使用。将输出中的完整 HTTPS 根地址保存到手机的「备用 HTTPS 地址」，保留原直连地址与 token。Funnel 由 Mac 端提供，手机无需连接 Tailscale。保留此 Mac 的 Tailscale 设备名与 tailnet DNS 名。公网验收应从 tailnet 之外请求带随机 challenge 的健康接口并校验 proof，再在直连隔离时核实手机实际上传的附件。若 Mac 睡眠，手机继续本地排队。

### 设备配对与公网入口

Mac 上保留兼容端口 8791，另一个终端用相同的接收目录启动配对服务。在同一个 macOS 用户下生成邀请。如果配置了异步投递或转写，两个服务使用相同的环境配置。

```sh
uv run ear-ingest serve --paired --host 0.0.0.0 --port 8792
# 在另一个终端运行，iPhone 系统相机扫描终端中的二维码
uv run ear-ingest pair
```

Mac 用 Bonjour 发布自己的接收端 UUID。邀请五分钟有效，首台兑换的手机可在有效期内重试。身份、设备凭据和 TLS 私钥位于 `~/Library/Application Support/EarIngest/pairing`（可用 `EAR_PAIRING_HOME` 指定）。删除该目录后需要重新配对。手机用二维码内的指纹验证 Mac，凭据保存在手机钥匙串中。

跨网部署时，由运营方配置泛域名（例如 `*.ear.example.org`）指向公网中继，并提供按 TLS SNI 转发的入口。例如在 FRP 的 HTTPS 虚拟主机端口启用 443，Mac 的 frpc 使用 `type = "https"`、`localIP = "127.0.0.1"`、`localPort = 8792`，将 `customDomains` 设为这一台 Mac 对应的完整主机名。中继须将原始 TLS 字节转发到 Mac，手机会校验 Mac 的证书。运营方须限制每台 Mac 能注册的主机名。域名、DNS 和中继需单独部署。

```sh
uv run ear-ingest pair --relay 'https://{receiver}.ear.example.org'
```

命令将占位符替换为本机 UUID。没有配置公网入口时，二维码仅提供局域网配对。Mac 睡眠期间上传依靠手机队列等待恢复。

若选择 HTTP 加密中继而非 HTTPS 透传，可由运营方配置 FRP HTTP 入口。例如让 Mac 的 frpc 连接 `relay.example.org:7000`，以 `type = "http"` 注册分配给该 Mac 的子域，目标为 `127.0.0.1:18873`。先按实际分配的根地址设置 `EAR_INGEST_HTTP_RELAY`；再在同一 Mac 上使用相同的配对目录、接收目录及接收环境运行：

```sh
uv run ear-ingest relay --port 18873
# 在另一个终端生成五分钟有效的二维码
uv run ear-ingest pair --relay http://ear.example.org:8080
```

这种 FRP 配置只连接专用加密入口。手机与 Mac 以邀请中的随机秘密完成加密配对，再用每台手机的独立凭据派生请求、响应和回执密钥。每个请求使用随机标识，录音和 GPS 分块用 AES-256-GCM 加密；Mac 验证完整结束帧后提交给本地接口。手机校验与该请求绑定的回执后才将附件标为已上传。中继能看到设备标识、传输时间和大小。如需常驻，可为加密入口和配对服务分别配置用户 LaunchAgent（例如 `com.prts.ear-ingest-relay` 和 `com.prts.ear-paired-relay`）。不同 Mac 使用各自分配的子域名。

同一接收地址的直连（示例 8791）、配对（8792）与加密入口（18873）应使用相同接收配置。旧模式定向投递时，各进程使用同一个 `EAR_INGEST_EVENT_URL`，并让 `EAR_INGEST_INBOX_ROOT` 与旧 Ear 看到的绝对路径一致；原生模式改用同一私有队列和设备门控，不配置旧通知。接收回执不是识别或预处理入库结果，参见[适配器说明](../../preprocessing/adapters/README.md)。

中继地址通过 `EAR_INGEST_RELAY_URL` 或 `pair --relay` 配置。HTTP 加密中继还须设置 `EAR_INGEST_HTTP_RELAY` 为完全相同的根地址；默认不允许 HTTP 中继。手机仅使用配对得到的地址。

### 实时转写

若宿主另行提供兼容的本机转写进程，可将 `EAR_TRANSCRIPTION_URL` 设为例如 `http://127.0.0.1:8793`，重启 ingest 后通过已鉴权的 `/api/v1/transcription/` 访问。只接受带端口的 HTTP 回环 IP 根地址。接收服务只代理请求，不启动模型或转写进程；实时 PCM 预览不属于[手机客户端协议](../../../docs/modules/phone-client-protocol.md)范围。接收端行为和回归见[实现说明](ai-docs/implementation.md)。
