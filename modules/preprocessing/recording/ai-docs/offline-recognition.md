---
audience: ai
doc-type: reference
based-on: 11771ed 的窗口化代码、固定旧 Ear eef64ce 的本地 provider、2026-11-27 的隔离合成语音验收
---

# 原生录音：离线识别验收与排查

## 已验证路径

输入为 FFmpeg Flite 合成的重复英文短句。Linux 上的实际 `FFmpegDecoder` 读取 AAC/M4A，经 `ffprobe` 检查并用 `fd:` 解码，得到 112000 帧、16 kHz、单声道 PCM16LE。规范 WAV 的 SHA-256 为 `5442738629b3a578d4645d51b8c7ebd049c91803d6fbade6737f7fd7120bbf52`。将这份非静音 WAV 作为 Mac 独立 worker 的标准输入，经进程退出码和 JSON 检查后，把真实回执给 Linux 的 `_result` 和 `ingest_native`；再次解码并逐字节核对是同一份 PCM。复验时由 Linux `RecognitionProcess` 启动一次性、无监听的私有文件交接程序；核对它收到的 WAV 哈希，再返回同次 Mac 真模型运行的完整 JSON，实际经过进程传输、解码、协议校验和内存写入。私有 SSH 只负责测试文件交接，模型进程没有网络。本次分工是 Linux 运行 `RecognitionProcess` / `FFmpegDecoder`、Mac 运行模型；单机端到端验收仍待完成。

| 项 | 隔离验收值 |
| --- | --- |
| 基础源码 | `eef64ce933fc06e9a5e441a546cb2265f1394ef7` 的 `ear/` Git archive |
| MOSS | 缓存快照 `e8681d68e7042738ffca8ac8212bc8fcb1131ab8`，MOSS 辅助包来自已缓存 0.1.0 wheel |
| ECAPA | 缓存快照 `0f99f2d0ebe89ac095bcc5903c4dd8f72b367286` |
| PaNNs | 缓存 `Cnn14_DecisionLevelMax.pth` 和 527 类标签 CSV |
| Mac 运行时 | arm64 Python 3.12.13、torch/torchaudio 2.11.0、transformers 5.14.1、speechbrain 1.1.0、panns-inference 0.1.1 |
| 实测 | CPU 2 个 intra-op 线程、1 个 inter-op 线程，MOSS FP32；带阶段探针 109.8 秒，无诊断钩子复验 127.1 秒、抽样峰值 RSS 约 2.32 GiB；两次结果 JSON 的 SHA-256 完全相同 |
| 结果 | 1 个有时间戳的真实转写段、1 个局部说话人和 1 个有限且 L2 归一化的 192 维 ECAPA 向量；PaNNs 执行完成，输出 0 个事件；4 条记录经标准校验进入同一个 `MemoryStorage` 批次 |

合成英文样本的转写仍有错字。中文、重叠语音、真实录音、长录音吞吐及 PaNNs 正类召回须用对应样本另行验证。30 分钟跨窗测试使用了替代进程，同长度的真实模型验收仍待完成。

## 启动设置和约束

独立打包受信任的旧源码、Python/依赖与精确模型资产，保留逐文件哈希、依赖锁和脚本哈希；模型 profile 应随资产、数值精度、解码器或关键设置变化。OS sandbox 先启用，再用隔离 Python `-I -B` 启动 [worker](../../../../tools/ear_legacy_recognition_worker.py)。确认允许读取包、禁止访问包外测试哨兵，并实际验证无回环或外部网络访问、包不可写、仅私有 scratch 可写。模型进程不继承生产环境变量，不访问真实录音、旧 Ear HTTP、存储服务或凭据。在 Mac 的验证包上，应用沙箱限制文件读取、擦除环境和网络；外部 watchdog 限制墙钟并按 RSS 抽样终止进程。Mac 验证器为独立测试工具。Linux 上须设置网络命名空间、只读资产规则和内核级资源上限，再用 `--offline-isolated` 声明隔离就绪。

```text
<isolated-python> -I -B tools/ear_legacy_recognition_worker.py \
  --offline-isolated --device cpu --cpu-threads 2 --moss-cpu-fp32 \
  --model-profile <exact-bundle-profile> --source <pinned-source-export> \
  --moss <moss-snapshot> --ecapa <ecapa-snapshot> \
  --panns-checkpoint <checkpoint> --panns-labels <labels> \
  --started-at <UTC-start> --ended-at <UTC-end>
```

只有退出码 0 且完整通过 JSON、时标、引用校验才消费结果；验收使用非静音音轨。CPU 配置用 CLI 传入，外部 shell 的线程环境会被 worker 擦掉。FP32 仅影响 MOSS，增加内存占用，属可选配置；复验用独立算力。复验只开一个请求，正常调度，外部 235 秒硬截止（worker 自身 240 秒；Linux 传输 245 秒），Mac watchdog 在 RSS 抽样超过 4700000 KiB 时终止。另一次 nice +10 的无诊断运行到 170 秒被看门狗终止；127 秒是单次实测。Scratch 必须包含 Hugging Face 动态代码目录、TorchInductor、Numba、Matplotlib；Torch 2.11 的 TorchInductor 在导入时会查默认缓存目录，Mac 沙箱不能查询用户目录时会抛 `getpwuid` 的 `KeyError`。在现有沙箱策略下显式指定私有 cache 解决该导入错误。首次运行的动态模块准备和 JIT 也使用私有缓存。

## 超时的证据

原尝试 95 秒和 180 秒均以 124 退出；第二次日志只定位到已完成 bridge 初始化；算子级定位仍需采样。调整线程/绑定后的 Linux BF16 探针约 2.6 秒进入 ASR、约 7.7 秒完成 MOSS 加载；到 220 秒有界终止仍未返回结果，scope 统计约 208 CPU 秒、787 MiB 内存峰值。已核实该 KVM 客体未暴露 AVX/AVX2/硬件 BF16；观测范围为客户机公开的指令特性。Mac 上 BF16 的栈采样定位到 Whisper encoder 的 SDPA prefill；本次合成样本在 FP32 下完成。调整线程、时限或进程生命周期后，须以完整识别结果重新验证。现场 P104-100 正有负载，未占用它；Mac Metal 未作为本次验收的独立 GPU 使用。

## 持久 worker（建议，未实现/未采纳）

先用短样本分别测冷启动、加载、prefill、解码、ECAPA 和 PaNNs；再测同包热跑、内存峰值和连续窗口。若冷启动占比高，考虑在同一个受限进程中缓存只读模型供后续窗口复用。用有长度上限的继承管道，不监听网络；单请求在途、有界队列。保留现有 PCM/UTC 校验、每窗独立说话人作用域、完整覆盖与全录音原子发布。每个请求用独立 scratch 和 artifact 引用；不跨请求缓存音频、转写或声纹。超时由父进程停止并回收整个进程组，无部分输出就无写入；内存增长或固定最大任务数触发进程轮换。验收至少覆盖两次同输入冷/热一致性、超时后新进程不串数据、异常退出无残留，以及短/长样本阶段耗时。若主要成本是 Whisper prefill 或解码，优先评估独立算力和数值精度。
