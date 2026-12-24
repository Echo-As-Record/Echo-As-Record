# G1 · 音频原件的受控读取和长任务

**开发验收，不是语音识别。** Core 自 0.2.0 起在既有 `dev0-1`、存储 v4 和 Tenon 1.0 协议上增加一个可选处理器。它检查收到的字节数与 SHA-256，产生 `audio_integrity` / `computed` 记录，不验证音轨、解码 AAC、识别人声、调用模型或访问外部目标。测试使用合成 WAV 和按手机字段声明的任意测试字节，后者不是 M4A 解码样本。

## 复现

使用 Linux、Rust 1.91.1、Python 3.14、uv、本机 Docker 和 `postgres:17-alpine`。在 [Tenon 合并 M9 的提交](https://github.com/Echo-As-Record/tenon-host/commit/73e655823b8fc178b4cf33254bab43d500bbdc90) 执行 `CARGO_BUILD_JOBS=1 cargo build --locked --release`。在 Ear Server 根目录执行：

```sh
uv sync --locked
uv run --locked python integration.py
uv run --locked python stream_integration.py --tenon /path/to/tenon-host/target/release/tenon
```

[验收驱动](../stream_integration.py)只接受受信任的本机 Tenon 程序，不接受实例、数据库、账号或原件路径。新建无网络 PostgreSQL 容器及两个独立测试库和运行根，仅监听随机回环端口。需要 `/var/tmp` 支持执行。完成后停宿主、卸载临时包并移除临时环境。不要把测试程序接到已有实例。

1. 正常包：默认关、经目录启用、旧数据不补扫。无音频服务授权时排队，单次本地执行器不能抢走。模拟上次遗留的过期领取并确认即使没有合格绑定也会回收；替换等长测试字节检验摘要拒绝。放行后测试 0、1、窗口前后一个字节、恰好一窗和 14,400,013 字节，核对完整下载、重传、结果归属、跨账号同 ID 和宿主重启。
2. 仅在临时测试包**装配前**注入可控停顿和异常退出。三个窗口各停 22 秒，实际观察数据库续租和同一时期的对话结果。首窗之后分别停用再启用账号策略、撤销再恢复 Tenon 许可、异常退出模块；旧结果不得出现，明确重试保留批次，重发请求不重复执行。`--quick` 只跳过真实跨租期用例，不能代替完整验收。
3. [单元与存储反例](../test_streams.py)覆盖无效交付、其他实例与选择器、过期或重复窗口、慢读、断连、短读、读中撤权、结果过早或错误、过期重试与最终检查不通过时整批回滚。数据库用例要用 `integration.py`，不能只看默认跳过后的统计。

## 从一次领取读代码

- **匹配和领取。** [登记的适配器](../processing.py) 只匹配管理员已登记且用户单独启用的类型。`audio` 要求 `format=null`，且媒体类型为 `audio/mp4` 或 `audio/wav`，不按后缀、时区或采集端猜测。手机端实际元数据示例见 [EarRecorder 的账号上传](https://github.com/Echo-As-Record/EarRecorder/blob/24e833106ef04d67e3190e0716ed5b273fe81c81/app/lib/history.dart#L391-L420)。每个账号对每个处理器只维护一个开关；目录与处理器策略接口的修订表示仍然不同。未安装不接受新的授权。首次匹配收件和入队在同一事务；启用不等于补扫。客户端显式重新处理仍走[原批次接口](../API-Standard.md#处理任务)。
- **独立调度。** [Core](../tenon_core.py) 给每个处理器一个执行槽，分别选定所需服务、版本和目标模块。有不同模块的合格绑定才会分别工作；没有绑定的处理器不会拖住另一条队列。每个槽当前串行，跨账号并不保证公平。`--process-once` 仅消费对话，不能和 Tenon 争用同一个对话队列。
- **交接。** [长任务通道](../processing_stream.py) 在事务外用 [verified_file](../raw_storage.py) 核对实例标记、文件类型、大小和 SHA-256，全程保持同一只读文件句柄。拒绝空输入，最大值为实例上传限额与 512 MiB 中的较小者。原件全部校验后才开始短调用；过慢或已失效时安全失败，不会因校验而自动续租。

```text
Core → demo.audio_probe.start(ticket)
  └─ 音频处理器 → ear.streams.accept(ticket, proof)   # 仍在 start 内，携带 parent_id
      ← handle、字节数、事件起止时间
Core ← accepted                                      # 不等于任务成功
音频处理器 → ear.streams.next(handle, offset)          # 每窗一个独立短调用
  ← 一次性窗口凭据、Linux 抽象套接字地址、长度
音频处理器 ↔ Core                                    # 本机交付该窗的二进制字节
音频处理器 → ear.streams.heartbeat(handle)            # 长任务执行期间每 20 秒
音频处理器 → ear.streams.complete(handle, size, sha256, records) 或 fail(handle)
Core → PostgreSQL                                    # 校验后同事务写入记录及任务终态
```

- **有限交付。** `accept` 只对该次领取发给指定模块的票据成功一次；Core 核验实际调用模块、实例、绑定以及与安装和交付修订关联的证明。`start` 之后不复用已结束的父请求。后续调用用新的短期句柄，不能传用户 ID、原件 ID 或路径。每次只可请求当前顺序位置，最多 1 MiB，最多一张待兑现的票据，有效 5 秒；兑现时核对同 UID、一次性凭据、真实绑定的当前快照、策略和租约，在读取与发送之间再复核。接收端须收满指定长度且随后收到 EOF。发送中断整次失败，不悄悄跳过或重放该窗。
- **有效期。** [任务执行器](../processing_worker.py) 按安装、账号策略、尝试的顺序锁定，使用数据库时钟执行 60 秒领取与条件续租。正常心跳不会增加 `attempts`。窗口交付才算进度：45 秒无进度、30 分钟总预算或过期窗口均停止新准入。Core 每 5 秒独立回收已过期的运行任务，即使提供者未上线也不会继续卡住。失联不会自动重试。仅有数据库租期不代表原模块可继续工作，Core 重启后旧内存资格全部失效。
- **终态。** [独立探针](../tenon_audio.py) 不取得数据库、原件路径、用户登录令牌或期望摘要。Core 核对实际长度和摘要，G1 只接受零条或一条同时间范围的 `computed` / `audio_integrity` 纯文本候选；业务 ID 与生产者由 Core 填写。`received` 只表示收到候选，持久状态以任务查询为准。最终准入复核若失败则事务回滚。已经送达或已获准发送的字节不能追回；Tenon 撤权与 PostgreSQL 提交不是分布式原子事务，已获最终准入的操作无法溯及撤回。

## 仅供独立开发环境的手工装配

已有 v4 的测试库不需要更改表结构。新建测试环境先按[本地运行](../README.md#本地运行)初始化；已有环境不要重新初始化。确认停服、没有旧写者，成套备份程序、私有目录、Tenon 运行根、PostgreSQL 和原件。下面假定 Core 0.2.0 已安装，配置指向同一个独立测试实例，目录变量均为管理员核实过的绝对路径，`$PKGS` 尚不存在。

```sh
uv run --locked python tenon_packages.py "$PKGS" --audio
tenon --root "$RUNTIME" inspect "$PKGS/audio"
tenon --root "$RUNTIME" install "$PKGS/audio" --approve
uv run --locked python app_deploy.py register-audio "$PKGS/audio" --config "$CONFIG" --approve
tenon --root "$RUNTIME" grant ear.core.main provide ear.streams
tenon --root "$RUNTIME" grant demo.audio.main consume ear.streams
tenon --root "$RUNTIME" grant demo.audio.main provide demo.audio_probe
tenon --root "$RUNTIME" grant ear.core.main consume demo.audio_probe
tenon --root "$RUNTIME" enable ear.core.main
tenon --root "$RUNTIME" enable demo.audio.main
tenon --root "$RUNTIME" status
```

[装配器](../tenon_packages.py) 生成私有交付证明，安装和 [Ear 登记](../app_deploy.py) 必须基于同一份审查过的成品，不得公开成品或保存到 Git。相同交付登记可重试；拒绝用新交付覆盖旧条目或继承孤立授权。登记不是通用升级、替换或卸载协议。不得复用旧交付冒充新安装。**不对共享环境自动执行**：Core 升级、安装、登记、服务授权都是不同管理步骤，不能任意混用新旧版本或仅回退代码。模块程序与凭据均受信任，同一系统账号和本机套接字不是安全沙箱。

[G2 解码与分段](segments.md) 通过独立授权的第三个处理器验证合成 AAC/M4A 解码、时间映射和资源上限。推理中的进度语义、模型外发与收费、超过单帧的结果、处理器通用换装和跨宿主恢复均不在 G1 的保证内。
