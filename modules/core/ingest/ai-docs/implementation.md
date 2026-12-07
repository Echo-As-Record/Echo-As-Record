---
audience: ai
doc-type: reference
based-on: 重构基线 10f8d0d 的 ear_ingest、预处理 RecordingIntake 及接收端测试；docs/proposals/phone-recorder-extraction.md §3.5；docs/modules/phone-client-protocol.md；旧 Brain / Ear 兼容取证见固定提交
---

# Ingest 实现与兼容依据

[模块 README](../README.md)提供配置、操作与故障边界；[手机客户端协议与固定测试向量](../../../../docs/modules/phone-client-protocol.md)定义互操作细节和待定项。

## 代码导航

| 文件 | 职责 |
|---|---|
| `src/ear_ingest/record.py` | multipart 字段解析、安全路径组件、旧 phone 文件命名 |
| `src/ear_ingest/store.py` | 实例锁、查找重传、分块复制、原子替换、旧附件清理 |
| `src/ear_ingest/delivery.py` | SQLite 记录未完成发布、单条投递、退避与旧 Ear 的受理回执 |
| `src/ear_ingest/app.py` | 鉴权、两个上传路由、health、可选定向投递 worker 与旧 reconcile 通知 |
| `src/ear_ingest/native.py`、`limited.py` | HTTP 设备／启用时间门控；共享队列接入、时间和标识转换、原生 multipart 上限与结束边界检查 |
| `src/ear_ingest/pairing.py`、`relay.py` | 设备配对与密钥；鉴权后的原生录音请求先限制设备及字节数，验证加密结束帧后转发 |
| `src/ear_ingest/octopus_finalized.py` | 从可信生产者的 stdin 接收单条封口事件及完整附件字节，校验设备、时间、大小与摘要 |
| `src/ear_ingest/octopus_bridge.py` | [专用封口导出](../octopus-bridge.md)单次生产器；复用 OctopusInboxChannel 的路径固定与重查，使用已核实的绝对段时间，校验后交给 finalized 或输出 wire frame |
| `src/ear_ingest/transcription.py` | 可选的本机转写代理；以接收端令牌访问回环上游，由上游运行模型 |
| `src/ear_ingest/__main__.py` | `serve`、`pair`、`relay`、`octopus-finalized` 与 `octopus-bridge` 命令入口 |

## 旧 inbox 与定向投递

