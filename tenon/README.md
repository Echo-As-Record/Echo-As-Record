# Ear 处理器接入 Tenon：本机验证

**阶段 D 的对话处理路径，与应用、[G1 音频校验](streams.md) 和 [G2 解码分段](segments.md) 及 [G3 转写](speech/README.md) 共用 Core 0.4.0。** 基于 [Ear #121](https://github.com/Echo-As-Record/Echo-As-Record/pull/121)，HTTP 仍为 `dev0-1`，当前分支存储版本 4。请用 [Tenon M9](https://github.com/Echo-As-Record/tenon-host/pull/13) 已合并修订 `73e655823b8fc178b4cf33254bab43d500bbdc90`，旧版 M8 不识别新增的模块字段。应用验收另见[应用网关](apps.md)。

## 复现

使用 Linux、Rust 1.91.1、Python 3.14、uv 和本机 Docker 的 `postgres:17-alpine`。在独立 Tenon 工作树取上述提交，再构建：

```sh
CARGO_BUILD_JOBS=1 cargo build --locked
```

在 Ear Server 根目录执行，`--tenon` 只接受自己审阅并信任的二进制：

```sh
uv sync --locked
uv run --locked python tenon_integration.py --tenon /path/to/tenon-host/target/debug/tenon
```

[验收驱动](../tenon_integration.py)不接受数据库、令牌、远程地址或真实原件作为参数。创建临时无网络 PostgreSQL，通过私有 Unix 套接字访问，HTTP 仅监听本机随机端口。在两个不同的新库和运行根分别验证正常路径与故障路径。完成后停止宿主、卸载临时包并清理容器和目录。不要与 `--process-once` 共用队列，后者是另一种本地执行模式，不经过 Tenon。

1. 安装两个独立包，先不授予处理器提供服务的权限。两个进程可以 Ready，但处理器不可被调用。账号默认停用，用户启用后才给新输入排队。手工开启处理器不补扫历史输入。
2. 在线授予提供许可，等待队列自动执行。验证上传重复回执、两条可见消息落库、成功零条、错误输入、超限输入、另一账号读取拒绝。撤销 Core 消费许可时保持提供者在线，确认任务仍排队；重新授权后只执行一次。
3. 停用处理模块，确认 HTTP 与原始数据可用。停用账号策略后，未提交的任务取消。重启模块及宿主，核对实例、会话、记录和批次。检查两个主进程均正确应答并退出。
4. 第二个环境只在临时包内注入测试代码：处理器拿到输入就退出。确认任务失败、进程恢复后没有自动重放；手工重试时阻塞计算，停用账号策略再释放，确认后续任务可成功且前一批没有残留记录。正常包不含该注入逻辑。

## 普通模块与可选依赖

| 模块 | 提供服务 | 消费依赖 | 负责的数据 |
|---|---|---|---|
| [ear.core.main](core/package.toml) | `ear.processing`、`ear.context`、`ear.streams`、`ear.decode_input` 和 `ear.speech_input` 1.0 | `demo.processor`、`demo.audio_probe`、`demo.audio_segments`、`demo.speech` 1.0，均 Optional | 账号、HTTP、原件、任务、记录、策略 |
| [demo.conversation.main](conversation/package.toml) | `demo.processor` 1.0 | `ear.processing` 1.0，Required | 仅本次片段和计算中的候选结果 |
| [demo.audio.main](audio/package.toml)（可选） | `demo.audio_probe` 1.0 | `ear.streams` 1.0，Required | 逐窗核验字节与临时候选，不转写 |
| [demo.segments.main](segments/package.toml)（可选） | `demo.audio_segments` 1.0 | `ear.decode_input` 1.0，Required | 受限 FFmpeg 本机解码、PCM 分段和时间索引，不转写 |
| [demo.speech.main](speech/package.toml)（可选） | `demo.speech` 1.0 | `ear.speech_input` 1.0，Required | 重新授权读取、解码、识别，提交短录音候选 |

Core 不依赖处理器 Ready 才能启动，反向读取不会造成必要依赖环。处理器路径两端服务均为静态已知的开发契约，只有应用路径依赖 [补充依赖提案 #10](https://github.com/Echo-As-Record/tenon-host/issues/10)。模块选择绑定时按本次任务锁定的目标，而非取第一个提供者；服务目录中的同名提供者不代替原模块。

[装配器](../tenon_packages.py)只复制白名单内的源文件并生成本机 Python 入口，既不复制虚拟环境，也不复制配置。用 `uv run --locked python tenon_packages.py /path/to/new-directory` 可生成两个待审查的开发包。生成路径必须不存在；入口依赖这台机器上的构建解释器，移动或删除虚拟环境后要重新装配。Core 的宿主配置只接收 `config_path`，指向该模块独享的绝对 Ear 配置路径；只打开已初始化的回环实例，不初始化、不升级。对话和校验处理器包只依赖 Python 标准库，不含 Core 的数据库代码、配置或凭据。Tenon 以同一系统用户运行受信任程序，**这是传参和业务权限边界，不是抵御恶意模块的文件系统沙箱**。

## 一次对话处理的时序

```text
HTTP 上传 → Core 同事务写原始数据、基础记录及排队任务
Core → Tenon → Processor : demo.processor.process({ticket})
Processor → Tenon → Core : ear.processing.read({ticket})，parent_id 指向本次 invoke
Core → Processor         : {text}，仅当前任务的一份 UTF-8 输入
Processor → Core         : {records}，只含候选业务字段
Core → PostgreSQL        : 校验授权及领取资格，整批提交记录与任务终态
```

- [协议适配器](../tenon_rpc.py)在等应答时继续读反向调用、取消和整份快照。请求编号按方向独立递增，接收修订只前进，不重放旧绑定；主动调用预算 10 秒，下游还受宿主的父调用预算限制。发送队列与进程监管属于 Tenon，不在 Ear 再实现一遍。
- [Core](../tenon_core.py)在有合格绑定时按模块领取，一次一件。每次生成新的内存票据，仅经目标调用交付。检查实际调用方模块、绑定有效性、方法、参数、一次性票据、账号策略、批次和租约。处理器不能选择用户、文件或其他输入。当前绑定快照不含对端实例字段，依赖 Tenon 对实例级路由的检查和票据只投递到原绑定，不把可自报参数当实例证明。
- [处理模块](../tenon_conversation.py)只调用一次反向读取，再由[纯函数](../conversation_processor.py)解析。Core 不接受未读取输入就返回的结果，也不接受处理器指定记录 ID、用户、生产者或批次。数据写入继续使用[同一事务实现](../processing_worker.py)。
- 宿主撤销能力影响之后的请求准入，不承诺撤回已发出的字节；Ear 用户停用另有落库复核。失联、超时和状态未知不会自动改投其他实例。处理器未上线时保留排队；Core 突然退出时，过期领取由重启后的 Core 独立定期回收，失败需用户显式重试。

## 不能据此推断的能力

此路径仅支持 `demo.conversation.v1`，Tenon 单帧含换行最多 1 MiB，暂将原件限定为 **128 KiB UTF-8**，为 JSON 转义和信封留出空间。超过限制的匹配输入仍可完成原始数据上传，但该任务会失败，不截断、不拆成无限流。不要传真实聊天、凭据或音频。另一条独立的 [G1 分窗通道](streams.md) 只针对已登记的音频校验模块，不提高本路径的限额。

本节的验收命令仅装配受信的对话处理器和 Core。阶段 E 增加了 App 网关，但没有完成通用处理器安装与账号授权的完整联动、凭据托管、外发许可或生产故障监管。不能在复用原账号和队列的情况下自行替换安装包并假定授权会自动失效。处理器更新、卸载再安装和多提供者并发调度必须另行设计验证。
