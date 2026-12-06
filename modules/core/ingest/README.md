---
audience: human
doc-type: reference
---

# 核心收件：手机上传与兼容传输

接收手机 multipart 上传。默认保存到旧 Ear 的 Brain inbox，可按单条事件通知旧 Ear 转写和处理上下文；也可显式切换到预处理的原生录音队列。识别、业务入库和 Octopus 服务发现由各自的服务负责。

`ingest` 管配对、直连、中继和旧版上传协议。版本化上传的字节交给[源材料收件](../materials/README.md)，由它持久保存、发回执并按路由分派给预处理模块。

[手机录音链路设计](../../../docs/proposals/phone-recorder-extraction.md)说明职责。旧布局支持覆盖重传和本机时间目录；存储使用只追加与 UTC 契约。

跨平台实现请先读[手机客户端协议与固定测试向量](../../../docs/modules/phone-client-protocol.md)；其中单列当前 iOS 与接收端的不一致和待定项。

[版本化源材料入口](../../../docs/modules/phone-client-protocol.md#11-独立源材料上传服务端可选)可选启用，配对客户端可分别提交录音与 GPS，在通用材料队列取得独立回执。以下说明 multipart、配对、设备回执和 Context 的兼容路径。

## 启动

在仓库根执行；部署环境须显式注入变量，凭据保存在 Git 忽略的私有 `deploy/.env`：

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
| `EAR_INGEST_NATIVE_PHONE_DEVICE_ID` | 原生 HTTP 唯一允许的设备 ID，大小写无关。必须是操作者拥有且已核验使用 EarRecorder 会话时钟的设备 |
| `EAR_INGEST_NATIVE_PHONE_AFTER` | 原生 HTTP 的固定启用时刻，使用带已知偏移的时间（建议 UTC `Z`）。以**实际段起点**为准，从该时刻起接收，不补旧段 |
| `EAR_INGEST_NATIVE_MAX_BYTES` | 原生上传的请求正文上限（含 multipart 开销），默认 134217728 字节，允许 1–536870912；预处理仍可按媒体类型施加更小的附件上限 |

公开的 `GET /health` 返回 `{"ok": true}`，用于探测接收进程存活。旧 Ear、磁盘空间和通知连接需分别检查。CLI 默认绑定 `127.0.0.1:8791`，可用 `--host`、`--port` 修改。文件锁采用 POSIX `flock`，支持本机 macOS/Linux；部署文件系统须支持该锁与原子 rename。

## 原生自动接入（可选）

默认使用旧模式。启用原生 HTTP 前，用可信渠道确认操作者持有的设备及 EarRecorder 版本，核对非首段上传的 `timestamp` 与独立记录的会话起点一致，并确认加上段偏移后得到实际段起点。Bearer 凭据用于鉴权，设备头用于选择准入设备；持有同一凭据的程序可填写该头。为该已核验的客户端单独发放并隔离上传凭据，满足两项条件后才启用原生 HTTP。升级或更换采集端后重新核验。

为同一接收地址处理上传的所有进程（普通、配对、加密中继）配置相同的 `EAR_INGEST_NATIVE_ROOT` 和两个 PHONE 变量，同时去掉两种旧通知 URL；缺失、无效或混用的配置拒绝启动。以首次启用时的固定时刻为准，跨重启与重试保持该时刻。缺省 ROOT 时使用旧模式，即使已设 PHONE 变量。路径及其父级需符合预处理原生队列的安全要求，现有父目录须为实际路径，队列为运行用户所有的私有目录（参见[预处理录音接收实现](../../preprocessing/recording/ai-docs/recording-intake.md)）。原生模式仅向共享 intake 交接新受理记录；`EAR_INGEST_INBOX_ROOT`、旧 Ear 和旧交付数据库仅用于兼容模式。

- 原生模式沿用接收地址、两条上传路由、Bearer 鉴权、配对、`/health` HMAC 和加密中继协议；HTTPS 回退仍需把同一请求转给该接收端。原生上传先鉴权，再比较当前请求唯一的 `X-Device-Id`，非配置设备在读取 multipart 正文前返回 403。中继在鉴权并解出录音请求的元数据后执行同一设备限制，再读取剩余正文并检查正文与帧开销；验证结束帧后才转入接收端。外层设备不符（403）或超限（413）只返回错误。这里的长度、设备范围限制专用于原生上传。
- `timestamp` 必须是 `YYYY-MM-DDTHH:MM:SS[.小数]Z` 或带明确 `±HH:MM` 的会话起点。先规整到 UTC，再加相对毫秒。以计算出的段起点与固定启用时刻比较：早于启用即返回 400，不入队、不归档、无持久确认，即使段结束晚于启用；会话较早但段起点达到启用时刻的段可以接收。同一设备（统一小写）、组、段号和类型构成稳定键。不从客户端的 `source`、`X-User-Id`、文件名、设备名前缀、路由或中继 ticket 推断时间基准。
- `richVoice` 必须是预处理支持的音频，原生队列只对音频安排识别。`phoneContext` 到达后独立归档，GPS 和手机状态另行提取。接收端将 `phoneIMU`、`phoneNotes` 分别交给预处理的 `imu`、`notes` 归档类型；**所用 `RecordingIntake` 必须支持相应类型才会成功**。不支持的类型和坏文件直接返回非 2xx。
- 仅在共享 intake 确认持久化后返回 `{"ok":true,"record_id":"…","path":"…"}`。原生 `record_id` 是 intake ID，`path` 是实际队列目录的绝对诊断路径。重试相同内容可得到原回执；共享 intake 判定冲突返回 409，原受理记录保留。识别、入库和下游可用性各自检查。

这一步是**同主机、同一受信任本地持久卷**的自动交接：ingest 生产，预处理消费，二者须由部署者明确配成看到同一队列。跨主机生产交接须另行配置服务间鉴权、加密 store-and-forward、可靠重试和持久确认。

容量：为共享 spool 使用专用、有配额的持久卷并监控剩余空间。HTTP multipart 的大附件和加密中继的解密正文使用进程的临时目录；启动原生进程前，将 `TMPDIR` 指向预先创建的服务私有、有限额且容量足够的目录。按并发分别规划请求字节上限、multipart 暂存空间和 spool 卷容量；中继再多一份解密正文。

### Octopus 手机上传和独立落地

- **Octopus iOS 使用旧模式或下述 finalized 入口。** 已核对的 Octopus iOS `6786977` 在部分分段上传段起始的绝对时间，也可能回退到会话起点（见[原生接入时的兼容记录](https://github.com/Echo-As-Record/Echo-As-Record/blob/eb6d9c408819de4f8bec5dc566996a7fdc820f16/services/ingest/README.md#octopus-手机上传和独立落地)）；HTTP 字段无法可靠区分这两种情况，重复加偏移会移动记录时间。使用 finalized 前须独立核验原始段时间与真实封口；Manager、PC 发现和登录仍由 Octopus 管理。
- 对仍落在其它 Octopus 接收端的文件，`ear-ingest octopus-finalized` 提供一个**本机可信生产者**的单次入口。仅交给本机可信生产者调用：上游必须在真正封口后主动经 stdin 发送最终字节、原始段时间和事件时间。
- 额外显式配置 `EAR_INGEST_OCTOPUS_DEVICE_ID`（唯一允许设备，大小写无关）和 `EAR_INGEST_OCTOPUS_FINALIZED_AFTER`（固定启用时间，带时区）。这两个变量专用于可信封口事件，原生 HTTP 单独配置 PHONE 变量。输入为一行 UTF-8 JSON（含 LF 最多 8192 字节），后接该条附件的原始字节并立即 EOF。对象字段必须恰好如下，字段顺序任意：

  ```text
  event="record.finalized.v1", device, group_id, segment_index, type, media_type,
  started_at, ended_at, finalized_at, size, sha256
  ```

  起止时间为**绝对时间**；仅第 0 段会话 Notes 允许 `ended_at: null`。结束（点记录用起点）与可信封口时间均须达到启用时间；封口时间须落在截止当前的最近 24 小时内。`size` 为正整数字节数且受原生上限约束，`sha256` 为 64 位小写十六进制。独立校验长度和摘要后才入队；仅退出 0 且输出有效 JSON 表示持久确认。生产者负责保留附件、在允许窗口内重试并检查退出码和回执。HTTP 与 finalized 路径共用记录身份；同一来源选择一路上传并核准时间基准。

- `ear-ingest octopus-bridge` 可由操作者单次运行，从 Octopus 拥有的专用原始封口导出读取有界批次，校验后通过同一 finalized 入口入队；也可只输出一条已校验的 wire frame，交给异机接收端。启用须先由 Octopus 操作者配置可信封口钩子或专用导出，提供确切的物理段时间与封口事件。前置条件、导出格式和重试见 [Octopus 封口导出接入](octopus-bridge.md)。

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
- `X-User-Id` 可选，作为 record 的 `user_id` 元数据保存；上传使用 Bearer 鉴权。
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

同一 `(device, group_id, type, segmentIndex)` 保留首次 record id，重传替换文件和 record；附件名、偏移甚至会话 timestamp 改变时，也删除旧版本文件。按 device 用隐藏 `.ingest.lock` 串行，旧 Ear 的 glob 跳过该文件。先原子替换各附件，再原子替换 record，最后清理旧文件；原子性以单文件为单位，中断可能留下混合版本。定向投递模式记录尚未完成的替换计划，重启时先修复；单纯落盘模式依靠同条重传清理中断的替换。断电持久性须另行保障；inbox 及路径由可信服务独占管理。

## 旧 Ear 通知与兼容差异

配置 `EAR_INGEST_EVENT_URL` 后，接收端独立保存每个附件，再异步 POST 一条 `brain.record.received` 到指定的旧 Ear。两端须看到相同绝对路径的 inbox，通常都在 Mac 上。上传响应只确认文件和投递状态已保存。旧 Ear 暂停、离线或重启期间，手机仍可持续上传。接收端重启后继续待办，不扫描其他来源的记录，也不追发启用前就存在的文件。

| 类型 | 定向投递行为 |
|---|---|
| `richVoice` | 单独投递，受理后保存 capture ID 和可选 pipeline run ID。音频可先于任何附件受理 |
| `phoneContext` | 单独投递。若对应音频尚未受理，保留待办。相同 device、group、segmentIndex 的音频受理后立即唤醒重试，旧 Ear 负责验证实际匹配 |
| `phoneIMU` | 独立保存并标记 archived。旧 Ear 的音频扫描能识别部分同段 IMU sidecar，当前没有确认晚到 IMU 的单条补挂接口 |
| `phoneNotes` | 独立保存并标记 archived。旧 Ear 没有已确认的消费接口 |

状态保存在 `<inbox>/.ear-ingest/delivery.sqlite3`。查看队列和已受理事件可执行以下只读查询。每个消费者保存自己的 seq 游标；receipt 记录旧 Ear 受理，ASR 和适配器状态分别查询。

```sql
SELECT kind, state, reason, count(*) FROM jobs GROUP BY kind, state, reason;
SELECT seq, instance, record_id, kind, capture_id, pipeline_run_id, accepted_at
FROM receipts WHERE seq > 0 ORDER BY seq;
```

网络错误、无效响应及旧 Ear 的 `retry` 会退避 1 秒至 5 分钟，再次投递同一条。旧 Ear 明确返回 `rejected` 才终止该版本。相同内容的重传保留受理状态，修改后的 record 或附件会重新投递。远端接受与本地写回之间发生崩溃可导致重复调用，依赖旧 Ear 的 capture / Context 幂等规则。上传 token 不发给旧 Ear。切换独立部署时要同时选用该部署的 inbox 和队列。

历史部署可单独配置 `EAR_INGEST_NOTIFY_URL`。它在上传后后台 POST 一次全 inbox reconcile（5 秒超时），失败只记录日志。此旧接口可绕过自动摄取暂停开关；需要持久重试和暂停控制时使用 `EAR_INGEST_EVENT_URL`。两个变量均未设置时只写 inbox。

与 brain channel 的已知差异：

- 实现范围为上述手机 multipart 接口。
- 旧 Ear 通过 `files[].stored_name` 读取本地附件；`attachments` 默认是空列表。
- 首次 id 同样为 UUID4 hex；重传保留 id，且按四元组清理旧路径，比 brain 按文件名覆盖更严格。
- 对路径、meta、时间和重复字段严格拒绝；brain 对部分非法输入会宽容转换或回退。
- 四种类型都走 phone 布局。兼容基线的 Brain registry 对 `source=local` 的前三种走 phone；`phoneNotes` 由 ingest 额外接收并保存。旧 Ear 的 Notes 消费链待确认。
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

示例使用合成占位字节验证传输与落盘。公网、真机、可解码录音的识别与预处理入库需分别验证，见[验证边界](../../../ai-docs/verification.md)。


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

如需使用 HTTP 加密中继，可由运营方配置 FRP HTTP 入口。例如让 Mac 的 frpc 连接 `relay.example.org:7000`，以 `type = "http"` 注册分配给该 Mac 的子域，目标为 `127.0.0.1:18873`。先按实际分配的根地址设置 `EAR_INGEST_HTTP_RELAY`；再在同一 Mac 上使用相同的配对目录、接收目录及接收环境运行：

```sh
uv run ear-ingest relay --port 18873
# 在另一个终端生成五分钟有效的二维码
uv run ear-ingest pair --relay http://ear.example.org:8080
```

这种 FRP 配置只连接专用加密入口。手机与 Mac 以邀请中的随机秘密完成加密配对，再用每台手机的独立凭据派生请求、响应和回执密钥。每个请求使用随机标识，录音和 GPS 分块用 AES-256-GCM 加密；Mac 验证完整结束帧后提交给本地接口。手机校验与该请求绑定的回执后才将附件标为已上传。中继能看到设备标识、传输时间和大小。如需常驻，可为加密入口和配对服务分别配置用户 LaunchAgent（例如 `com.prts.ear-ingest-relay` 和 `com.prts.ear-paired-relay`）。不同 Mac 使用各自分配的子域名。

同一接收地址的直连（示例 8791）、配对（8792）与加密入口（18873）应使用相同接收配置。旧模式定向投递时，各进程使用同一个 `EAR_INGEST_EVENT_URL`，并让 `EAR_INGEST_INBOX_ROOT` 与旧 Ear 看到的绝对路径一致；原生模式改用同一私有队列和设备门控，旧通知 URL 留空。识别和预处理入库的结果见[适配器说明](../../preprocessing/recording/README.md)。

中继地址通过 `EAR_INGEST_RELAY_URL` 或 `pair --relay` 配置。HTTP 加密中继还须设置 `EAR_INGEST_HTTP_RELAY` 为完全相同的根地址；默认不允许 HTTP 中继。手机仅使用配对得到的地址。

### 实时转写

若宿主另行提供兼容的本机转写进程，可将 `EAR_TRANSCRIPTION_URL` 设为例如 `http://127.0.0.1:8793`，重启 ingest 后通过已鉴权的 `/api/v1/transcription/` 访问。仅接受带端口的 HTTP 回环 IP 根地址。接收服务将实时 PCM 预览请求代理给该进程；手机上传接口见[手机客户端协议](../../../docs/modules/phone-client-protocol.md)，代理行为和回归见[实现说明](ai-docs/implementation.md)。

## EarLink 传输（可选）

`ear-ingest-earlink` 是独立常驻的 **PC 角色**，由手机发起连接。不启动旧 HTTP 服务、不读取旧 inbox。
手机先发 M4A 和可选 `.jsonl.gz` 文件，再发桌面兼容的 `recording.import`；协议见
[手机客户端协议](../../../docs/modules/phone-client-protocol.md#12-earlink-录音传输)。

### 安装与平台

只为 ingest 安装 extra，普通 `uv sync --locked` 不引入 iroh：

```sh
# Git 凭据须有私有 Echo-As-Record/EarLink 仓库的只读权限。
# 交互式部署机可先 gh auth login，再 gh auth setup-git；无人值守机配置 Git credential helper。
# 不把 token 放进 URL、命令行、配置样本或 Git。
uv sync --locked --package ear-ingest --extra earlink
uv run --no-sync ear-ingest-earlink --help
```

extra 的直接 Git 依赖固定为 EarLink `2ebfac12b6b193386735c97dd2373595a72259fb` 的
`examples/pc`，与手机一致，`uv.lock` 同时固定 `iroh==1.2.0`。2026-12-04 核对 PyPI：
该版本有 `iroh-1.2.0-py3-none-manylinux_2_28_aarch64.whl`（约 6.95 MB），支持 Python 3.12、
Linux aarch64、glibc ≥ 2.28；Kunpeng 无需源码编译。该 wheel 不适用于 musl/Alpine。
本服务只允许 POSIX，使用原子文件操作、SQLite 和 flock；部署持久卷必须支持这些语义。

### 配置与启动

每个 EndpointId 必须同时满足 **iroh 已认证、SDK 已配对、操作者已登记**。
配置文件为服务用户所有、0600 的 JSON，键是手机的 64 位小写十六进制 EndpointId；
手机传来的名字、文件名、账户字段均不用于授权。以下全是占位值：

```json
{
  "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": {
    "account": "test-account",
    "device": "test-phone",
    "root": "/srv/ear-test/account-a/recording",
    "after": "2026-12-04T00:00:00Z"
  }
}
```

`root` 是该账户的原生 RecordingIntake 队列，必须与该账户 worker 使用同一个本机持久卷。
不同账户的 root 不得相同或嵌套；同一账户只用一个 root，设备 ID 在账户内唯一。
父目录须预先创建且为物理路径。账户是操作者绑定标签，不能替代下游 worker 的账户凭据配置。
`after` 是固定启用时刻，不随重启更新。段起点早于它即拒绝，即使段结束在启用后。
`started_at_ms` 已是 UTC 绝对时间，直接转换，绝不再加段偏移。

```sh
umask 077
mkdir -p /srv/ear-test/link /srv/ear-test/account-a
chmod 700 /srv/ear-test/link
chmod 600 /srv/ear-test/devices.json
uv run --no-sync ear-ingest-earlink --state-dir /srv/ear-test/link serve \
  --devices /srv/ear-test/devices.json --name 'EAR Server (vps-hw test)'
```

默认中继 `https://relay.mythlink.cn:30000`，地址发现 UDP 端口沿用 SDK 默认 7842；
`serve --relay URL --relay-quic-port PORT` 可覆盖。`--bind 127.0.0.1:0` 可用于隔离本机测试。
生产中继的设备审批是独立步骤，配对成功不证明中继已放行。此次实现和测试未连接该公网中继。

状态目录 0700、密钥 `device.key` 0600，仅允许所属用户访问；身份与信任列表持久保留。
state-dir 使用短的绝对物理路径（含 `/control.sock` 不超过 100 字节），不要放在共享目录。
一个 profile 只运行一个服务；`serve` 持有 `service.lock`，SDK 另有身份锁。
所有管理命令只连该服务的 0600 Unix socket `control.sock`，**不创建第二个 SDK 实例**。
服务不在线时命令失败。SIGTERM/SIGINT 停止接收并等待在途持久写入完成后退出。
映射可以为空对象 `{}`：服务照常启动、生成身份和邀请，但拒绝所有配对与导入，便于先取得服务器 EndpointId 去申请中继审批。配置只在启动时读取；登记新设备须停止该测试服务、修改私有配置、再启动。不要修改已有
账户/设备/队列/启用时间绑定来迁移数据；迁移需要单独核验历史回执。

### 邀请、配对和管理

下面各命令前缀相同：`uv run --no-sync ear-ingest-earlink --state-dir /srv/ear-test/link`。

| 子命令 | 行为 |
|---|---|
| `serve --devices /绝对路径/devices.json` | 常驻收件，邀请名称必须包含 `Server` |
| `invite` | 输出有效 120 秒的 `earlink-pair:` 文本及终端二维码 |
| `pairing list` | 列出待审批请求号、已认证 EndpointId 和显示名 |
| `pairing approve <request>` | 操作者核对 EndpointId 后明确批准；再用 peers 确认配对完成 |
| `pairing reject <request>` | 明确拒绝；不批准或超时也拒绝，绝不自动批准 |
| `peers` | 已配对设备、连接状态和 SDK 可观察到的 direct/relay 路径 |
| `remove <EndpointId>` | 禁止新导入、等待已准入的持久写入完成、撤销配对并断开连接；不删除历史材料 |
| `status` | endpoint id、中继在线状态（`online` / `not_online`，3 秒内观察同一 SDK 实例，不申请审批）、对端状态、在途导入数、最近 20 条导入及持久原生回执 |

先登记手机 EndpointId，再 invite，手机粘贴或扫码，操作者在另一个终端批准。
未登记手机的配对请求直接拒绝；即使 SDK 曾配对，移出配置后也不能写文件或导入。
邀请仅在终端展示，包含短期凭据，不要进入公开日志。

### 回执、幂等与容量

当前选择获准的 **`native.accept` 回退**：材料收件已有 `recording_audio` / `gps_points` 分派，
但没有既有 Context 分派和归档路径。为保留 Context 原始字节和现有处理边界，不新增材料种类。
音频入原生队列、Context 独立归档；两份都取得持久原生回执，并持久登记导入日志，才返回
`{id, imported:true}`。文件流确认和内存中的任务均不算导入成功。回执不保证识别、业务入库，
也不保证 GPS/手机状态已提取：**现有原生路径仅归档 Context，尚不自动提取这两类记录**。
与版本化 HTTPS 的材料 ID/收件队列不相同；不要同时开启同一录音的多条正式写入路径。

渠道身份来自已配对 EndpointId 的服务端登记，不读客户端自报的渠道。原生队列使用
`phone:<设备 ID 小写>`；同账户两台手机上传相同字节仍产生各自的作业，
同一手机经 EarLink 与原生上传同一段时则可复用回执（须匹配段键、内容和时间）。

同账户设备、同 id 的完整请求及附件摘要固定；更改元数据、字节或 Context 有无均冲突，
不能覆盖。身份映射使用设备 ID、group 为 EarLink 录音 id、index=0，通过现有
`phone_source_id` 生成稳定键。SDK 文件 ID 自带文件名和摘要绑定，import 再检查签名、长度与 SHA-256。
相同重试（包括重启、回执丢失）返回同一应用回执和相同原生 record_id。

两份附件不是跨数据库原子提交：若音频已接手、Context 收件失败，返回 `storage_error`，
保留已接手材料和完整请求的持久绑定；重试补齐 Context，不允许改成无 Context。
启动只清理 EarLink `staging/.pending-*` 临时副本，保留导入日志、SDK 文件/断点及原生材料。
不自动扫历史重导；由手机保留原件并重试。不要手动删除 `imports.sqlite3` 或原生数据库。

传输上限：M4A 256 MiB，压缩 Context 32 MiB。原生 Context 还检查完整 gzip/JSONL：
解压总量 16 MiB、单行 256 KiB、非空对象行；非法负载不确认成功。其他原生入口的压缩上限仍为 16 MiB。
最多同时导入 4 台设备，每台一个；相同在途请求共享回执，不同请求忙时返回 `busy`，断线不取消已开始的持久写入。
为 state-dir 和原生队列配置磁盘配额并监控容量；接收文件和原生材料各保留一份，导入期间另有临时副本。
首版没有自动保留期清理，不得把清理接收暂存当作删除已确认的原生材料。
