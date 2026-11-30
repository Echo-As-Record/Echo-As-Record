---
audience: ai
doc-type: reference
based-on: 重构基线 10f8d0d 的 ear_ingest、预处理 RecordingIntake 及接收端测试；docs/proposals/phone-recorder-extraction.md §3.5；docs/modules/phone-client-protocol.md；旧 Brain / Ear 兼容取证见固定提交
---

# Ingest 实现与兼容依据

[模块 README](../README.md)提供配置、操作与故障边界；[手机客户端协议与固定测试向量](../../../../docs/modules/phone-client-protocol.md)负责互操作细节和待定项。本页描述接收端代码，不改变客户端协议，不把合成测试当作在线服务、真机或识别验收。

## 代码导航

| 文件 | 职责 |
|---|---|
| `src/ear_ingest/record.py` | multipart 字段解析、安全路径组件、旧 phone 文件命名 |
| `src/ear_ingest/store.py` | 实例锁、查找重传、分块复制、原子替换、旧附件清理 |
| `src/ear_ingest/delivery.py` | SQLite 记录未完成发布、单条投递、退避与旧 Ear 的受理回执 |
| `src/ear_ingest/app.py` | 鉴权、两个上传路由、health、可选定向投递 worker 与旧 reconcile 通知 |
| `src/ear_ingest/native.py`、`limited.py` | HTTP 设备／启用时间门控；共享队列接入、时间和标识转换、原生 multipart 上限与结束边界检查 |
| `src/ear_ingest/pairing.py`、`relay.py` | 设备配对与密钥；鉴权后的原生录音请求先限制设备及字节数，验证加密结束帧后转发 |
| `src/ear_ingest/octopus_finalized.py` | 可信 stdin 单条封口事件，限制设备、时间、大小及摘要；不接受路径或目录扫描 |
| `src/ear_ingest/octopus_bridge.py` | [专用封口导出](../octopus-bridge.md)单次生产器；复用 OctopusInboxChannel 的路径固定与重查，不沿用旧 timestamp 加 offset 的时间解释；校验后交给 finalized 或输出 wire frame |
| `src/ear_ingest/transcription.py` | 可选的本机转写代理；以接收端令牌访问回环上游，不在 ingest 中运行模型 |
| `src/ear_ingest/__main__.py` | `serve`、`pair`、`relay`、`octopus-finalized` 与 `octopus-bridge` 命令入口 |

## 旧 inbox 与定向投递

- 重传查找只扫描当前设备下 `group_id` 匹配的会话目录。POSIX 文件锁在 worker thread 内执行，不阻塞 ASGI 事件循环；跨进程共用同一实例锁，不同设备可并发。上传请求取消时仍等复制线程结束，避免表单退出提前关文件。
- 配置了定向投递时，`publications` 先保存发布计划（两次 rename 和旧路径清理）。完成发布后，同一 SQLite 事务登记 job 并移除计划。启动只修复未完成计划，不遍历旧 inbox 导入历史；纯落盘模式靠同条重传清理中断的替换。
- `jobs` 为每条 record 保留最新 revision，与附件字节、record 内容和目标路径绑定。发送进程由 flock 选出，回包须与 revision 匹配；每次 accepted 追加 `receipts`，按 `seq` 读取可定位 capture。受理不等于 ASR 或预处理已完成。SQL、重试和暂停条件见[旧 Ear 通知与兼容差异](../README.md#旧-ear-通知与兼容差异)。
- 原生模式不写旧 inbox、不用旧投递数据库，也不向旧 Ear 发送通知；接收回执只确认预处理的共享队列或归档。数据和时序规则见[预处理接收实现](../../../preprocessing/adapters/ai-docs/recording-intake.md)。

## 只读证据

与旧 Brain 和旧 Ear 的源码对照见[固定提交中的兼容取证](https://github.com/Echo-As-Record/Echo-As-Record/blob/ba36543dfb7c24551b6c591c9acc6287be0871db/services/ingest/ai-docs/implementation.md#只读证据)。可用来诊断下面这些兼容点，不代表任何外部服务仍运行同一版本：

- 保存的 `record` 保留 `files[].stored_name`，不伪造 Octopus 下载 URL；旧 Ear 可从 record 同目录定位附件。音频、Context 按同会话、时间和段号关联，保留 `context_*.jsonl.gz`、`imu_*.jsonl.gz` 原名可匹配旧侧车命名；任意改名不保证旧侧识别。
- 兼容模式的目录按本机时间命名；旧 Ear 用 `timestamp` 加偏移计算起止，capture 还取决于 instance、record ID 与 checksum。相同记录重传保留 ID，替换内容可能产生新 capture，不承诺改写下游旧结果。这不是存储的核心 UTC 与不可变版本规则。
- 会话级 `phoneNotes` 的 index 和两偏移全 0 是唯一正时长例外。不据此假定旧 Ear 能消费 Notes；具体客户端差异仍见[手机协议](../../../../docs/modules/phone-client-protocol.md#8-已知不一致--待定)。
- 旧 reconcile 只面向部署者核实可直连的地址；旧路由未强制鉴权不等于任一外层代理免鉴权。可持续重试并受暂停控制的接入用定向事件，不用兼容 reconcile 代替。

## 验证

在仓库根目录可按需运行：

```sh
uv run pytest modules/core/ingest/tests -q
uv run ruff check modules/core/ingest
uv run ruff format --check modules/core/ingest
uv run pyright -p modules/core/ingest
uv run python tools/check_docs.py --base origin/dev
```

根 `pyproject.toml` 的 pyright 与 pytest 已包含 ingest。仓库级提交检查见[根 README](../../../../README.md#本地开发与验证)。定向入口如下，不是本页的新测试结果：

| 用例 | 验证边界 |
|---|---|
| `test_ingest.py` | 合成 multipart／临时 inbox，认证与字段验证、路径和软链接拒绝、重传及并发、spool 与中断恢复、旧 Ear 最小解析及投递替身 |
| `test_protocol_vectors.py`、`test_relay.py` | 固定协议向量、配对／健康／加密回执、错误和重传；不代表公网路径或真机兼容均已验证 |
| `test_native_upload.py`、`test_octopus_bridge.py` | 合成音频／附件，设备与时间门控、原生队列、加密接入、可信封口、导出范围与路径固定、去重和 CLI 帧交接 |
| `test_transcription.py` | 鉴权、只允许 HTTP 回环源、PCM 请求限制与读回、上游故障；使用替身，不运行真实转写模型 |

## 定向投递回归

`test_ingest.py` 的投递用例覆盖 Context 先到及等音频受理后的唤醒、IMU／Notes 归档、进程重启继续投递、相同版本重传与内容替换，以及两次 rename 间中断、服务不可用、协议异常、暂停和拒绝。测试使用临时 inbox 和替身，不写生产 inbox。多文件不是断电事务，定向恢复不代替备份。

回环上传可按[临时 inbox 的 curl 验收](../README.md#临时-inbox-的-curl-验收)单独验证。接收和保存、真机后台网络、实际识别、Evidence 与预处理入库是不同验证边界；不能根据上传成功推断后续结果。跨模块口径见[验证边界](../../../../ai-docs/verification.md)。
