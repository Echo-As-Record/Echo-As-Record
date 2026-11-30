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
