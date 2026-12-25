# Ear 处理器接入 Tenon：本机验证

合成处理器、[短录音转写](https://github.com/Echo-As-Record/ear-speech/blob/9bace52aa32a17dc729ced6beaedc16cb8495cb2/README.md)和应用共用 Core 0.8.0，HTTP 为 `dev0-1`，存储版本 4。使用 [Tenon #16 合并修订](https://github.com/Echo-As-Record/tenon-host/commit/29eb117c87b56f0746a44661550f149c354c01c2)。[依赖声明](../../pyproject.toml)中的 `tool.uv.sources.tenon-module-sdk.rev` 同时固定 SDK 和 CI 联调宿主，更新时同步刷新 [uv.lock](../../uv.lock)。应用验收另见[应用网关](apps.md)。

[新契约 E1](role-services.md)使用宿主提供的软件版本与展示信息，真实探针不依赖业务扩展表。现行 0.8.0 的正式装配和旧版测试仍依赖旧表，故这里固定最后支持新装旧包的已合并基线，不跟随宿主开发分支。不要把未经迁移的旧包交给已收紧新包清单的宿主安装。

## 复现

使用 Linux、Rust 1.91.1、Python 3.14、uv 和本机 Docker 的 `postgres:17-alpine`。在独立 Tenon 工作树取上述提交，再构建：

```sh
CARGO_BUILD_JOBS=1 cargo build --locked
```

在 Ear Server 根目录执行，`--tenon` 只接受自己审阅并信任的二进制：

```sh
uv sync --locked
uv run --locked python -m tests.integration.tenon --tenon /path/to/tenon-host/target/debug/tenon
```

[验收驱动](../../tests/integration/tenon.py)不接受数据库、令牌、远程地址或真实原件作为参数。创建临时无网络 PostgreSQL，通过私有 Unix 套接字访问，HTTP 仅监听本机随机端口。在两个不同的新库和运行根分别验证正常路径与故障路径。完成后停止宿主、卸载临时包并清理容器和目录。只有 Tenon 下的 Core 消费处理任务。

1. 先只安装 Core，验证零业务包时目录为空、收件、原件回读及基础记录正常。随后安装已检查和暂存的测试 Package、登记处理器、导出并设置补充依赖，先不授予处理器提供服务的权限。两个进程可以 Ready，但处理器不可被调用。账号默认停用，用户启用后才给新输入排队。手工开启处理器不补扫历史输入。
2. 在线授予提供许可，等待队列自动执行。验证上传重复回执、样本数量与总和两条记录落库、成功零条、错误输入、超限输入、另一账号读取拒绝。撤销 Core 消费许可时保持提供者在线，确认任务仍排队；重新授权后只执行一次。
3. 停用处理模块，确认 HTTP 与原始数据可用。停用账号策略后，未提交的任务取消。重启模块及宿主，核对实例、会话、记录和批次。检查两个主进程均正确应答并退出。
4. 第二个环境先在临时源码副本内注入测试代码，再装配签发成品：处理器拿到输入就退出。确认任务失败、进程恢复后没有自动重放；手工重试时阻塞计算，停用账号策略再释放，确认后续任务可成功且前一批没有残留记录。正常包不含该注入逻辑。

## 普通模块与可选依赖

| 模块 | 提供服务 | 消费依赖 | 负责的数据 |
|---|---|---|---|
| [ear.core.main](../../package.toml) | `ear.context` 1.0、`ear.task_context` 1.1 | 登记后显式设置的补充依赖 | 账号、HTTP、原件、任务、记录、策略 |
| [lab.sample.main](../../tests/fixtures/sample/package.toml)（仅测试） | `lab.measure` 1.0 | `ear.task_context` 1.0，Required | 仅本次片段和计算中的候选结果 |
| [demo.speech.main](https://github.com/Echo-As-Record/ear-speech/blob/9bace52aa32a17dc729ced6beaedc16cb8495cb2/package.toml)（可选） | `demo.speech` 2.0 | `ear.task_context` 1.0，Required | 重新授权读取、解码、识别，提交短录音候选 |

Core 不依赖处理器 Ready 才能启动，反向读取不会造成必要依赖环。[全部处理器](task-context.md)和应用都使用 [补充依赖提案 #10](https://github.com/Echo-As-Record/tenon-host/issues/10)。模块选择绑定时按本次任务锁定的目标，而非取第一个提供者；服务目录中的同名提供者不代替原模块。

[装配器](../../tools/tenon_packages.py)只复制白名单内的源文件并生成本机 Python 入口，既不复制虚拟环境，也不复制配置。用 `uv run --locked python tenon_packages.py /path/to/new-directory` 只装配 `core`，不附带功能模块或测试探针。生成路径必须不存在；入口依赖这台机器上的构建解释器，移动或删除虚拟环境后要重新装配。Core 的宿主配置只接收 `config_path`，指向该模块独享的绝对 Ear 配置路径；只打开已初始化的回环实例，不初始化、不升级。

Core 和转写分别从自己的锁定环境提取 `tenon-module-sdk` 实现及许可证；转写的[构建工具](https://github.com/Echo-As-Record/ear-speech/blob/9bace52aa32a17dc729ced6beaedc16cb8495cb2/build_package.py)可在没有 Core 源码时运行；这是它们自己的技术选择，并非平台的准入要求。双模块验收中的处理器只含[清单](../../tests/fixtures/sample/package.toml)和[可执行脚本](../../tests/fixtures/sample/main.py)，不使用 Ear 私有源码或任一 SDK。验收先用宿主检查这两个文件，再由 `stage-processor` 签发本次交付证明，检查最终成品只有三项。证明不属于作者的源码包，也不能提交到 Git。

Tenon 以同一系统用户运行受信任程序，**这是传参和业务权限边界，不是抵御恶意模块的文件系统沙箱**。

## 一次合成测量的时序

```text
HTTP 上传 → Core 同事务写原始数据、基础记录及排队任务
Core → Tenon → Processor : lab.measure.start({ticket})
Processor → Tenon → Core : ear.task_context.accept({ticket,proof})，parent_id 指向本次 invoke
Processor → Core         : {accepted:true}，仅表示已接手
Processor → Core         : next({handle,offset})，用一次性窗口接收本次原件
Processor → Core         : complete({handle,size,sha256,records})
Core → PostgreSQL        : 校验授权及领取资格，整批提交记录与任务终态
```

- Tenon Python SDK 在等待应答时继续读反向调用、取消和整份快照。[Ear 适配层](../../src/tenon_rpc.py)限定目标模块、对象结果及允许映射的业务错误；不把未知业务类型直接交给客户端。请求编号按方向独立递增，接收修订只前进，不重放旧绑定；主动调用预算 10 秒，下游还受宿主的父调用预算限制。发送队列与进程监管属于 Tenon，不在 Ear 再实现一遍。
- [Core](../../src/ear_core/tenon.py)在有合格绑定时按模块领取，一次一件。每次生成新的内存票据，仅经目标调用交付。检查实际调用方模块、绑定有效性、方法、参数、一次性票据、账号策略、批次和租约。处理器不能选择用户、文件或其他输入。当前绑定快照不含对端实例字段，依赖 Tenon 对实例级路由的检查和票据只投递到原绑定，不把可自报参数当实例证明。
- [测试进程](../../tests/fixtures/sample/main.py)通过标准输入输出收发 Tenon JSON-RPC 帧，读取合成整数列表。空列表成功零条，非法输入与超限分别失败。Core 不接受未读取输入就返回的结果，也不接受处理器指定记录 ID、用户、生产者或批次。数据写入继续使用[同一事务实现](../../src/ear_core/processing/worker.py)。
- 宿主撤销能力影响之后的请求准入，不承诺撤回已发出的字节；Ear 用户停用另有落库复核。失联、超时和状态未知不会自动改投其他实例。处理器未上线时保留排队；Core 突然退出时，过期领取由重启后的 Core 独立定期回收，失败需用户显式重试。

## 不能据此推断的能力

探针只接收 `type=sample`、无格式、`application/json` 的整数数组，**128 KiB** 是测试包自己的限额，不是通用通道的限制。此单槽探针用于验证协议，不作为生产 RPC 实现。超过限制的匹配输入仍可完成上传，该任务会失败，不截断。不要传真实聊天、凭据或录音。转写自行限制时长并执行识别窗口校验；Core 只核对任务、字节和已登记的输出契约。

本节验收仅覆盖本机受信进程。凭据托管、外发许可和生产运维不在验证范围内。分块暂存、多提供者和不同账号见[通用执行联调](task-context.md#复现)。
