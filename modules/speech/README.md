# G3 · 短录音转写实验

**独立处理器，不是已有实例上的服务。** `demo.speech.main` 0.3.0 提供 `demo.speech` 2.0，反向调用 `ear.task_context` 1.0。首次登记按账号默认关闭，校验和解码是转写的内部步骤，不单独登记。转写从本次获准的原始数据重新解码，不复用其他处理器的授权、不读取可编辑的分段记录、没有声纹比对或环境音识别。模块身份、输入范围和 `demo.speech.v1` 记录格式不变。

## 独立装配与审批

本目录是独立的 Python 3.14 工程。只需要 [Tenon SDK](pyproject.toml) 及[锁文件](uv.lock)，不导入 Ear、不依赖 Core 的 Python 环境。以下示例从**受信源码目录**执行，输出目录必须不存在。`BIN` 是已核准的受限 FFmpeg/FFprobe 目录，`PEER` 是可信本地识别入口，均为绝对路径。构建会检查入口摘要并运行解码器的协议自检，不会启动识别进程。`--fixture` 仅用于明确标记的合成测试替身，不得用于真实识别。

```sh
uv sync --locked --no-dev
uv run --no-sync python -B -m unittest -v test_package
uv run --no-sync python -B build_package.py build /private/source "$BIN" "$PEER"
uv run --no-sync python -B build_package.py check /private/source
```

[构建工具](build_package.py)输出未签发私有证明的包，包含运行入口、SDK 与许可证、模块实现、清单和固定配置。它依赖装配时的本地解释器及包外受信入口。请保护路径和配置，禁止将输出提交到仓库。管理员须核对来源、程序及自检结果并独立记录批准的指纹。夹具或短驻留构建会同步设置真实显示名和最小上下文字段。

