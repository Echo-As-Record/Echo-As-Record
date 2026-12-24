# 单原件任务执行（P2 开发协议）

在 [P1 静态登记](processor-registration.md)基础上，新增通用异步执行通道。它不改变客户端 HTTP 路径，不处理跨原件计算，也不提供候选分批暂存。对话、短录音转写及独立处理器共用分配、交付与提交入口。算法校验属于处理器。本文是首个实现的互操作说明，不是正式版本兼容承诺。

## 接入与授权

1. 在处理器的 `modules.extensions.ear.processor` 表中加入 `task_protocol = "1.0"`，保留服务、版本、输入和输出声明。该模块必须显式声明 `[[modules.requires]]`，其中 `service = "ear.task_context"`、`version = "1.0"`、`optional = false`。选作执行入口的业务服务不得占用 Core 的提供服务或静态依赖名。可运行的清单和安装顺序见[联调驱动](../../tests/integration/processor.py)。
2. 审阅程序、依赖、输入范围和输出，在独立实例停写后装配。`stage-processor` 复制受信的专用目录、校验静态声明和文件指纹并签发私有交付证明；不要把暂存包提交到 Git 或发给其他安装。装配和登记均不执行处理器代码。
3. 让 Tenon 和 Ear 使用**同一份**暂存成品。安装与登记分开提交；如有一步失败，暂停启动并核对实际安装、交付修订和授权，不能批量重放或改用其他包。示例仅适用于新建、可销毁的本机测试实例：

```sh
uv run --locked python app_deploy.py stage-processor ./source ./staged
tenon --root ./runtime inspect ./staged
tenon --root ./runtime install ./staged --approve
uv run --locked python app_deploy.py register-processor ./staged --config ./test.toml --approve
uv run --locked python app_deploy.py requirements --config ./test.toml > ./candidate.toml
```

