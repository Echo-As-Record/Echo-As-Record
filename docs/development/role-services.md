# Eupho 标准业务服务

第一次编写模块请从[作者指南](../developer/README.md)开始。这里说明模块如何被发现、怎样通过准入以及处理器如何声明能力。应用描述与调用见[应用协议](apps.md)，处理器执行见[任务协议](live-tasks.md)，宿主命令见[Tenon 接入](tenon.md)。客户端只依赖[公开 HTTP 契约](../../API-Standard.md#目录与授权)。

## 服务与实例身份

Core 只绑定下表的 `eupho.*` 服务。核对清单、实际调用方 `eupho.core.main` 及服务双方的提供、消费许可；有回调时另核对反向绑定与许可。Core、处理器与 App 必须在各自模块声明 `pipe = true`，不增加单独的 Pipe 许可。按[源码安装说明](tenon.md#源码安装与更新)核对来源、指纹、配置和实际在线目录，不能只看进程是否启动。

HTTP 兼容通道不改变 Tenon 绑定和服务版本。第三方模块使用自己的 Module ID；[重建实例](dev0-2.md#切换到新实例)后，即便程序和 Module ID 不变，也要重新确认服务许可、业务准入和本人授权。

## 如何识别一个功能模块

Tenon 按包管理程序，按模块管理启停、配置和服务许可。Core 只消费[清单](../../package.toml)中可选服务的获准绑定，不扫描其他模块的安装目录，也不要求模块另向 Core 注册。

| 服务入口 | 角色 | 当前边界 |
|---|---|---|
| `eupho.processor` | 处理器 | 2.0，`describe` 与 `start`，反调 `eupho.task_context` 4.1（兼容最低 4.0） |
| `eupho.app` | 应用 | 3.0，`describe`、`get_frontend` 与 `call`。普通方法直接接收本次输入；仅需要读取记录时反调 `eupho.context` 3.0 |
| `eupho.collector` | 采集器 | 1.0，只识别角色，不开放写入通道 |

同一个 Module ID 只能有一种角色。实现同一服务的多个版本不增加角色；其他非角色服务不受影响。若当前可见的多种角色指向同一模块，拒绝该模块的业务接入，不能根据出现顺序任选一个。宿主不会向消费者透露未获准的服务，因此这不是对提供者全部声明的审计。Core 自身的 `eupho.core.main` 不能作为处理器或应用接入。一个包内需要多个角色时分别交付多个模块。

Module ID、软件版本、名称和描述来自宿主绑定；`version` 是所选的服务版本，`provider_version` 才是记录来源所需的软件版本。缺少后者不接纳该处理器或 App。名称和说明仅用于展示。业务返回值不能指定身份、版本或 `role`。包内完整性由 Tenon 管理。不要把可选的软件包指纹、服务可见性或显示名当成账号授权。

## 个人业务设置声明

`eupho.processor` 和 `eupho.app` 的 `describe` 可在顶层增加 `settings`。它只描述**本模块的个人业务偏好**，不是部署配置、凭据、权限、服务路由或待执行代码。没有设置时省略整个字段，不传 `null`。声明中不能包含任何个人值。[设置指南](../developer/settings.md)说明如何使用独立快照。结构示例见[模块个人设置](../../API-Standard.md#模块个人设置)的 `settings_schema`。

- 只接受 `type: "object"`、`properties` 和显式布尔 `additionalProperties: false` 三个顶层键。1–32 个字段，名称为最长 64 字符的小写蛇形标识符，与方法名语法相同。控制字段、账号、分区、凭据、授权及原型相关名称保留，完整清单见[校验器](../../src/eupho_core/modules/settings.py)。
- 每个字段必填 `type`、`title`（1–128 字符）、`default`，可选 `description`（1–512 字符）、`enum`（1–32 个不重复候选）。标题、说明不能全为空白。默认值及候选都须符合该项类型和全部约束，默认值须属于已声明的枚举。
- `boolean` 只接受布尔值。`integer` 只接受整数，不接受浮点数、布尔值或数字字符串；`number` 接受整数或有限浮点数。整数绝对值至多 `2^53-1`。仅数值项可用同类型的 `minimum`、`maximum`，边界包含在内。
- `string` 最长 1024 个 Unicode 码点，可设 `minLength`、`maxLength`（0–1024 的整数）。禁止 NUL、嵌套、显式 `null` 和其他关键字。声明最多 16 KiB，完整值（含默认对象）最多 8 KiB；均按紧凑、非 ASCII 字符不转义的 UTF-8 JSON 计量。

准入按对象键排序、数组顺序保留的完整声明识别变化。声明改变或撤下时作废旧值，不隐式迁移或恢复。设置保存不改变授权，不产生任务。仅声明过设置的模块会在 `start` 或 `call` 的顶层收到 `settings` 快照；不得把它当授权依据，不能写入诊断日志。未声明时不改变原消息和应用契约指纹。

## 处理器描述

处理器在 Ready 前确定业务能力，能力改变需重启对应模块。消费者在发现新绑定后，向该绑定调用 `describe`，参数严格为 `{}`。没有任务票据、用户身份、原件或访问凭据。对同一绑定只需探测一次；调用完成后重新核对绑定和角色，迟到结果不得沿用到新实例。调用失败或返回值无效只影响该提供者。`Ready` 本身不代表业务接入成功。

[无 SDK 双文件夹具](../../tests/fixtures/description/)的示例返回值如下。三个数组均必填；除可选的 `settings` 外，不接受其他顶层字段。

```json
{
  "inputs": [{"type":"imu", "unformatted":true}],
  "outputs": [{"type":"reading", "format":"lab.reading.v1", "evidence":"computed"}],
  "formats": [{
    "name":"lab.reading.v1",
    "definition": {
      "type":"object",
      "properties":{"count":{"type":"integer", "minimum":0}},
      "required":["count"],
      "additionalProperties":false
    },
    "template":"计数 {count}"
  }]
}
```

- `inputs`：1–128 组，只按 `type`、`formats` 或 `unformatted`、`media_types` 匹配。组间或、组内且；省略格式限制不限格式，`unformatted=true` 仅匹配无格式原件，与 `formats` 互斥。每个候选列表非空且不得重复；格式和媒体类型组合展开后总计至多 128 项，规则重复按无序候选集合判断。时长、大小、编码等处理限制不作匹配字段。
- `outputs`：1–128 个完整的 `(type, format, evidence)` 组合。纯文本的 `format` 省略或为 `null`；不得声明 `base` 或 `user_stated`。允许的证据性质是 `observed`、`computed`、`inferred`，不能交叉拼接不同组合。
- `formats`：必须为每个不同的结构化输出格式提供且只提供一份完整定义与文本模板，包括其他模块已经登记过的格式；禁止未使用的定义。纯文本处理器传 `[]`。结构约束见[记录格式](../developer/processor.md#格式约束)。

Core 验证整份描述后，才可在事务中逐一核对格式。相同名称、定义和模板可复用，比较对象时忽略键顺序；不同定义或模板即拒绝整份描述，不留下部分新增格式，不覆盖历史。格式按名称排序登记，避免并发接入时以不同顺序争用。名称由模块开发者自行约定，更改定义须换新标识。卸载不删除格式。业务接入或提供者下线都不应修改原件或删除历史记录。

## 内存发现目录

[处理器目录](../../src/eupho_core/processing/discovery.py)与[应用目录](../../src/eupho_core/modules/catalog.py)跟踪当前连接的服务快照。绑定消失、角色冲突或停用时立即作废旧运行代；即便两个通知紧邻、最终又出现相同绑定，也不能复活旧资格。处理器和 App 各最多同时探测 8 项，失败项不因无关快照变化自动重试。停机先摘除可见项，取消尚在等待 RPC 的探测，等待已开始的数据库工作退出。

### 绑定通过准入才可见

1. 检查描述和[持久角色](../../src/eupho_core/role_storage.py)，不得跨角色接管同名模块。处理器核对输出格式；App 核对 `frontend`、`exports` 与权限声明。`exports: {}` 允许空应用启动，不授予任何业务调用。Core 在当前绑定上通过 `get_frontend` 逐入口接收 ZIP，核对长度、摘要和[归档结构](../../src/eupho_core/modules/bundles.py)；任一入口失败都不发布该 App。
2. 在准入事务中按各账号的历史上限收窄范围，与首次批准互斥；不得凭新描述扩大权限。仅离线不撤权，离线时用户仍可[撤销保留的授权](dev0-2.md#操作与并发)。
3. 提交前复核本轮绑定，提交成功且仍有效才发布目录项。冲突、锁超时或等待中失效时不发布，不记录内部诊断或业务回复。宿主和数据库没有跨进程事务，随后失联不会删除已合法登记的格式。

Tenon 的 `Ready` 不代表已通过业务准入，进入目录也不是用户授权或客户端页面就绪。普通 App 在交付前核验本次操作，后续受保护调用单独核验；处理器领取时冻结本次授权，读取和提交按本次执行资格核验。两者的权限生效时点不可互换。

## 任务终态

没有在线绑定时不为该处理器派单。领取时固定本次设置和授权，成功路径按顺序逐条调用 `emit({handle,record})`，收到 `{"received":true}` 后才交下一条，不能并发或重放。`complete` 必交完整原件回执，只有[部分成功](live-tasks.md#部分成功)另带 `coverage`，不带结果数组；零条成功也要核验。打回、失败或中断不发布部分候选。详见[任务协议](live-tasks.md#处理器协议与回调)。历史不依赖服务继续在线。

## 复现

按[Tenon 接入说明](tenon.md#复现)运行 `capabilities`。该[专用探针](../../tests/integration/capabilities.py)验证描述、双账号隔离、离线撤权和换绑，不调用 `start`，不证明任务执行成功。[契约测试](../../tests/test_capabilities.py)另用隔离 PostgreSQL 验证格式冲突、回滚和事务边界。
