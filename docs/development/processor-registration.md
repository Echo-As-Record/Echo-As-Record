# 处理器声明与登记（P1）

这是[通用处理器设计](../design/processors.md)的第一阶段开发实现。**登记不是执行。** 对任意符合约定的单模块包，Core 可以校验、保存、展示、按账号授权、匹配首传及建立手工任务。未声明执行协议的第三方条目显示 `unavailable`，任务保持 `queued`；若要实际执行请使用[通用执行登记流程](task-context.md)。仅用于隔离开发验收，不要将未接入执行协议的包加入实际使用中的实例。

## 最小声明

在包根 `package.toml` 中声明处理器。以下例子处理未标格式的 CSV 及指定版本的传感器数据，输出结构化计数或普通文本。登记工具只读清单，不读取运行配置、不导入模块，也不执行 `./run`。若要由宿主安装，还需要实际程序并通过 Tenon 的检查和授权。

```toml
manifest_version = 1
[package]
namespace = "lab"
id = "decode"
version = "1.0.0"

[[modules]]
id = "main"
name = "合成计数"
version = "1.0.0"
protocol = "1.0"
command = ["./run"]

[modules.provides]
"lab.decode" = ["1.0"]

[modules.extensions.ear]
version = 1
role = "processor"

[modules.extensions.ear.processor]
service = "lab.decode"
version = "1.0"
inputs = [
    { type = "imu", unformatted = true, media_types = ["text/csv"] },
    { type = "imu", formats = ["lab.imu.v1", "lab.imu.v2"] },
]
outputs = [
    { type = "reading", format = "lab.reading.v1", evidence = "computed" },
    { type = "note", evidence = "observed" },
]

[[modules.extensions.ear.processor.formats]]
name = "lab.reading.v1"
template = "计数 {count}"

[modules.extensions.ear.processor.formats.definition]
type = "object"
required = ["count"]
additionalProperties = false

[modules.extensions.ear.processor.formats.definition.properties]
count = { type = "integer", minimum = 0 }
```

