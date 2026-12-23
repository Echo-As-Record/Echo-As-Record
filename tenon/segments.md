# G2 · 本机音频解码、分段与回读

**开发验证，尚未部署。** `demo.segments.main` 是独立处理器。只生成一条结构化分段索引；不识别说话人、不做转写或模型调用。G1 的 `demo.audio.main` 保持原来的校验职责。二者各用一个安装身份、账号开关、服务绑定和调度槽；不必先装或启用 G1。即使已经同意原件校验，也必须单独启用解码。处理器只处理本人启用后首次收到的匹配原件或本人显式指定的来源。

## 从合成输入复现

需要 Linux、非 root 账号、可执行的私有临时目录、Python 3.14、uv、Docker `postgres:17-alpine`、[Tenon M9](https://github.com/Echo-As-Record/tenon-host/commit/73e655823b8fc178b4cf33254bab43d500bbdc90) Release。G2 使用两套不同职责的工具：

1. **运行时**：复用 [Ear 既有受限构建脚本](https://github.com/Echo-As-Record/Echo-As-Record/blob/26563fb584af16a3d98e507a71804cced6a80e8c/modules/preprocessing/recording/runtime/build_decoder.py)。对照该固定提交取脚本和[构建说明](https://github.com/Echo-As-Record/Echo-As-Record/blob/26563fb584af16a3d98e507a71804cced6a80e8c/modules/preprocessing/recording/runtime/decoder.md)；在构建机上指定新的绝对输出目录运行 `python3 build_decoder.py --output /path/to/new-bundle`。脚本校验上游 FFmpeg 7.1.6 和 musl 1.2.6 源码、静态链接和协议清单；已备好对应归档时可加 `--sources /path/to/archives`。保留整套源码和许可证。模块仅依赖其中的 `bin/ffmpeg` 和 `bin/ffprobe`；不能直接换成开放文件、HTTP 等协议的系统版本。
2. **仅测试**：另备可信的、能编码 AAC-LC 的完整 FFmpeg（验收使用 7.1.6）。只用于把本程序合成的 PCM WAV 编为 M4A，不随处理模块装配。编码器和受限解码器不要混用。

在 Server 根目录运行：

```sh
uv sync --locked
uv run --locked python integration.py
uv run --locked python segments_integration.py --tenon /path/to/target/release/tenon \
  --decoder-bin /path/to/new-bundle/bin --encoder /path/to/test-only/ffmpeg \
  --output /path/to/new-synthetic-layout.json
```

[实进程驱动](../segments_integration.py)不接受用户文件、账号、远端 URL 或已有数据库。默认包含 30 分钟合成 AAC，`--quick` 仅跳过该项。`--output` 可省略，指定时只新建未存在的文件，保存宿主重启后经 HTTP 读到的 60.25 秒样本记录。测试库、模块目录和临时音频用后清理。普通 `unittest` 不运行实际解码工具；[聚焦回归](../test_segments.py) 中的替身只验证错误路径、预算和进程回收，不能当作 AAC 验收。

## 输入和时间契约

- 按 [Phone 上传契约](https://github.com/Echo-As-Record/EarRecorder/blob/24e833106ef04d67e3190e0716ed5b273fe81c81/app/lib/history.dart#L391-L420) 匹配 `type=audio`、`format=null`、`media_type=audio/mp4` 或 `audio/wav`。不按后缀判断。已匹配不等于可解码；空原件、无结束时间、格式不符或解码失败均不影响已保存的原始数据和基础记录。
- 支持普通非碎片化、单音轨 AAC-LC 的 M4A/MP4，或小端 16 位整数 PCM RIFF/WAV；输入为 16–48 kHz 单声道或双声道。不是所有手机容器布局都已覆盖。拒绝多音轨、额外媒体、截断和未解释的时间轴缺口。完整输入上限为实例上限与 128 MiB 中的较小值，呈现时长 1 秒至 31 分钟。
- [容器核对](../audio_container.py) 按 AAC 包的位置和长度覆盖唯一 mdat，检查 PTS、采样时钟、首包延迟和末包填充；Apple 延迟特例要求相符的 gapless 标签。不能根据客户端声明随意裁剪或补静音。WAV 检查 RIFF 全长、唯一格式段、采样率、块对齐和数据区长度。
- [解码器](../audio_decoder.py) 产生 16 kHz、单声道、带符号 16 位小端 PCM。以原件 `started_at` 为原点，从绝对帧偏移一次换算到微秒，半微秒取最近偶数。采用解码后呈现帧数计算记录结束时间，**不修改采集字段**。`phone`/`desktop` 的 `audio/mp4` 允许结束时间相差至多 200 ms，其余至多 1 ms。这一开发期容差用于吸收采集与编码偏差，不证明真机兼容。
- [分段规则](../audio_layout.py) 为连续、无重叠的 `[first_frame, after_frame)`，最大 30 秒。末段不足 1 秒时，只从前一段借够所需帧。例如 60.25 秒共有 964,000 帧，范围依次为 `[0,480000)`、`[480000,948000)`、`[948000,964000)`。不丢尾、不复制，不把固定窗称为语音句子。
- 一次成功产生一条 `audio_layout`、`computed`、`format=demo.audio_layout.v1` 的记录。结构化 `data` 只含 `frames`、`sample_rate_hz`、`channels`、`encoding`、`segment_count` 和 `segments`，其中每段含帧起止及绝对 UTC 时间。按 [任务查询](../API-Standard.md#处理任务) 的 `processing_id` 回读。用户后续编辑仍是 `user_stated`，记录可独立删除，不是授权票据或下一次识别的可信输入。

## 执行和资源边界

1. [独立模块](../tenon_segments.py) 复用 [G1](streams.md) 的 1 MiB 顺序窗口，但使用不同的 `demo.audio_segments`、`ear.decode_input` 1.0。读取后先以 `decode(handle, size, sha256)` 让 Core 核对完整接收和当前资格。只准入一次，不给用户 Bearer、数据库、原件路径或预期摘要。`check` 不续期也不延长进度；`heartbeat` 仍按约 20 秒独立续租。
2. 压缩输入和归一化 PCM 各使用运行实例私有目录内一个匿名临时文件，解码器仅拿到打开到偏移 0 的只读输入 FD。单次最多约 128 MiB 输入加 57 MiB PCM 和文件系统开销；不把原件或完整 PCM 装入 RPC。探测结果最多 16 MiB、90,000 个包；解码输出还受音轨实际帧数约束。只有整段输出、时间及退出状态均通过后才逐窗向本地 `Segment` 回调交付 PCM，单窗最多 960,000 字节。当前回调不推理、不发布。
3. 工具在装配与模块启动时核验绝对路径、文件摘要、权限及仅 `fd`/`pipe` 的协议清单。路径须由管理员保护并在运行期间保持不可替换。解码子进程不继承调用方环境、额外描述符或标准错误输出；[启动器](../audio_child.py) 限制每个子进程地址空间 512 MiB、CPU 25 秒、FD 32，关闭 core dump 和普通文件写入。探测和解码共享 35 秒墙钟预算；该预算不保证能打断内核 I/O 卡死。子进程留在 Tenon 模块的进程组内，超时或取消先终止并回收，再释放输入。没有对整个系统的资源保留，也不是安全沙箱。
4. 解码期间约每秒向 Core 检查资格；RPC 调度或超时可能增加延迟。撤权不能追回已交付的字节。Core [按声明重新计算分段](../processing_stream.py)，核对摘要、时间、格式、数量、每一个边界和最终授权；它不重复解码，不验证恶意模块是否真的做过计算。失效、超时、异常不产生部分记录。两条音频路径可以并发，取消其中一条不会停用另一条。

## 离线装配（仅独立开发实例）

Core 0.3.0，存储仍为 v4，HTTP 仍为 `dev0-1`。以下假定已安装这个版本的 Core、在同一开发库完成初始化并停服，已核对无旧写者和成套备份。`$PKGS` 是不存在的输出目录，`$BIN` 是受限工具绝对目录。不要对已登记的 G1 包执行覆盖登记，旧的校验授权不自动扩展。

```sh
uv run --locked python tenon_packages.py "$PKGS" --segments "$BIN"
tenon --root "$RUNTIME" inspect "$PKGS/segments"
tenon --root "$RUNTIME" install "$PKGS/segments" --approve
uv run --locked python app_deploy.py register-segments "$PKGS/segments" --config "$CONFIG" --approve
tenon --root "$RUNTIME" grant ear.core.main provide ear.decode_input
tenon --root "$RUNTIME" grant demo.segments.main consume ear.decode_input
tenon --root "$RUNTIME" grant demo.segments.main provide demo.audio_segments
tenon --root "$RUNTIME" grant ear.core.main consume demo.audio_segments
tenon --root "$RUNTIME" enable ear.core.main
tenon --root "$RUNTIME" enable demo.segments.main
tenon --root "$RUNTIME" status
```

[登记工具](../app_deploy.py) 在同一事务登记模块及不可覆盖的格式；有冲突则整体拒绝。交付包包含本机路径和私有证明，禁止提交或公开。Tenon 安装、Ear 登记与授权并非一笔事务，均需手动核对。G2 不引入识别模型，不允许外发。G3 的模型授权、长推理进度、未知执行状态、模型输入与窗口结果上限、目标机器性能和发布隔离须另验。