4. 审阅完整的补充依赖再用 `set-requires` 配置 Core。导出同时包含已发布应用和通用执行器；两者相同服务主版本需一致，导出最小次版本，派发仍逐模块选择精确的提供者和兼容版本。不得覆盖未纳入导出的其他运维配置。分别授予 Core 提供 `ear.task_context`、处理器消费它、处理器提供业务服务、Core 消费业务服务的四项 Tenon 许可。启用模块并重启 Core 载入登记。用户开关独立，默认关闭，按[模块授权](../../API-Standard.md#处理器声明与输入确认)开启。
5. 无 `task_protocol` 的普通 P1 包仍然只登记、排队，不因增加 Tenon 许可获得原件。普通第三方静态与可执行包不能原地互换：先处理旧队列、明确撤下、用新身份重装并重新授权。通用执行包的正常升级使用新暂存成品和 `--previous`；沿用原有范围交集、冲突和在途任务检查。重复登记完全相同的成品幂等；旧证明不能跨交付、卸载重装或跨 App 重用。

## 内置处理器切换

Core 0.5.0 仅提供 `ear.task_context` 和 App 的 `ear.context`。原 `ear.processing`、`ear.speech_input` 路由已移除。升级 Core 不会替任何账号确认新程序；未切换的旧安装在目录中可查、不可执行。**先在旧环境停止新收件，等对应处理器全部账号的 `queued` / `running` 结束，再停写并成套备份数据库、原件、宿主运行根和交付包。** 如有无法完成的任务，需对应用户明确停用取消；停用状态不会在升级后自动恢复。先在隔离副本演练，不可混跑新旧写入者。

1. 通过目录确认旧安装 ID、显示名、模块版本和交付 `app_revision`。初始 v4 对话登记也需要此步骤。它不是用户的 `policy_revision`。核对旧任务状态、转写模式、输入/输出及受信程序和私有依赖。使用[装配器](../../tools/tenon_packages.py)生成新目录；已有成品含私有证明，**无需再 stage**。
2. 只在同身份、原 `0.1.0` 登记与受审 `0.2.0` 成品间执行以下切换，每个旧安装单独批准一次。示例以对话为例，已有转写改用其自己的旧修订及同模式的转写包。**没有过转写安装**时才用 `register-speech`，不会复制其他安装的授权。

```sh
uv run --locked python app_deploy.py upgrade-builtin ./packages/conversation --previous "$APP_REVISION" --config ./test.toml --approve
uv run --locked python app_deploy.py requirements --config ./test.toml > ./candidate.toml
```

3. 命令保留安装 ID，返回新交付修订。事务锁定安装并核对原身份、配置类别、受审清单、成品指纹、旧授权范围与声明。旧安装的输入范围没有保存为通用规则，只允许迁入不超过冻结上限的声明；不继承其他身份。逐账号保留开关，给已启用者写入新范围并轮换策略修订。旧请求、失败重试、领取和交付证明不能跨切换；旧批次及用户编辑保持不变。不扫历史。旧修订不匹配、存在在途任务、动态服务主版本冲突或格式冲突则整次回滚。结果未知先查目录与成品，不盲目重试。
4. 通过 Tenon 的安装管理流程核对并切换为同一批受审成品。依照上节审阅 `set-requires` 与四项双向许可；处理服务均为 2.0，旧提供者不是兼容候选。重启后验证实例、用户开关、历史记录和合成新任务。各安装、Tenon 变更及数据库不是全局事务。失败时暂停收件并对账；须回退时仅在没有后续写入且已核对备份时成套恢复，不手改修订或把旧程序连到新登记库。

参见[切换事务测试](../../tests/test_builtin_upgrade.py)及[真实对话联调](../../tests/integration/tenon.py)。

## 每次执行的顺序

模块只依赖 Tenon 1.0 和以下业务方法。所有调用均传 JSON 对象。宿主填入真实 `caller`，处理器不能自选账号、原件 ID、文件路径、生产者或批次。示例[独立子进程](../../tests/fixtures/task_module.py)只使用 Python 标准库与 Tenon SDK。

| 方向和方法 | 参数与结果 |
|---|---|
| Core → 已声明处理服务 `start` | 仅 `{ticket}`。一次票据只发给当前绑定。处理器在此调用中反向 `accept`，安排异步工作并尽快回复 `{accepted:true}`，不等待整份计算。 |
| 处理器 → `ear.task_context.accept` | `{ticket,proof}`，用上游 `invoke` 的编号作为 `parent_id`。`proof` 是与暂存成品绑定的执行证明，转写按受审识别配置派生。一次成功后绑定实际调用实例，返回本次不透明 `handle` 和 `file_size_bytes`、`type`、`format`、`media_type`、`started_at`、`ended_at`、`timezone`。不返回期望摘要、来源 ID、用户身份、路径、文件名或采集备注。 |
| `next` | `{handle,offset}`。从 0 依次申请当前偏移，每次最多 1 MiB；返回 `{endpoint,key,size}`。不能同时持有两个窗口、跳读、重复读或越过末尾。空原件不需申请窗口。 |
| `check` / `heartbeat` | 仅 `{handle}`，成功返回 `{}`。前者不续租；后者在当前尝试仍有效时续租，不报告算法阶段。 |
| `verify`（可选） | `{handle,size,sha256}`。所有字节读完后可在计算前核对一次，成功返回 `{verified:true}`；不代替最终核验。 |
| `complete` | `{handle,size,sha256,records}`。必须已读取全部字节，报告实际大小及小写 SHA-256。提交一批符合声明的候选，允许空列表。`{received:true}` **不是持久化回执**。 |
| `fail` | `{handle,reason}`，仅接受 `invalid-input`、`input-too-large`、`invalid-result`、`interrupted`、`processor-failed`。返回 `{}`，不传原文或内部异常。 |

普通处理器只取得上述基本字段。为保持原转写模式，同身份受审清单还可声明 `context_fields`：`device_capture` 是来源是否为手机或桌面的布尔值；`scope` 是临时授权隔离标记，不能替代句柄、获取任何字节或复用上次内容。第三方不能通过声明它们获得附加权限。

`next` 之后在 Linux 连接以 NUL 开头、后接 `endpoint` 的抽象 Unix socket。必须在 5 秒窗口内以二进制发送 `key` 的 32 个解码字节，再读取恰好 `size` 字节及 EOF。Core 在实际读件和发送前分别复核资格。地址不是授权，不可另开连接复用窗口。短读、过期或失去授权后不续传。Tenon 承载控制消息，不传 Base64 原件。

每安装一个串行槽，通用处理器最多同时 8 项。离线登记在 Core 启动时读取，领取时复核启动快照。等待绑定和并发名额时不领取。默认租约 60 秒，建议每 20 秒续租；通用通道每次执行最多 30 分钟，受单调时钟和数据库租约双重限制，心跳不重置总时限。未取得资格时不得交付数据。撤权、绑定或进程变化不能追回已发出的字节；已获准的计算不是 OS 沙箱。处理器必须隔离每份素材的计算上下文，自行终止失效工作。

一次终态只接受一次提交。Core 复核输出组合、Schema、原件、账号、当前领取、授权和实际绑定后，在同一事务写入所有记录和成功状态。当前 `complete` 仍受单个 Tenon 帧（含信封和换行不超过 1 MiB）及每批最多 100 条记录限制。超限不能截断冒充成功。网络中断后通过[批次状态](../../API-Standard.md#处理任务)对账，不自动重试。停机未完成的任务由既有过期租约回收机制处理。

## 复现

```sh
uv run --locked python -m tests.integration.processor --tenon /path/to/tenon
```

仅使用[指定宿主](tenon.md#复现)、临时 PostgreSQL、合成字节和回环 HTTP。覆盖同服务两个提供者、授权前排队、同账号不同原件、重复票据、旧句柄、多窗原件、失败不部分发布、撤权与重启。另见[交付测试](../../tests/test_processor_delivery.py)和[任务上下文测试](../../tests/test_task_context.py)。长音频识别仍未开放。回退前停用并处理新队列、备份数据库和交付目录；旧 Core 不理解带新字段的登记，不要直接降级打开新登记数据。