- `service` 和两段式 `version` 必须在本模块 `provides` 中实际声明，不是包或模块的软件版本。`permissions` 只能省略或为空；此阶段不授予其他数据读取、外发、模型或后台能力。清单只接受包根普通文件，最大 128 KiB，不跟随文件链接。
- 输入与输出的组合语义见[客户端契约](../../API-Standard.md#处理器声明与输入确认)。每类规则最多 128 组，输入按格式和媒体候选的笛卡尔积展开后合计最多 128 项。以此限制匹配和升级开销。相交规则合法，完全重复的规则或候选不合法。
- `formats` 仅定义本模块输出会用到的格式，定义使用[受限 Schema 和模板](../../CONTRIBUTING.md#记录格式)。若所有结构化格式已经登记，可以省略 `formats`，只在输出组合中引用。格式与安装在同一事务中登记；引用不存在、同名异定义或任意校验失败，整次回滚。不允许引用包外文件或执行渲染代码。

## 离线操作

在完成备份、核对独立实例、停止竞争写入并审阅包之后执行。只接受受信、稳定的本地目录；管理员审批的是声明，不是对程序身份的动态认证。与 Tenon 的安装、启用和服务许可不是同一事务。

```sh
uv run --locked python app_deploy.py register-processor ./package --config ./test.toml --approve
uv run --locked python app_deploy.py register-processor ./next --config ./test.toml --previous "$REVISION" --approve
uv run --locked python app_deploy.py withdraw "$INSTALLATION" "$CURRENT_REVISION" --config ./test.toml --confirm-all-users
```

前两条返回安装 ID 和交付修订。未改变有效声明时重复登记返回同一对值；有变更须出示当前修订。这里只登记静态能力，不以声明相同证明可执行文件相同。交付修订不能用来代替宿主的软件版本升级检查。处理器和 App 不可相互接管同名安装。

- 升级与撤下前，存在排队或执行中任务会拒绝变更。仅静态登记的处理器没有执行器；如要放弃队列，由相应账号明确停用处理器取消任务，不自动取消。旧授权修订、旧失败尝试及请求回执不能用于新交付。
- 连续升级在原安装内按账号保留旧授权与新声明的交集，不能只比较规则名或顺序。交集展开超过 512 项时拒绝本次升级，保留旧状态。新范围必须由用户明确确认，缩减后又恢复的范围也不自动授予。撤下影响所有账号；不删除已存记录、任务历史或格式，也不删除模块私有文件。重装换身份、默认停用。
- 仍使用存储 v4，无启动写入或 DDL 迁移。新处理器的声明保存在 `module_installations.definition`。`processor_access` 决定开关和执行修订；新处理器用 `module_access.scopes` 保存按安装隔离的输入条件，单独的范围修订参与对外策略修订。此列对 App 仍是外发范围，处理器输入不作为外发权限暴露。旧版 Core 不认识通用处理器，回退前应先核对并停用新增处理器、确认无在途任务并备份，不在旧版中重新登记其身份。
- 只有转写 0.1.0 的旧开关需要[内置处理器切换](task-context.md#内置处理器切换)。从 0.2.0 切换到 0.3.0 使用 `register-processor --previous`，必须显式提供[已批准的整包指纹](task-context.md#整包证明)。新库不预装任何模块，转写首次安装仍须核验[受限成品](https://github.com/Echo-As-Record/ear-speech/blob/9bace52aa32a17dc729ced6beaedc16cb8495cb2/README.md)。不允许以任何角色借用[退役身份](../../src/ear_core/processing/registry.py)。

## 从实例撤下处理器

`withdraw` 是 **Ear 离线登记操作**，不是用户停用，也不是 Tenon 卸载。只想暂停使用时由该账号停用，不要执行全局撤下。仅从 Tenon 卸载不会通知 Core；只要登记和用户开关仍在，匹配的新收件仍可能排队。

1. 明确告知所有受影响账号：撤下会移除该安装和全部账号的使用授权。确认安装 ID 和当前交付 `app_revision`，不是用户的 `policy_revision`。停止新收件和手工发起，待所有账号的任务结束；若要取消，需相应用户明确停用。停止宿主及其他写入者，备份数据库、原件、宿主状态、配置和包。
2. 使用上节的 `withdraw` 命令并显式传入 `--confirm-all-users`。任何账号还有 `queued` 或 `running` 任务、安装或修订已变化，都拒绝撤下。失败时先停下核对，不继续卸载。转写 0.2.0 和 0.3.0 的完整任务登记均适用，不要求先升级到整包证明。未切换的 0.1.0 旧开关和退役身份仍不接受普通撤下。
3. 成功后重新导出 `requirements`，审阅所有消费者和同名提供者，按实际需要更新 Tenon 的补充依赖和许可，最后再核对包名、依赖影响并卸载。两边没有跨系统事务；中途失败时保持停写并对账，不能为恢复服务而直接复用原证明或重放未确认的操作。该命令不会删除宿主程序、配置或模块私有数据。
4. 核对目录与历史。原件、记录、格式和批次按原身份保存；历史任务按 `processing_id` 查询。重装须对受支持的新成品重新暂存和审批，安装身份更新、全部账号默认停用，不能沿用旧策略、旧交付证明或补扫历史。

## 验收

运行[数据库和 HTTP 验收](../../README.md#先跑一次完整验收)。[声明测试](../../tests/test_declarations.py)覆盖纯解析和历史兼容快照，[范围测试](../../tests/test_input_grants.py)验证交集和通配语义，[第三方登记测试](../../tests/test_processor_registration.py)使用临时 PostgreSQL 和 HTTP 测试客户端。测试直接调用 Core 内部领取及提交方法模拟结果，只验证准入与批次一致性，另见[声音包撤下与重装测试](../../tests/test_speech_withdraw.py)。实际 RPC 验收见[通用任务联调](task-context.md#复现)。
