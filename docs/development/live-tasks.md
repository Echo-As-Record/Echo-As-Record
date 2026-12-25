# dev0-2 处理器任务：首次收件与绑定失效

Core 0.9.0 在 Tenon 下运行真实处理器调度器。单独启动 HTTP 时没有服务绑定，只保存原件与基础记录，不创建离线队列。操作示例见[本机联调](tenon.md)。

## 任务属于哪一次服务

[处理器授权](dev0-2.md)可以跨重启保留；一次执行的资格不可以。Core 对完成业务准入的每个绑定创建一个 [LiveRun](../../src/ear_core/processing/live_tasks.py)。必须由同一 Core 管理运行根；每次重新准入都创建新对象，不能以相同的 Module ID 或版本重用旧对象。`run_id` 是 Core 为这一轮生成的内部标记，不是安装身份、宿主绑定、用户凭据或处理批次 ID，不进业务消息和客户端任务模型。

1. 首次收件只考虑当时可用的处理器。每次请求冻结候选集合，事务内复查绑定、声明、本人开关和输入范围。没有合格处理器也保存原件和基础记录；同一处理器多条规则同时命中仍只创建一份任务。
2. [收件事务](../../src/ear_core/raw_data/storage.py)只有在新建原件行时才调用所选入队逻辑。原件元数据、基础记录与任务一起提交或回滚。同 ID 重传、授权、安装、重新绑定和重启均不创建补算任务。主动重处理另走明确的用户请求。
3. 领取只选择本轮的排队任务，复核同一原件、账号、策略修订、软件版本和输入范围。过期策略不能用于新尝试；同一任务的并发领取至多一次成功。领取只代表取得临时尝试资格，并不代替后续的读取、续租或结果提交检查。
4. 失去服务时停止接受这轮的新工作，并调用 `retire`。排队项转为 `cancelled`，运行项转为 `failed`、`failure=interrupted`，撤销领取标记和租约。清理与收件按本轮互斥，覆盖已插入、未提交的任务。只处理这一轮，不能清掉同一模块重新准入后的新工作。
5. 异常退出后必须先确认旧写者全部退出。新 Core 在开放收件和准入前调用 `recover_interrupted`，只终止带标记且未完成的任务，不恢复原队列。终态记录不改写。绑定丢失或重启后的旧结果不得转交新实例。

## 打回与成功发布

由 Core 执行[终态事务与历史投影](../../src/ear_core/processing/outcomes.py)。处理器可以在读完整件之前打回不支持的输入。Core 按当前账号、运行、模块、软件版本、原件、授权修订、单次领取与租约复核，不能把旧回复给新尝试。打回时关闭本次暂存文件，不能附带记录；已提交终态不允许被迟到的成功、打回或重启覆盖。

| 结果 | 状态 | 记录数 | 说明 |
|---|---|---|---|
| 处理器正常打回 | `rejected` | `null` | `rejection` 含原因和说明；`failure` 为空，不重试、不转派 |
| 正常执行但没有产出 | `succeeded` | `0` | 仍须核验完整输入回执 |
| 执行中失联 | `failed` | `null` | `failure=interrupted` |
| 排队时失联 | `cancelled` | `null` | 未开始执行 |

`reason` 是模块定义的稳定标识，最多 64 个 ASCII 字符，小写字母开头，其余为小写字母和数字，可用单个连字符或下划线分段。`message` 为 1–256 个字符的非空白单行纯文本，不允许控制字符或隐藏格式符。模块作者只能返回面向用户的说明，不得包括原件片段、凭据、内部路径、异常详情或隐私。结构检查不能判断内容是否泄密，客户端应按纯文本展示。

```json
{"reason":"unsupported-layout","message":"暂不支持这种采样布局。"}
```

成功与打回竞争时只有一个事务可以结束任务。成功发布前核对完整输出组合、模板、输入回执和限额。未验证输入时不得成功提交。历史仅限本人，无须模块仍在线；不得暴露内部运行标记、领取令牌和策略修订。见[终态测试](../../tests/test_live_outcomes.py)。

## 处理器协议与回调

模块提供 `ear.processor` 1.0，必要依赖 `ear.task_context` 2.0；Core 反向声明为可选消费者。两向各自需要管理员批准提供和消费。只使用当前绑定，不指定其他账号、来源或设备。Tenon 管理程序交付，业务服务不再接收扩展表、离线登记证明、用户令牌或文件路径。

