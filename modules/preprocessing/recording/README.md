---
audience: human
doc-type: reference
based-on: 录音、位置与 LibreChat 预处理源码、ingest 兼容接线、部署脚本与测试；设计 v1.2 §3、渠道扩展设计、手机客户端协议与 GPS 逆地理编码设计
---

# 录音预处理

录音模块处理音频、转写、环境音、局部说话人、声纹与人物归属。原生识别直接从音频生成时序记录，不读取外部 Evidence 服务。

| 路径 | 代码与入口 |
|---|---|
| 原生收件及识别 | [`ear_adapter`](src/ear_adapter/recording_worker.py)、[录音 worker](ai-docs/recording-preprocess.md)。手机材料由[核心收件](../../core/materials/README.md)分派。 |
| 人物归属 | [`ear_recording_attribution`](src/ear_recording_attribution/voice_matching.py)负责声纹验证、评分、匹配和未命名人物规划。分域写者由[录音归属服务](src/ear_recording_attribution/service.py)维护人物、参考和 `person_attribution`，处理纠正与重判。 |
| Web | 本模块 `web/` 提供清单、上传和结果视图；[API 宿主](../../core/api/README.md#内置预处理视图)处理授权与路由。 |

## 原始录音接入（新版替代路径）

`OctopusInboxChannel.load()` 读取显式选定的 `richVoice` 清单，生成统一采集描述；`ingest_native()` 通过 `RecognitionProvider` 编排转写、局部说话人/声纹和环境声，共用现有音频结果转换和逐录音原子入库。输入渠道负责读取；新增目录或清单格式时实现同一渠道接口，由预处理负责写入。原生批次使用 `ear-native/0.1.0` 命名空间。

显式单条入口：`uv run python tools/ear_native_once.py --config /absolute/private.json`（Linux），默认只写入临时内存库；`--remote` 才使用专用适配器身份写入目标存储。配置字段与保护要求见脚本头部。当前解码范围为单音轨 M4A/MP4（AAC-LC 或 ALAC）及支持的 PCM WAV，归一化后只处理 **1–30 秒**，超限拒绝整段录音。原始音频引用仍指向源文件。处理进程离线桥接仓库之外固定版本的旧模型实现及权重（MOSS、ECAPA、PaNNs），输入来自所选音频文件。

长录音走下述 spool worker。单条 CLI 只处理显式选定的音频。启动器需可信模型资产、无网络、无凭据、私有临时盘和资源隔离，见[离线识别设置与隔离验证](ai-docs/offline-recognition.md)。单机长期运行和生产验收须另行验证。

### 独立转写与环境音

完整内置运行时为首次授权激活之后收到的录音分别安排转写（含使用转写分段的说话人处理）和环境音。录音引用先持久发布，转写和环境音可分别查到结果。两个任务各自保存进度、重试及发布回执；确认结果未知时只核对原回执。旧批次和外置识别器继续使用既有组合路径。

### 按渠道记录时间与去重

收件端将经核验的具体采集渠道绑定到任务。不同渠道即使上传相同字节、相同开始时间，也不能共用一个任务或录音记录。同一渠道中，已绑定源身份的重放始终返回原任务；当最新同内容音频任务处于在途、`blocked` 或 `succeeded` 时重复提交复用该任务，仅当最新音频任务已处于终态 `failed` 且使用新源身份（或无源身份）重新提交时，才追加新的待处理任务代次。录音区间从上传方提供的开始时间算起，以 worker 完整解码所得时长确定结束时间。声明的结束时间只作校验：设备渠道（`phone:`、`desktop:`）的 `audio/mp4` 暂允许与解码结果相差最多 200 ms，其余仍为 1 ms，超出则不发布；同一任务已经保存的两条结束时间声明在 UTC 归一化后须完全一致。

发布的五类时序记录都带 `collection_channel_id`、`preprocessor_id=recording`、实际 `preprocessor_version` 和纯文本 `display_text`。局部说话人标签不是已确认的人名。准确查询、音频引用和跨记录关联仍以结构化 payload 为准。

## 自足录音发行包

**使用者**：选择带本地识别的 CPU 或 CUDA 发行包，在应用管理中启用「录音预处理」。首次检查在后台进行，录音上传页显示准备、可用设备或不可用；检查完成后用一条新录音验证。无需另装模型、FFmpeg、Python、推理服务或填写内部路径。普通精简包没有模型时仍仅收件。CPU 包或没有 NVIDIA 设备时使用 CPU；CUDA 包用 GPU 执行 MOSS 仍要求系统驱动兼容、设备可访问，并允许非特权进程创建用户和网络命名空间（容器默认安全策略可能禁止）。每次 GPU 推理都在独占的空网络命名空间内启动，允许驱动绑定内部抽象 Unix 地址，不允许连接、接受连接或使用 IP 网络；隔离失败不会改在宿主网络上启动。无法加载时不提交假结果。CPU 构建目标为 Linux x86-64 和小端 ARM64（`aarch64`），CUDA 构建仅限 Linux x86-64。上述常规发行均要求 glibc（推理轮子要求至少 2.28，实际下限还取决于构建机与发行包 ABI）和支持 Landlock ABI ≥ 3、seccomp 的内核；模型文件和临时目录应位于本地文件系统。

**发行者**：在[原生构建](../../../deploy/portable/native/release.py)现有参数上添加 `--recording-runtime cpu` 或 `--recording-runtime cuda`；容器使用 `docker compose build --build-arg EAR_RECORDING_RUNTIME=cpu`（或 `cuda`，另需容器运行时提供 GPU）。不与 `--core-only` / `EAR_MODULES=core` 组合。只在联网构建阶段运行[装配器](runtime/build_runtime.py)，离线部署只需完整发行包或镜像。包含独立解释器、[静态解码器及对应源码](runtime/decoder.md)、[锁定权重和代码](runtime/assets.json)、按哈希锁定的私有 wheels、[授权说明](runtime/NOTICE.txt)和 Linux 隔离入口。分发前复核第三方许可，尤其是 CUDA 组件。构建时将 MOSS BF16 精确展开为 FP32，减少推理时的匿名内存分配；CPU 推理对语言解码器和输出层做 INT8 动态量化（ARM64 和 PyTorch 判定为基础指令集的 x86-64 使用 QNNPACK），声学编码器保留 FP32，CUDA 路径保持 FP32。关闭常驻时，转写完成后释放转写模型，再加载 ECAPA 和 PaNNs。不同数值路径在结果版本中区分；为权重、依赖和构建临时文件预留数 GB 磁盘。

ARM64 必须使用同架构的 Linux 构建机、CPython 3.12 和 GCC。录音装配器按构建机架构选择 [ARM64 CPU 依赖锁](runtime/cpu-aarch64.txt)或 [x86-64 CPU 依赖锁](runtime/cpu.txt)，共用[固定版本和轮子哈希](runtime/common.txt)与相同模型快照，不使用跨架构仿真。常规 ARM64 发行仅接受 CPU（另见下文显式选择的受限昇腾包），缺 QNNPACK 时转写预检失败，不能以无隔离进程代替。ARM64 沙箱仅接受原生 64 位系统调用，使用 `/lib/ld-linux-aarch64.so.1` 和对应的系统库路径。发布前须在目标架构运行[真实解码器验收](runtime/decoder.md#offline-acceptance)、`test_bundled_models.py` 和 `test_recording_preprocess.py`，再用完整发行包分别检查转写、环境音的离线加载和合成录音结果。依赖元数据、模拟模型和另一架构的测试不能代替 ARM64 实机验收。

**受限容器 CPU 发行（独立选择，非自动回退）**：Linux 5.15+ x86-64 或小端 ARM64、Landlock ABI ≥ 1、seccomp；仅在可信、一次性制包环境的原生命令中给[装配器](runtime/build_runtime.py)添加 `--restricted`，不得加 `--cuda`。要求已有同架构 `BUNDLE/rootfs`（加载器、系统运行库）、`BUNDLE/python` 及 Debian 工具链。普通发行继续要求 ABI ≥ 3，不探测降级。以下目录和身份为默认实例；[命名受限实例](../../../deploy/portable/native/README.md#同一容器中的命名实例)使用各自的通信目录、服务身份和任务范围，隔离入口在制包时固定相应任务范围。受限版另带构建机的 C++、OpenMP 和可用的数学向量库，发行时须检查许可及对应源码提供义务。

- 验签后将包安装到 root 控制的规范路径，祖先不可被其他用户写入，不能放在 `/tmp`。独立的 `BUNDLE/recording-jail` 仅含只读运行时、[固定入口](runtime/isolate.c)和空 `work` 目录；前者由 `BUNDLE/runtimes/recording_upload/jail.json` 校验，拒绝符号链接、特殊文件、多硬链接和组/其他可写内容。私有工作区父目录 `work` 必须为 root:root 0711，只有 root 可在其中创建任务目录。运行前保留专属 400000–499999 UID/GID，不与任何其他服务或账号共用。预建 `/run/ear-recording` 为 root:root 0755。服务身份 10001:10001 需能执行 `/bin/sh`、包内 Python 及 `isolated/` 代理。
- 由受信管理进程以 root 使用干净环境、正常标准流运行 `BUNDLE/python/bin/python3.12 -IBS BUNDLE/runtimes/recording_upload/broker.py`，需 CHOWN、DAC_OVERRIDE、SETUID、SETGID、SYS_CHROOT、KILL。每套 Ear 只运行一个录音代理，等待本实例的端点就绪后再启用录音（默认 `/run/ear-recording/broker.sock`，root:10001 0660）。SIGTERM 停止并回收，强制终止残留的端点或工作目录使重启失败；管理员必须先确认没有在途任务，再核实清理，不能在运行中替换程序树。
- [代理](runtime/proxy.py)通过 Unix `SOCK_SEQPACKET` 传输有限参数和字节。[broker](runtime/broker.py)只接收 `SO_PEERCRED` 身份 10001；不接受路径、FD 或通用命令。每个会话独占一套身份和 0700 临时目录；同一录音可流式提交多个窗口。最多四个并发请求，解码 65 秒、单次识别 300 秒、会话 7200 秒，超时、代理断开或终止时回收。解码器读取的是服务端重新创建的已封印、可寻址匿名输入。执行时先 chroot、清组、永久降权、禁止获取新权限，只保留标准流；ABI 1 限制执行路径，文件树和身份权限隔离写入，seccomp 仅允许线程而非进程，禁止网络。无宿主 `/proc`、设备目录或其他服务挂载。该隔离不提供容器级磁盘或内存总量配额。
- 受限版制包需要 `g++`。仅在隔离解释器导入 PyTorch 前加载[取种适配器](runtime/torch_entropy.cpp)，为锁定的 c10 CPU 函数提供 `getrandom(2)` 随机数，不提供 `/dev/urandom`、固定种子或通用文件拦截。取种失败即退出。ARM64 的 QNNPACK 还需解析 CPU 列表：制包器写入只描述两个推理线程的静态 `proc/cpuinfo` 和 `sys/devices/system/cpu/{possible,present}`，不复制宿主信息、不声明额外指令集。这三个普通文件和适配器都纳入只读清单；不要挂载宿主文件系统。升级 PyTorch 时须复核 c10 函数签名及其动态链接行为。
- [合成测试](tests/test_restricted_broker.py)默认只跑非特权部分；在一次性、无网络的 root 测试容器内设置 `EAR_TEST_RESTRICTED_BROKER=1` 可验证真实隔离（需可执行的 `/opt`、静态 GCC）。合成测试不等于真实模型验收，仍须在目标包分别验证两个阶段。

原生版可[独立安装录音预处理](../../../deploy/portable/native/README.md#单独安装录音预处理)。捆绑版安装带运行时的完整发行包即部署者允许使用包内运行时；显式站点授权文件优先（空名单也能禁用）。仍须全局允许、账号启用并验证独立发布身份。设备来源可用时才接入同账号收件箱。切点之前的录音不自动重放。首次执行前校验发行清单并离线试加载；普通包的不同账号共用只读模型文件，不共享音频、声纹、可写缓存或发布凭据。停用后不再领取新任务。普通包无需常驻推理服务。

### 只收件，暂不自动处理

在已接通系统参数的多用户 Web 中，管理员打开「设置 → 管理员 → 录音预处理 · 系统参数」，取消勾选「自动处理上传的录音」并点「保存参数」。这是系统级开关（`auto_process`，默认开启），影响所有已启用该模块的账号。保持全局允许、账号启用和所需处理器启用；不要用停用模块或关闭处理器代替暂停。普通账号不能单独切换此参数。

- **暂停期间**：便携完整版仍按原授权受理设备和网页录音。设备回执 `accepted` 表示已持久收件；分派到录音队列后为 `dispatched`，不代表已转写。待分派或仍被任务引用的原件不能删除。网页上传直接进入录音队列。暂停的是新任务的领取和推理，不是收件或分派，也不会中断已获准的任务。
- **恢复**：重新勾选并保存。在授权和运行环境仍有效时，继续处理首次激活切点后的待办。重复上传同一份设备材料沿用原回执，不另建任务；不会扫描历史原件补建任务，也不会重发结果未知的写入或重跑终态失败任务。
- **仅归档**：设备录音在提交时通过了收件授权，但没有可用处理器（例如两个阶段均未启用），可由[原件库](../../core/materials/README.md#原件管理)直接接手。此时 `dispatched` 表示已归档，**没有待办**；以后开启处理器也不会自动处理这批原件。没有合法路由的上传不会因此获得授权。旧手机 multipart 与独立 EarLink 原生回退仍使用[原协议和回执](../../core/ingest/README.md#回执幂等与容量)，不适用上述设备材料回执。

以下参数用于内置识别，不改变外置服务：

- **处理器启用**（`speech_enabled`、`ambient_enabled`，默认开启）：便携完整版在设备最终提交的授权检查时冻结接收阶段，网页在录音接手时冻结。停用不接新任务，不追补停用期间的录音。重新启用后可继续已有待办。两阶段共用一个 `audio_ref`，不要求先有转写才能运行环境音。
- **分阶段自动处理**（`speech_auto_process`、`ambient_auto_process`，默认开启）：关闭仍接任务，只暂停该阶段领取；总开关优先。旧组合任务需两阶段都允许运行。单阶段模型预检失败不会阻塞另一阶段。
- **单条录音内常驻模型**（`resident`，默认开启）：一次加载 MOSS、ECAPA、PaNNs。转写下一窗时可同时提取上一窗的声纹和环境音，最多两窗在途。普通包每条录音独享隔离进程和临时目录，任务结束即释放；内存紧张可关闭，改为逐窗加载、串行处理。
- **识别失败时的切分阈值**（`split_threshold`，默认 1 秒，可填 1～30 秒）：单窗识别不完整、推理失败或单窗超时时，时长仍达到阈值就按采样帧二分，两半分别重试。例如 1 秒的失败窗默认再试两个 0.5 秒窗，不补静音。更短且仍失败的区间标为缺口，不影响其他窗。成功片段按原时间线合并，分窗不推断跨窗身份；录音引用注明部分识别，上传结果页可展开缺口时间。全部窗口失败、解码或协议异常、整条超时或超出结果预算仍不发布。
- **按窗口时长调整生成上限**（`dynamic_tokens`，默认开启）：内置 MOSS 按实际采样数计算窗口秒数 `t`，最多生成 `min(单窗口上限, max(128, 64 + 向上取整(t × 每秒预算)))` 个新 token，不含提示词。关闭则使用固定的单窗口上限。
- **每秒音频增加的 token 数**（`tokens_per_second`，默认 32，整数 8～128）：首轮和切分窗口使用同一公式。默认 30 秒为 1024，1.875 秒为 128。模型可以提前结束，不要求生成满额。
- **单窗口生成上限**（`max_new_tokens`，默认 2048，整数 128～2048）：未正常结束的截断结果不作为转写或静音使用，仍按上述规则切分或标记缺口。过低可能增加切分次数。

### 昇腾常驻推理

按[原生昇腾制包与验收](../../../deploy/portable/native/README.md#昇腾单卡录音可选)准备环境。仅受限 ARM64 昇腾包在原录音授权的 `options` 中增加 `npu: true`，要求 `cuda: false`，清单摘要绑定运行时。MOSS 的默认加速偏好（兼容已有值 `cuda`）在这个包内选昇腾，也可显式选 `npu` 或 `cpu`。其他包不会探测昇腾；检查失败不会把 CPU 结果当作 NPU。环境音仍按 CPU 独立预检、执行与发布。已有外置 shim 不获得昇腾能力。

- [代理](runtime/broker.py)继续校验实例身份和参数，解码、显式 CPU 转写走原沙箱（解码仍维持最多四个并发匿名缓冲上限）。受信调度进程维护解耦的昇腾转写池（最多 6 对常驻进程，串行预热以校验真实空闲 HBM）与独立 CPU 环境音池（最多 4 对常驻进程，不加载 NPU 模型），按到达顺序将窗口请求多路分发至空闲槽位，环境音不再排队等待长转写；每次分配新的输入输出管道，客户端不能传入描述符。断连、超时或内部通道损坏仅隔离并重建对应在途槽位，不影响其余健康槽位，也不重放不确定结果。
- [昇腾进程](runtime/ascend.c)在永久降权后运行宿主解释器。它与 CPU 特征进程均不持有账号凭据。前者仅允许指定设备和私有临时区等必要写入，禁止新建网络连接、子进程和跨进程内存访问。后者在原 CPU 隔离根中运行，只接收有长度上限的 PCM 与固定特征操作。模型按阶段惰性加载；推理服务跨录音保留权重和私有运行库缓存，正常关闭后清理工作区。不保证设备内存物理清零或能防御受信模型代码本身失陷。
- [引擎](runtime/ascend_engine.py)优先通过 DCMI 查询目标卡的本地亲和 CPU 列表并为各昇腾槽位划分核心切片（不足或不可查询时回退至允许的 CPU 集合），使用 MOSS BF16 eager（关闭动态 JIT 编译）、ECAPA 和 PaNNs CPU FP32。受管昇腾分阶段任务默认以逐窗有界并发向常驻池提交窗口并按原始采样帧顺序组装结果与生成追踪；独立转写任务不会顺带执行环境音。转写版本为 `moss-e8681d68-bf16-v1-npu-cpu-cpu`，任务后缀为 `.g<系统修订>.a<账号修订>.npu-cpu-cpu`；录音发布与便携笔记消费均校验实际发行摘要和版本，数值结果不保证与 INT8 或 FP32 逐字相同。

## 受管模块入口

便携完整版新收设备录音只持久保存收件原件。录音任务绑定回执，`file_ref.path` 为逻辑引用 `materials/<回执>/content.<扩展名>`，不是本机文件路径或可公开访问的 URL。由宿主按户提供已验证字节，处理时在私有卷使用匿名临时文件，模型不直接访问收件库。旧任务、网页上传和外置识别器继续使用原文件流程。切换前同步更新收件、设备、API 与完整运行时（含识别脚本），备份一致的收件库、任务库和激活标记。已有桌面身份或引用任务后，不要单独回退旧组件：先停新收件并排空，必要时整体恢复配套快照，核对快照之后新增的数据。

便携调度通过模块的 `activate`、`receive` 和 `run` 接口接入。模块在独立调度线程中使用宿主提供的账号专用存储通道，验证发布身份与运行环境（自足发行包使用本地隔离进程，外置服务使用两个监听器）后再请求一次授权，不占用网页请求线程。也可通过 `ear-recording-module --once` 及私有管道受权执行。安装模块、初始化账号或切换网页开关均不等同于已授权运行。首次授权时须在可信账号边界内显式建立 Web 与材料各自的接收序号切点；可先启用 Web，后接入设备收件库。重复授权不会移动任一切点。旧材料保留原回执，不自动补跑。模型资产、隔离启动器和专用发布身份仍须单独就绪。接线、停机和恢复限制见[受管单次运行](ai-docs/recording-preprocess.md#managed-single-pass)。

## 独立录音上传预处理（本地、显式启用）

`ear-native-worker` 是 `RecordingIntake` 的唯一 worker 实现；`tools/ear_recording_preprocess.py` 是同一实现的兼容入口。
两个入口都只处理经验证的新音频，领取前必须核验专用发布身份，不接受普通 `adapter` 凭据。
可信运维人员必须先显式建立持久切换点；只有切换后首次接收的新作业可领取。
录音引用、转写、局部说话人、声纹和环境声按采集时序记录契约原子写入，不读取 GPS 或手机状态，
也不负责人物、地点归属。发布回执丢失或不完整时，模块只用原请求标识和批次指纹核对一次存储回执，不重发录音或批次。无法确认的任务仍显示“结果未知”；可信运维人员可逐条核验，匹配后仅恢复成功状态。配置、切换、核验和下游关联方式见[实现说明](ai-docs/recording-preprocess.md)。

受管调度按每次任务绑定录音设备设置。在使用新版离线识别 shim 与服务的主机上，服务端以 `server recognize --model-profile LABEL --task-placements` 显式开放经过部署验证的任务设备路径；MOSS 可选 CPU 或 CUDA，ECAPA 和 PaNNs 在这两条路径均使用 CPU。CPU 路径使用 float32，部署者须确认模型内存和限时足够。旧 daemon 不识别新请求时拒绝，不会把旧 GPU 的结果当作 CPU 成功。原始独立 CLI 不读取账号策略。设置页保存不代表成功；已发布结果的 `preprocessor_version` 带本任务的两个修订号与设备组合。

## 按采集时间读回转写

读回可使用只读脚本，指定采集渠道 ID 和带时区的起止时间，每行输出一个与区间相交的 `transcript_segment`，包括 `id`、`audio_ref_id` 和 `local_speaker_id`。说话人标签仅在同一 `speaker_scope` 有意义。

```bash
# 先配置 EAR_ADAPTER_STORAGE_URL 和 EAR_ADAPTER_STORAGE_TOKEN
uv run python modules/preprocessing/recording/scripts/read_transcripts.py --collection-channel-id "$collection_channel_id" --start "$start" --end "$end"
```