在管理员独立的 Core 环境运行 `app_deploy.py stage-processor /private/source /private/staged`。随后回到**受信模块源码**运行 `uv run --no-sync python -B build_package.py check /private/staged --staged`，核对名称及输出的 64 位指纹与原审批一致。自检只读文件和外部程序摘要，不执行被检查包；切勿把待检查包本身当作检查程序。Core 与 Tenon 使用同一份暂存成品。新安装、旧版切换和回退见[登记说明](../../docs/development/task-context.md#内置处理器切换)。

## 本地回归

按[宿主说明](../../docs/development/tenon.md#复现)准备环境。使用 [构建脚本](tools/build_decoder.py) 在 Linux x86-64 或 ARM64 上构建仅开放 `fd`、`pipe` 协议的 FFmpeg/FFprobe。需要 GCC、Make、binutils 和可执行的 `/var/tmp`。另备支持 AAC-LC 编码的完整 FFmpeg，仅用于合成测试材料。用非 root 账号在 Ear Server 根目录执行；测试不接受真实录音、现有账号、数据库地址或模型入口。

```sh
uv sync --locked
uv run --locked python -m tests.integration.server
python3 -IB modules/speech/tools/build_decoder.py --output /absolute/path/to/decoder
uv run --locked python -m tests.integration.audio --decoder-bin /absolute/path/to/decoder/bin --encoder /absolute/path/to/test/ffmpeg
uv run --locked python -m tests.integration.speech --tenon /absolute/path/to/tenon --decoder-bin /absolute/path/to/decoder/bin
```

[联调驱动](../../tests/integration/speech.py)使用真实 Tenon、临时 PostgreSQL、受限 FFmpeg、合成 WAV 和标记为 `synthetic-protocol-only` 的独立子进程。检查默认关闭、无补扫、两窗一批、跨账号隔离、第二窗失败无部分记录、主动重试和同请求重放、用户修订和过期修订、全零 PCM、过长输入、撤权回收及重启回读。另见[协议断言](../../tests/test_speech.py)。替身不说明推理质量，不能拿测试包上线。

[解码器回归](../../tests/integration/audio.py)独立验证单音轨 AAC-LC M4A/MP4 和 PCM16 WAV 的解码、重采样、时间边界与错误输入，不接入宿主或写入分段记录。两条联调命令均可传 `--quick`，分别跳过 30 分钟 AAC 解码或跨 60 秒租期验证，不能代替完整验收。

## 数据与时间

1. [Core](../../src/ear_core/processing/context.py) 使用持久任务、一次性窗口和有界续租。[转写模块](tenon_speech.py) 只处理 `type=audio`、`format=null`、`audio/wav` 或 `audio/mp4`，要求有有效结束时间。完整输入最多 128 MiB 且不超过实例限额；声明时长超过 60.2 秒直接拒绝，归一化后须为 1–60 秒，绝不截取前缀。只有手机或桌面采集（`device_capture=true`）的 MP4 允许 200 毫秒时差，其他情况为 1 毫秒；模块不接收具体设备身份。解码器的长音频回归不代表转写支持长录音。
2. 模块通过 `accept` 交换票据和交付证明，从 1 MiB 顺序窗口接收原件，调用 `verify` 核对实际字节数和摘要后才能[解码](audio_decoder.py)为 16 kHz 单声道 PCM16。解码前、进入识别前、交付每个窗口前均调用 `check` 复核任务。模块核对实际帧数、时差和窗口顺序，最多两窗、每窗 30 秒，临时保留的 PCM 合计最多 1,920,000 字节。`voiced` 在内部只表示 PCM **不是全零**，不是语音活动检测。全零窗跳过模型；非全零窗必须有非空完整结果，返回空或 partial 时整批失败。模型可能漏词、漏句或误判边界，协议完整不保证内容正确。
3. [识别对端](speech_peer.py) 由管理员提供可信的独立可执行入口。默认每次尝试独立启动进程，两窗共享当次加载，结束时必须退出。下文的显式短驻留模式另设批次结束确认，不能跨账号复用。启动和每窗各限 60 秒，正常退出 8 秒。模块对读取、解码阶段设 45 秒停滞上限，模型阶段为 75 秒；只有读取原件窗口、核对摘要、获准开始识别和有序窗口准入才算新进展，心跳和例行轮询不延长时限。执行中仍复核许可与租约，失效时终止本地子进程；已获准交付的字节不能撤回。
4. [记录契约](speech_contract.py) 按原件 16 kHz 帧坐标换算开始和结束 UTC 时间。`data.window` 从零开始，`first_frame` 含、`after_frame` 不含，`speaker` 只在同一批次的**同一窗口内**有意义；不同窗口的 `S01` 不能用来认定同一个人。允许真实重叠发言，拒绝逆序、重复边界及同说话人重复条目。`model` 是模型实施标记，不是生产者模块版本。转写为 `type=speech`、`format=demo.speech.v1`、`evidence=inferred`，用户修改后按现行协议标为 `user_stated`。
5. 最多 100 条、候选 JSON 合计 256 KiB，每条正文最多 16,384 字符且不超过 64 KiB。模块逐窗校验，提交前按原件时钟和模型重建整批候选并核对窗口覆盖。Core 按清单和任务授权复核，将来源与全部记录在一个事务中提交。缺窗、部分回复、超限、批次确认前对端异常退出都不能发布前面已成功的片段。不自动补扫、不自动重放、不静默切换模型。

## 单次识别子进程契约

仅受信任的本地标准流适配。启动仅传可执行路径，工作目录为 Tenon 实例私有运行目录，清空环境、关闭额外 FD、丢弃诊断输出。入口必须运行单进程或以 `exec` 替换自身，不得遗留子进程、访问网络、持久化 PCM 或自选原件。工具摘要在装配、启动和调用前核对。部署者负责模型、传递依赖、身份、算力、文件和网络隔离；这不是恶意代码沙箱。不能把拥有凭据的脚本当作普通处理器分发。

- 先输出一行 UTF-8 JSON，含 `ready=true` 和已登记的 `model`。每次请求是一行 `index`、`frames` 的 JSON，紧随恰好 `2 × frames` 字节单声道有符号小端 PCM16，采样率 16 kHz。`index` 是实际发给识别进程的请求序号，跳过全零窗不占号。没有用户名、文件名、绝对时间、数据库凭据或用户令牌。
- 每次回复一行 JSON，`index` 必须对应，`status=complete` 且 `segments` 为非空数组。每项严格含 `first_frame`、`after_frame`（相对此窗）、`speaker` 和 `text`。可有模型计时等顶层诊断，不进入记录。单行上限 256 KiB。客户端关闭输入后不得有额外输出且须正常退出。
- [MOSS 入口参考](moss_worker.py) 在**独立、已核对来源的受限环境**里复用了 [昇腾引擎](https://github.com/Echo-As-Record/Echo-As-Record/blob/26563fb584af16a3d98e507a71804cced6a80e8c/modules/preprocessing/recording/runtime/ascend_engine.py#L219-L257) 和 [MOSS 生成与解析](https://github.com/Echo-As-Record/Echo-As-Record/blob/26563fb584af16a3d98e507a71804cced6a80e8c/modules/preprocessing/recording/runtime/recognize.py#L350-L395)，不调用会同时准备声纹模型的旧组合入口。它不是可直接在普通开发机运行的通用命令。需要匹配版本的 `ascend` 限权启动器、`platform_support`（旧版 `ascend_worker` 的包选择函数）、固定快照与匹配的宿主环境；不得替换线上脚本。未随仓库交付模型、受限启动器或硬件权限。

## 可选的同授权短驻留（本地候选）

默认一批一进程。仅在已单独审查入口、模型、隔离和资源策略的测试环境，可在**装配时**追加 `--resident`，不会因用户请求或环境变量开启。新模式需要新交付和人工登记；不覆盖原安装，不继承其他模块开关。[登记检查](delivery.py)和模块启动时核对成品；[执行证明](delivery.py)绑定管理员批准的整包指纹，其中包含入口文件摘要、模式、模型标记、代码和配置。通用上下文只接收派生后的证明，不传识别参数。每批重验入口。错配时不降级到其他模式、模型或机器。

- [Core](../../src/ear_core/processing/context.py) 在 `accept` 核对当前任务和执行证明后，按[清单](package.toml)静态请求向处理器发放进程内可比较的 `scope`。只有短驻留模式会收到它；它由 Core 本次运行、领取账号、授权修订、安装、交付、Tenon 绑定和实例共同决定，不充当读取权限。每个任务仍重新核验来源、逐窗授权和原子提交。模型进程既收不到 `scope`，也不知道账号、原件名、绝对时间或 Bearer。
- [SpeechSlot](speech_peer.py) 只保留一个受锁保护的进程，串行使用。新分区在交付 PCM 前必须先回收旧进程。成功后空闲最多 30 秒、每进程最多 16 批、每批至多两窗；没有批次间全局池或持久化队列。执行中撤权仍由 Core 复核、任务监控取消；空闲时没有任务可回调，不做授权轮询，权重可能保留至超时，但撤权再启用后新修订不会复用旧进程。
- 对端须先声明 `protocol=resident-v1`。每个非全零窗的原始头部和回复多一个本批随机 `batch`（32 位小写十六进制），实际送入引擎的 `index` 每批从零开始。单行请求头最多 128 字节。识别结果校验通过后另发 `finish`（批次值）、`count`（已交付窗数，允许全零批为零）和新随机 `seal`。收到只含匹配 `released`、`seal` 的一行后才可返回候选；结束确认不是入库回执。最后一批仍需确认 EOF 和正常退出。对端在确认后退出不撤销已收批次；下一批可以重新启动。启动失败、超时、部分输出、旧批次应答或结束确认异常会销毁进程，当前任务不重发。
- 参考 MOSS 入口把单窗推理放在独立栈帧，回复后释放 PCM、模型输出与片段的业务引用，不复用对话历史。**结束确认不证明硬件显存擦除**，也不能约束恶意程序。受限启动器仍需为每个进程提供干净工作目录、父进程死亡回收、权限和资源约束。硬件试验仅在临时隔离环境中运行，未启用线上服务。

[专项测试](../../tests/test_resident.py)在无模型环境验证帧边界、伪造/迟到响应、失效分区、超时、启动失败、额满和闲置回收。[联调](../../tests/integration/speech.py)依次运行单次和短驻留模式，以真实 Tenon 和两个独立合成账号核对进程号、授权、失败与停机；测试替身的启动次数只能证明控制路径，不能替代真实硬件时延、内存或语音质量验收。硬件对照另见下节。

## G3.3 中文合成语音硬件对照

2026-12-24，Linux ARM64、Ascend 910B3、CANN 9.0.0、PyTorch / torch_npu 2.10、MOSS-Transcribe-Diarize `e8681d68` BF16。使用 eSpeak NG 1.52.0 的 `cmn` 和 `cmn+f3` 两种合成声线。直接把同一组 16 kHz 单声道 PCM16 送入 [SpeechSlot](speech_peer.py)，通过受限启动器运行 [MOSS 入口](moss_worker.py)。授权回调和两个隔离标识由实验驱动提供，没有使用真实账号。硬件试验与上面的双账号 Tenon 联调是两项不同的验证。

| 样本 | 音频秒数 | 单次模式耗时（秒） | 短驻留耗时（秒） | 字符编辑距离 / 原稿字符数 |
|---|---:|---:|---:|---:|
| 日常安排 | 8.6 | 30.684 | 24.776（冷） | 0 / 24 |
| 交替发言 | 30.0 | 38.868 | 9.134（热） | 0 / 67 |
| 数学、数字和英文缩写 | 38.3 | 38.859 | 9.311（热） | 19 / 98 |
| 重叠说话和跨窗 | 39.0 | 39.908 | 10.029（热） | 9 / 92 |
| 合计 | 115.9 | 148.319 | 53.250 | 28 / 281 |

**计时范围。** 从调用识别槽到拿到完整候选，包含本次发生的加载、窗口推理、校验和结束确认；单次模式还等待正常退出。不含上传、解码、数据库提交或后续空闲时间。短驻留按表中每份输入的首次调用相加，取同一进程第 1、2、3、5 批；第 4 批是重复的日常样本。合计用时少 64.1%，不是模型计算本身加速。连续四次热调用（第 2–5 批，同一组输入）共 30.647 秒，约 3.78 倍实时。共享卡、固定顺序、小样本，不是生产延迟或吞吐保证。

**识别质量。** 13 批成功，按输入分组，重复推理的文字、标点、说话人标签和帧边界一致。原稿按发言起点、结果按输出顺序拼接，做 NFKC、小写和仅保留字母数字（含汉字）的规范化，逐样本求编辑距离。日常与交替发言规范化后吻合，但有数学同音误判、英文缩写误识别；重叠发言漏掉整句插话，跨窗末句虽未丢字却分成两条记录。`complete` 不能证明内容无遗漏。误差包含合成器影响，不能推断真人普通话准确率或跨窗身份。

**进程边界。** 同一进程连续处理 7 批；切换模拟隔离标识时先回收再启动。另有 1 批主动取消，无候选且未重发；后续不同任务冷启动成功。空闲约 30 秒后进程退出，框架峰值分配 / 预留约 1,890 / 2,140 MiB；整卡占用在退出后延迟回落至试验前水平。不能据此推断长期负载能力或显存已安全擦除。未测长录音转写、真实移动端或生产服务。

## 开发装配边界

只有单独批准并已核对可信本地识别入口时才可在独立实例使用。主仓库 `tenon_packages.py --speech BIN PEER`（可附加 `--speech-resident`）仅是过渡的联合构建入口，会调用受信源码中的模块构建工具并暂存；输出不能再次暂存，仍须核对 `--expected-fingerprint`。Core 不执行语音包的自检程序。切换时不跨账号、模式或模型继承权限，旧 `0.2.0` 安装沿用原证明；`0.1.0` 需显式 `upgrade-builtin`。重新导出并审阅 `requirements`，核对双向服务许可。安装、登记、用户开关不是全局事务。未授权外发、自动补扫与跨原件内容复用均不支持。