1. Core 调用 `describe({})`，按[准入规则](role-services.md)验证能力。每个提供者至多一项正在分配或执行的任务，Core 合计最多 8 项。
2. Core 调用 `start({ticket})`。目标以本次调用为父，反调 `accept({ticket})` 一次。Core 对照绑定、宿主生成的真实调用模块及运行实例、领取与有效授权，返回 `handle`、`type`、`format`、`media_type`、`started_at`、`ended_at`、`timezone`、`file_size_bytes`。不提供跨任务关联标记或是否由设备采集。处理器应答 `{"accepted":true}` 后异步执行；后续回调使用 `handle`，限定同一实例。不得转交票据、窗口或句柄。
3. 按 `next({handle,offset})` 顺序获得单次 Linux 抽象套接字窗口 `{endpoint,key,size}`。连接地址为零字节前缀加 endpoint，发送 key 的 32 字节十六进制解码值，再精确接收 size 个字节并确认 EOF。每窗至多 1 MiB，5 秒内完成。`check({handle})` 只复核，`heartbeat({handle})` 续租至多 60 秒，不突破 30 分钟总期限。等待数据库锁之后重新检查有效期。
4. 可以先 `verify({handle,size,sha256})`（返回 `{"verified":true}`），或直接在 `complete` 交付原件的实际长度及 SHA-256 小写摘要。内联结果为 `complete({handle,size,sha256,records})`，包括成功零条。分块用 `stage({handle,index,records})`，从零连续提交，每块取得 `{index,count,receipt}`；最终改用 `complete({handle,size,sha256,chunks,count,receipt})`，携带末块回执。两种提交方式不可混用。
5. 不适用的输入用 `reject({handle,reason,message})`；计算或基础设施故障用 `fail({handle,reason})`，例如 `processor-failed`、`invalid-result`、`interrupted`。`complete` 和 `reject` 返回 `{"received":true}` 仅表示已收悉；结果未知时不得补发第二种终态，用户通过历史核对。

处理器无权直接领取或指定数据。客户端仅以本人身份查询 `GET /api/dev0-2/processing/{processing_id}` 或 `GET /api/dev0-2/processing`（返回 `items`、`next_cursor`，按 `raw_data_id`、`processor` 筛选后取 `limit=1` 得最新创建批次）。`POST /api/dev0-2/processing` 使用 `raw_data_id`、`processor`、`request_id`、在线项 `policy_revision` 和 `retry_processing_id`。`null` 表示新批次，只有同一模块及软件版本、同一有效授权下的新通道失败批次可显式重试；打回不是失败。相同请求超时重发不产生第二次执行，换绑先重读，不自动重发旧意图。

## 分块暂存与发布

单次内联至多 100 条，仍受控制帧 1 MiB 总长限制。每块 1–100 条，序列化不超过 512 KiB；单次尝试最多 128 块、4096 条、8 MiB 候选、16 MiB 渲染正文。重复提交相同索引、相同内容只取回同一回执；冲突、跳号、末块回执错误、混交内联结果或篡改来源均不得产生部分结果。匿名暂存文件只属于一次领取，关停、打回、失败、撤权或超时后关闭。不提供跨进程续算，历史编辑不被新批次覆盖。

## 切换和验证

`migrate_live_tasks` 必须由完整升级事务在处理器授权回填之后调用。不允许向未迁移的旧库启用新队列，或仅提交局部步骤后运行旧服务。迁移不为历史任务猜测绑定，保留任务、记录和外键。只有部署者完成备份恢复和双方客户端验收后才可切换，详见[客户端迁移](dev0-2.md)。

运行 `uv run --locked python -m tests.integration.server`，其中的[专项测试](../../tests/test_live_tasks.py)通过临时 PostgreSQL 和合成文件验证并发领取、换绑、失联时正在提交的收件、回滚、跨账号范围和崩溃恢复。绑定有效性由可控信号模拟，不等同于实际处理器运行、数据交付或硬件推理。


`uv run --locked python -m tests.integration.live_processor --tenon /path/to/tenon` 使用真实宿主和[隔离验收包](../../tests/integration/standard_core.py)验证回调与任务。测试只使用临时集群和回环 HTTP，拒绝已有运行目录。验收包的初始化命令不是部署或迁移命令。
