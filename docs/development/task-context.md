# 单原件任务执行（P2 / P3 开发协议）

在 [P1 静态登记](processor-registration.md)基础上，新增通用异步执行通道。它不改变客户端 HTTP 路径，不处理跨原件计算。Core 从 0.6.0 起提供 `ear.task_context` 1.1，兼容 1.0 单次提交，并对明确声明 1.1 的处理器支持[分块暂存与发布](#分块暂存与发布)。短录音转写及独立处理器共用分配、交付与提交入口。算法校验属于处理器。本文是首个实现的互操作说明，不是正式版本兼容承诺。

## 接入与授权

1. 在处理器的 `modules.extensions.ear.processor` 表中加入 `task_protocol = "1.0"` 或 `task_protocol = "1.1"`，保留服务、版本、输入和输出声明。该模块必须显式声明 `[[modules.requires]]`，其中 `service = "ear.task_context"`、`version` 与 `task_protocol` 相同、`optional = false`。选作执行入口的业务服务不得占用 Core 的提供服务或静态依赖名。可运行的清单和安装顺序见[联调驱动](../../tests/integration/processor.py)。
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

## 整包证明

从 Core 0.8.0 起，可执行处理器可在 `modules.extensions.ear.processor` 内声明 `proof_binding = "package-v1"`，与任务协议 1.0 / 1.1 无关。静态声明不能使用它。新转写交付必须使用此模式。其他执行器不声明时，保留原 `accept` 方式。已采用整包证明的安装不能通过原地升级降级为旧方式。

1. 作者在独立目录构建**无凭据**的包，提供受信自检工具，验证内部布局、运行模式、依赖和外部程序。管理员先独立审阅程序来源、声明、敏感配置和指纹；不能只把待安装目录里自报的摘要当成审批依据。不要从未知交付中加载或执行检查脚本。
2. 管理员在稳定目录运行 `stage-processor`；Core 复制成品并生成私有 `ear-delivery.json`，含 `proof` 和 `fingerprint`。再次用独立检查工具核对暂存副本与已批准值。对于此模式，上述 `register-processor` 命令还须传 `--expected-fingerprint "$APPROVED"`；`--approve`、升级修订、用户开关和宿主许可仍分别检查。Core 自行计算成品指纹，不解析模型参数或执行成品代码。
3. 模块启动前重算整包指纹，匹配后再验证它依赖的外部入口。调用 `accept` 时 `proof` 只传下述派生值，不发送原始凭据、模型或文件路径。Core 的核验同时绑定安装和交付修订。不要记录凭据或派生值。

Linux 指纹约定（[平台实现](../../src/ear_core/modules/installation.py)与[独立模块实现](https://github.com/Echo-As-Record/ear-speech/blob/9bace52aa32a17dc729ced6beaedc16cb8495cb2/delivery.py)）：拒绝链接、多硬链接及特殊文件。忽略目录自身和包根的 `ear-delivery.json`，对每个文件的相对路径按路径分量元组升序排序，分量按 Unicode 码点比较。对全部文件连续计算 SHA-256：每项依次为 UTF-8 相对路径（分隔符 `/`）、单字节零、所有者执行位（单字节 0 或 1）、文件 SHA-256 的 32 个原始字节。指纹与凭据均以 64 位小写十六进制表示。

```text
key = hex_decode(proof)
message = ASCII("ear.package.v1") || 0x00 || hex_decode(fingerprint)
accept.proof = lowercase_hex(HMAC-SHA256(key, message))
```

这是本机受信交付的一致性检查，不是发布者签名、远程证明或针对恶意进程的隔离。包外解释器、解码器、识别入口和模型不会自动被遍历；所需外部摘要应写进受审成品并由模块在实际使用时核验。变更受审文件须重新装配和批准，不能只重写清单摘要。

## 内置处理器切换

从 Core 0.5.0 起仅提供 `ear.task_context` 和 App 的 `ear.context`。原 `ear.processing`、`ear.speech_input` 路由已移除。升级 Core 不会替任何账号确认新程序；未切换的 0.1.0 转写安装在目录中可查、不可执行。**先在旧环境停止新收件，等对应处理器全部账号的 `queued` / `running` 结束，再停写并成套备份数据库、原件、宿主运行根和交付包。** 如有无法完成的任务，需对应用户明确停用取消；停用状态不会在升级后自动恢复。先在隔离副本演练，不可混跑新旧写入者。

如果不再使用已登记的 0.2.0 或 0.3.0，请按[全局撤下流程](processor-registration.md#从实例撤下处理器)操作，不能只在宿主侧卸载。未切换的 0.1.0 没有可用执行器，原开关仍启用时，匹配的首次收件仍会排队；请在切换前核对并处理这些任务。

1. 核对旧安装 ID、名称、处理器版本及交付 `app_revision`（不是 `policy_revision`），确认模式、输入输出和依赖。按[模块自检说明](https://github.com/Echo-As-Record/ear-speech/blob/9bace52aa32a17dc729ced6beaedc16cb8495cb2/README.md#独立装配与审批)获得受审 0.3.0 包、独立确认的 `APPROVED` 指纹和同一份暂存副本。
2. 按安装状态**只选一条**。已登记的 0.2.0 仍凭原证明运行，不重新登记旧成品；新安装及新交付均使用整包证明。初次可用 `register-processor`，兼容别名 `register-speech` 也要求指纹，不能替代升级审批。

```sh
# 0.1.0 的历史开关首次切换：
uv run --locked python app_deploy.py upgrade-builtin ./staged --previous "$APP_REVISION" --expected-fingerprint "$APPROVED" --config ./test.toml --approve
# 0.2.0 或已切换后的连续升级：
uv run --locked python app_deploy.py register-processor ./staged --previous "$APP_REVISION" --expected-fingerprint "$APPROVED" --config ./test.toml --approve
# 全新安装：
uv run --locked python app_deploy.py register-processor ./staged --expected-fingerprint "$APPROVED" --config ./test.toml --approve
```

3. 连续升级保留安装 ID，返回新交付修订。事务锁定安装并核对原身份、配置类别、受审清单、成品指纹、旧授权范围与声明。旧安装的输入范围没有保存为通用规则，只允许迁入不超过冻结上限的声明；不继承其他身份。逐账号保留开关，给已启用者写入新范围并轮换策略修订。旧请求、失败重试、领取和交付证明不能跨切换；旧批次及用户编辑保持不变。不扫历史。旧修订不匹配、存在在途任务、动态服务主版本冲突或格式冲突则整次回滚。结果未知先查目录与成品，不盲目重试。
4. 用 `app_deploy.py requirements --config ./test.toml` 导出完整的候选依赖，再通过 Tenon 的安装管理流程核对并切换为同一批受审成品。依照上节审阅 `set-requires` 与四项双向许可；处理服务均为 2.0，旧提供者不是兼容候选。重启后验证实例、用户开关、历史记录和合成新任务。各安装、Tenon 变更及数据库不是全局事务。失败时暂停收件并对账；须回退时仅在没有后续写入且已核对备份时成套恢复，不手改修订或把旧程序连到新登记库。

参见[切换事务测试](../../tests/test_builtin_upgrade.py)及[转写联调](https://github.com/Echo-As-Record/ear-speech/blob/9bace52aa32a17dc729ced6beaedc16cb8495cb2/tests/live.py)。

## 每次执行的顺序

模块只依赖 Tenon 1.0 和以下业务方法。所有调用均传 JSON 对象。宿主填入真实 `caller`，处理器不能自选账号、原件 ID、文件路径、生产者或批次。示例[独立子进程](../../tests/fixtures/task_module.py)只使用 Python 标准库与 Tenon SDK。

| 方向和方法 | 参数与结果 |
|---|---|
| Core → 已声明处理服务 `start` | 仅 `{ticket}`。一次票据只发给当前绑定。处理器在此调用中反向 `accept`，安排异步工作并尽快回复 `{accepted:true}`，不等待整份计算。 |
| 处理器 → `ear.task_context.accept` | `{ticket,proof}`，用上游 `invoke` 的编号作为 `parent_id`。`proof` 是与暂存成品绑定的执行证明，新模式按[整包证明](#整包证明)派生。一次成功后绑定实际调用实例，返回本次不透明 `handle` 和 `file_size_bytes`、`type`、`format`、`media_type`、`started_at`、`ended_at`、`timezone`。不返回期望摘要、来源 ID、用户身份、路径、文件名或采集备注。 |
| `next` | `{handle,offset}`。从 0 依次申请当前偏移，每次最多 1 MiB；返回 `{endpoint,key,size}`。不能同时持有两个窗口、跳读、重复读或越过末尾。空原件不需申请窗口。 |
| `check` / `heartbeat` | 仅 `{handle}`，成功返回 `{}`。前者不续租；后者在当前尝试仍有效时续租，不报告算法阶段。 |
| `verify`（可选） | `{handle,size,sha256}`。所有字节读完后可在计算前核对一次，成功返回 `{verified:true}`；不代替最终核验。 |
| `complete` | `{handle,size,sha256,records}`。必须已读取全部字节，报告实际大小及小写 SHA-256。提交一批符合声明的候选，允许空列表。`{received:true}` **不是持久化回执**。 |
| `fail` | `{handle,reason}`，仅接受 `invalid-input`、`input-too-large`、`invalid-result`、`interrupted`、`processor-failed`。返回 `{}`，不传原文或内部异常。 |

普通处理器只取得上述基本字段。为保持原转写模式，同身份受审清单还可声明 `context_fields`：`device_capture` 是来源是否为手机或桌面的布尔值；`scope` 是临时授权隔离标记，不能替代句柄、获取任何字节或复用上次内容。第三方不能通过声明它们获得附加权限。

`next` 之后在 Linux 连接以 NUL 开头、后接 `endpoint` 的抽象 Unix socket。必须在 5 秒窗口内以二进制发送 `key` 的 32 个解码字节，再读取恰好 `size` 字节及 EOF。Core 在实际读件和发送前分别复核资格。地址不是授权，不可另开连接复用窗口。短读、过期或失去授权后不续传。Tenon 承载控制消息，不传 Base64 原件。

每安装一个串行槽，通用处理器最多同时 8 项。离线登记在 Core 启动时读取，领取时复核启动快照。等待绑定和并发名额时不领取。默认租约 60 秒，建议每 20 秒续租；通用通道每次执行最多 30 分钟，受单调时钟和数据库租约双重限制，心跳不重置总时限。未取得资格时不得交付数据。撤权、绑定或进程变化不能追回已发出的字节；已获准的计算不是 OS 沙箱。处理器必须隔离每份素材的计算上下文，自行终止失效工作。

一次终态只接受一次提交。Core 复核输出组合、Schema、原件、账号、当前领取、授权和实际绑定后，在同一事务写入所有记录和成功状态。直接附带 `records` 的 `complete` 仍受单个 Tenon 帧（含信封和换行不超过 1 MiB）及每批最多 100 条记录限制。超限不能截断冒充成功。网络中断后通过[批次状态](../../API-Standard.md#处理任务)对账，不自动重试。停机未完成的任务由既有过期租约回收机制处理。

## 分块暂存与发布

同一份原件有大量输出时，先分块提交**候选**，最后用一次 `complete` 封存。无需变更 Tenon 传输协议或新增 HTTP 接口。短录音转写仍使用 1.0 单次提交。需要分块的处理器应同时声明 `task_protocol = "1.1"` 和非可选 `ear.task_context` 1.1 依赖，按 1.1 选择 Core；Tenon 模块的 `protocol` 仍是 `"1.0"`。旧 Core 无法提供 1.1；先更新 Core。已有执行包可按原审批流程在 1.0 与 1.1 间切换，不允许以此绕过静态包与执行包的隔离。

### 两块示例

下例假设 `call` 已绑定本次任务的 Core，`rows_a` 和 `rows_b` 是按清单构造的非空列表。只使用同一次 `accept` 的句柄。`size`、`sha256` 描述**原件**，不是分块文件。

```python
first = await call("stage", {"handle": handle, "index": 0, "records": rows_a})
last = await call("stage", {"handle": handle, "index": 1, "records": rows_b})
reply = await call(
    "complete",
    {
        "handle": handle,
        "size": size,
        "sha256": sha256,
        "chunks": 2,
        "count": len(rows_a) + len(rows_b),
        "receipt": last["receipt"],
    },
)
```

- `stage` 从整数 0 开始连续递增，返回 `{index,count,receipt}`，其中 `count` 是**当前块**条数。回执仅在当前尝试有效，不是读取许可，不用于续租。先收到本块回执再发送下一块。若仍在同一有效尝试内但响应丢失，可以用同一序号重交原块，返回原回执，不重复计数。判同按 Core 解析后、对象键排序的紧凑 UTF-8 JSON；保留数组顺序并区分布尔、整数与浮点类型。
- 可边读取边提交候选；最后必须完整读取原件，校验总字节和摘要。`complete` 的 `chunks` 和 `count` 是**全部已暂存块数、总记录数**，`receipt` 是最后一块回执。首块后不能再使用内联 `records`。成功零条使用未暂存时的 `complete` 加 `records=[]`。乱序、同序异内容、空块、回执错误、超限或非法输出会使本次失败，不发布已有部分。业务完整性由模块负责，Core 不能判断模块是否漏算了从未申报的内容。
- 每块 1–100 条，规范化的 `records` 数组不超过 512 KiB；每次尝试最多 128 块、4,096 条、8 MiB 候选和 16 MiB 渲染后正文，任一上限先到即生效。单条记录和 Tenon 帧限制不变。8 个并发槽的候选文件合计最多 64 MiB，不含文件系统开销、计算内存及发布事务的数据库开销。
- [临时文件](../../src/ear_core/processing/staging.py)只在本次尝试中由 Core 持有，位于宿主分配的私有运行目录，写入正文之前已无文件名。每块检查资格、输出组合和格式；回执不表示持久化。候选不进入记录表，不可通过 HTTP 或 App 读取。`complete` 返回 `{received:true}` 只表示候选已收齐，**不保证数据库提交成功**。最终[发布事务](../../src/ear_core/processing/worker.py)边读边检查各块摘要、输出和授权，将记录与任务终态一同提交；中途异常整批回滚。撤权与发布按数据库锁序串行化，先完成发布的历史记录不会因停用被删除。
- 成功、失败、撤权、停机或丢失资格后关闭文件；进程异常退出时由系统回收。既不持久化候选，也不提供安全擦除保证。Core 中断后若尚未提交，等待旧租约到期并标记失败；显式重试会获得新句柄，必须从块 0 重新开始。若提交结果未知，客户端查询原 `processing_id` 的状态和记录，不能自动另起批次。部署仍使用存储 v4；有 1.1 声明时旧 Core 无法解析，回退前须还原兼容登记和成品，不能直接切旧进程。

## 复现

```sh
uv run --locked python -m tests.integration.processor --tenon /path/to/tenon
```

仅使用[指定宿主](tenon.md#复现)、临时 PostgreSQL、合成字节和回环 HTTP。覆盖同服务两个提供者、授权前排队、同账号不同原件、重复票据、旧句柄、多窗原件、失败不部分发布、撤权与重启。分批验收使用 6 块共 240 条合成记录，验证中途不可见、重复回执、末块失败和跨重启显式重试。另见[暂存故障与事务测试](../../tests/test_staging.py)、[交付测试](../../tests/test_processor_delivery.py)和[任务上下文测试](../../tests/test_task_context.py)。长音频识别仍未开放。回退前停用并处理新队列、备份数据库和交付目录；旧 Core 不理解带新字段的登记，不要直接降级打开新登记数据。