- 重传查找只扫描当前设备下 `group_id` 匹配的会话目录。POSIX 文件锁在 worker thread 内执行，不阻塞 ASGI 事件循环；跨进程共用同一实例锁，不同设备可并发。上传请求取消时仍等复制线程结束，避免表单退出提前关文件。
- 配置了定向投递时，`publications` 先保存发布计划（两次 rename 和旧路径清理）。完成发布后，同一 SQLite 事务登记 job 并移除计划。启动只修复未完成计划，不遍历旧 inbox 导入历史；纯落盘模式靠同条重传清理中断的替换。
- `jobs` 为每条 record 保留最新 revision，与附件字节、record 内容和目标路径绑定。发送进程由 flock 选出，回包须与 revision 匹配；每次 accepted 追加 `receipts`，按 `seq` 读取可定位 capture。ASR 和预处理各自报告完成。SQL、重试和暂停条件见[旧 Ear 通知与兼容差异](../README.md#旧-ear-通知与兼容差异)。
- 原生模式将数据交给预处理的共享队列或归档，并返回其持久回执。数据和时序规则见[预处理接收实现](../../../preprocessing/recording/ai-docs/recording-intake.md)。

## 只读证据

[固定提交中的兼容取证](https://github.com/Echo-As-Record/Echo-As-Record/blob/ba36543dfb7c24551b6c591c9acc6287be0871db/services/ingest/ai-docs/implementation.md#只读证据)与旧 Brain 和旧 Ear 源码对照得到下列兼容点。复用这些证据前先核对目标实例版本：

- `record` 保留 `files[].stored_name`，供旧 Ear 从 record 同目录定位附件。音频和 Context 按同会话、时间和段号关联；保留 `context_*.jsonl.gz`、`imu_*.jsonl.gz` 原名以匹配旧侧车命名。
- 兼容模式的目录按本机时间命名；旧 Ear 用 `timestamp` 加偏移计算起止，capture 还取决于 instance、record ID 与 checksum。相同记录重传保留 ID；替换内容可能产生新 capture，下游旧结果须另行核对。存储核心使用 UTC 和不可变版本。
- 会话级 `phoneNotes` 的 index 和两偏移全 0 是唯一正时长例外。旧 Ear 的 Notes 消费链待确认；客户端差异见[手机协议](../../../../docs/modules/phone-client-protocol.md#8-已知不一致--待定)。
- 旧 reconcile 仅用于部署者核实可直连的地址，若经代理须按代理鉴权规则访问。需要持久重试和暂停控制时使用定向事件。

## 验证

在仓库根目录可按需运行：

```sh
uv run pytest modules/core/ingest/tests -q
uv run ruff check modules/core/ingest
uv run ruff format --check modules/core/ingest
uv run pyright -p modules/core/ingest
uv run python tools/check_docs.py --base origin/dev
```

根 `pyproject.toml` 的 pyright 与 pytest 已包含 ingest。仓库级提交检查见[根 README](../../../../README.md#本地开发与验证)。定向测试入口：

| 用例 | 验证边界 |
|---|---|
| `test_ingest.py` | 合成 multipart／临时 inbox，认证与字段验证、路径和软链接拒绝、重传及并发、spool 与中断恢复、旧 Ear 最小解析及投递替身 |
| `test_protocol_vectors.py`、`test_relay.py` | 固定协议向量、配对／健康／加密回执、错误和重传；公网和真机兼容需分别验证 |
| `test_native_upload.py`、`test_octopus_bridge.py` | 合成音频／附件，设备与时间门控、原生队列、加密接入、可信封口、导出范围与路径固定、去重和 CLI 帧交接 |
| `test_transcription.py` | 以替身上游覆盖鉴权、HTTP 回环源限制、PCM 请求限制与读回、上游故障 |

## 定向投递回归

`test_ingest.py` 的投递用例覆盖 Context 先到及等音频受理后的唤醒、IMU／Notes 归档、进程重启继续投递、相同版本重传与内容替换，以及两次 rename 间中断、服务不可用、协议异常、暂停和拒绝。测试使用临时 inbox 和替身。多文件发布在断电时可能只完成一部分；运维须为 inbox 单独建立备份与恢复流程。

回环上传可按[临时 inbox 的 curl 验收](../README.md#临时-inbox-的-curl-验收)验证接收和保存。真机后台网络、实际识别、Evidence 与预处理入库各自验证，见[验证边界](../../../../ai-docs/verification.md)。

## EarLink 收件实现

依据：负责人 2026-12-04 授权的 PC 角色收件任务；SDK 固定提交
`2ebfac12b6b193386735c97dd2373595a72259fb`；EAR-Desktop
`5725935ad1a6a9f288d0d872293ef21f5519e17c` 的 `tools/earlink/recording_imports.py`。
只借用请求/附件校验逻辑，来源写在模块 docstring；没有修改两个外部仓库。

- `earlink.py` 的 `Endpoint` 拥有单个 SDK 生命周期、配对审批、身份配置、命令 socket 和并发任务。
  `Files` 在 SDK 创建目录前校验已配对/已登记身份、扩展名和长度。固定 SDK 尚无公开 inbox 策略钩子，
  与桌面端一样使用 `_inbox` 扩展点；升级 SDK 必须复跑真实传输测试。
- `earlink_imports.py` 的 `Imports` 拥有应用幂等日志。`imports.sqlite3` 使用 SQLite
  `synchronous=EXTRA`；主键 `(account, device, id)`，完整请求、EndpointId、目标队列和附件 frame
  先持久绑定，之后才调用 native.accept。两份返回后保存原始回执。中间失败保留绑定，重试只追加缺失收件。
- staging 是传输层临时副本，不承担最终收件责任。启动仅清理 `.pending-*`，不回滚或清理
  已交给 RecordingIntake 的附件。SDK received 目录保留文件和部分传输，以支持重试。
- 应用回复只含 `{id, imported}` / `{id, imported:false, error}`；详细 record_id 留在私有运维 status。
  原生冲突映射 `conflict`，本地 IO/数据库/持久化失败映射 `storage_error`，坏负载 `invalid_recording`，
  缺文件 `missing_files`，未授权/撤销 `device_removed`，并发容量 `busy`。
- 手机控制流断开/过期时 shield 导入任务；服务保留任务所有权直至线程完成。移除设备先禁止新任务，
  等待已准入的事务结束后撤销 SDK 信任。完成移除后没有在途导入；已受理材料不会删除。
- 账户绑定是静态受信配置，每户隔离 spool，由部署者把相应 worker/Storage 凭据绑定到同一户。
  不使用客户端账户信息。时间是 UTC epoch + 整数毫秒，避免 float 精度和重复偏移。
- 规范术语沿用 `Endpoint`、`Device`、`Imports`、`Inbox`、`Receipt`；EarLink 是 ingest 传输，
  没有建立新的采集/预处理层，也没有需删除的旧同义模块。
- 映射允许为空对象：服务启动并持有身份，但 `approve` 与导入都按「未登记」拒绝，用于先拿到 EndpointId 申请中继审批（vps-hw 部署补丁合入，2026-12-06）。
- `status` 的 `relay` 字段在 3 秒内等待同一 SDK 实例的 `_running_endpoint().online()`。固定 SDK 没有公开的在线查询，这里与 `_inbox` 一样依赖内部扩展点，升级 SDK 时要复核；它只观察，不发起审批或第二个身份。
- `RecordingIntake` 增加有界可选构造参数 `context_max_bytes`（默认 16 MiB，最大 32 MiB），
  仅 EarLink 使用 32 MiB。解压防膨胀上限和其他入口不变；职责仍是 Context 归档。

### EarLink 本机复跑

安装所有工作区包和测试工具：`uv sync --locked --all-packages --extra earlink`。
测试命令使用 `--no-sync` 防止默认同步移除可选 SDK。普通安装会跳过需要 extra 的两个测试文件。
单元测试：`uv run --no-sync pytest modules/core/ingest/tests/test_earlink.py -q`。

从固定 SDK 获取 `configure-relay.sh`，只在一次性测试容器运行。Colima 未共享宿主 `/tmp` 时，
用 `docker cp`，避免 bind mount 把不存在的 VM 路径创建成目录。示例名称仅用于独立测试实例：

```sh
docker create --name ear-ingest-earlink-test -p 127.0.0.1::3340 \
  -e EARLINK_RELAY_TLS_MODE=none -e EARLINK_RELAY_TCP_PORT=3340 \
  -e EARLINK_RELAY_BIND_IP=0.0.0.0 -e EARLINK_RELAY_ACCESS_MODE=everyone \
  --entrypoint /bin/sh n0computer/iroh-relay:v1.5.0 /configure-relay.sh
docker cp /绝对路径/固定SDK/configure-relay.sh ear-ingest-earlink-test:/configure-relay.sh
docker start ear-ingest-earlink-test
docker port ear-ingest-earlink-test 3340
# 将上一行的动态端口填入；必须是 127.0.0.1 的 HTTP 地址。
EAR_TEST_EARLINK_RELAY=http://127.0.0.1:PORT uv run --no-sync pytest \
  modules/core/ingest/tests/test_earlink_e2e.py -q -s
docker rm -f ear-ingest-earlink-test
```

测试需要 ffmpeg（只用 lavfi 合成静音），不读取麦克风或真实录音。模拟手机使用固定 SDK/iroh
发起 pair/data ALPN，初次地址仅含本机 relay，不给直连地址；后续 iroh 可自行升级路径。
通过真实 Unix socket 明确批准测试手机，验证 SDK 文件确认前后原生队列尚不存在，import 后
音频 queued、Context archived，摘要一致；断线重试、SIGKILL 后恢复身份/配对/相同回执、冲突、
双进程 profile 锁和 remove 均独立断言。测试不证明纯中继全程传输、真机后台、生产部署或识别。

### 2026-12-04 验证记录

工作区基于 `origin/dev` 的 `a383a37d9416faea871420f3e199dcd4e7872e80`。没有沙箱受阻。
全部输入为合成数据；没有接触 vps-hw、生产进程/数据或公网 EarLink 中继。

| 检查 | 结果与边界 |
|---|---|
| 默认 Linux aarch64 / Python 3.12.16 安装 `uv sync --locked` | 通过；确认未安装 earlink/iroh，普通包无新增运行依赖 |
| Linux README Ruff / format / Pyright | 全仓通过，550 个 Python 文件格式通过，类型错误 0 |
| Linux 默认全仓 `uv run pytest -q` | 5635 passed、955 skipped、29 subtests passed；未打开 PostgreSQL/NATS/生产形状集成门控，可选 EarLink 测试另跑 |
| Linux extra 安装 | 固定提交 SDK 及 `iroh==1.2.0` aarch64 wheel 安装、导入成功；临时容器用已授权读取的相同 Git commit 本地镜像，不复制凭据 |
| Linux extra：ingest + 原生收件 | 235 passed，包含 29 项 EarLink 单元用例、真实本机中继端到端和 55 项既有原生收件回归 |
| macOS / Python 3.12.13 | 新单元测试 29 passed；真实中继端到端通过；既有原生收件 55 passed |
| Mac 默认全仓 Pyright / pytest | 不能作为通过：既有 Linux 专用 API 导致 28 项类型错误；pytest 收集因 `ValueError: invalid audio decoder configuration` 中断。上面的 Linux 检查实际执行了全仓测试 |
| 文档、差异、依赖锁 | `tools/check_docs.py --base origin/dev`、`git diff --check`、uv 0.12.20 `lock --check` 通过；reviewed 字段未改 |

端到端还验证终端 invite 文本/二维码、第二进程抢 profile 失败、已配对身份在 SIGKILL 后恢复、
原生附件摘要与持久回执不变，以及断线后重新发文件和新命令 ID 的重试。Linux 使用独立容器网络
中的回环 HTTP 中继，Mac 使用单独映射到 127.0.0.1 的中继；没有改生产网络配置。
早期 Colima `/tmp` bind mount 不可用，改用 docker cp 后完成同一个中继验证；没有用替身冒充通过。

未验证：Kunpeng 实机部署、生产中继审批、真实手机与后台、识别/业务入库；Context 自动提取仍是
既有缺口，不在此传输实现中补写预处理逻辑。文件暂存保留期清理也未新增。

本次文件：`src/ear_ingest/earlink.py`、`earlink_imports.py`；
`tests/test_earlink.py`、`test_earlink_e2e.py`；本包 `pyproject.toml`、根 `uv.lock`；
`modules/preprocessing/recording/src/ear_adapter/recording_intake.py`；
本模块 README/本页、`docs/modules/phone-client-protocol.md`、
`modules/preprocessing/recording/ai-docs/recording-intake.md`、`ai-docs/status.md`。
