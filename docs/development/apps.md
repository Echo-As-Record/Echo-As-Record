# App 服务、账号授权和网关

本文是 Core `0.9.0` 开发分支的应用作者指南，不表示已切换现网。客户端请按 [dev0-2 HTTP 契约](../../API-Standard.md#功能模块与应用)接入。EarRecorder 和 EAR Desktop 均通过验收后才安排现网切换。

Core 只消费 Tenon 当前获准的 `ear.app` 1.0 绑定，不读应用包、安装目录或交付证明。App 必须依赖 `ear.context` 2.0。应用的逻辑服务名即使相同，也不会让两个模块互相接管调用。这里的[合成探针](../../tests/fixtures/app/probe.py)只用于测试，并非预装应用。

## 从绑定到在线目录

1. [清单](../../tests/fixtures/app/package.toml)声明标准服务与必要依赖。管理员独立核对成品、入口、权限和版本，用 Tenon `inspect` 的获批指纹执行 `install --approve --expected-fingerprint …`。授予 App 提供 `ear.app`、消费 `ear.context` 的许可，Core 则相反。不需要向 Core 登记，也不必按具体应用修改其依赖。
2. [应用目录](../../src/ear_core/modules/catalog.py)仅向当前可见且无其他 Ear 角色冲突的候选调用 `describe({})`。模块 ID、名称、描述和软件版本来自宿主。Core 拒绝跨角色接管、退役身份和无效描述。单个应用不可用不会阻止其他应用接入。
3. 结构校验通过后，在一个事务中核对持久角色、收窄各账号原有授权。绑定仍有效才发布到在线目录。**应用内容与本次运行资格分开判断**：

   - `app_revision` 是 64 个小写十六进制字符的内容指纹。Core 对模块 ID、模块软件版本及校验后的完整描述（全部页面、导出与方法要求、申请权限、完整外发范围和图标）计算带域分隔的 SHA-256。JSON 使用紧凑 UTF-8、对象键排序、保留数组顺序，PNG 按实际字节统一编码。客户端只比较相等，不自行推算。进程、绑定和个人授权不参与计算。重启后内容未变，可用原指纹发起新请求；同版本改变页面或权限等内容也会改变指纹。
   - 每次准入另有独立、随机的内部运行代。即使服务绑定 ID 和指纹都相同，重启或短暂角色冲突后，旧批准表单、临时句柄和在途调用都不能转交新一代。已保留的本人授权不因此自动撤销，重新批准前须读取当前在线项。

### `describe` 返回值

只接受下列字段。完整例子见[探针描述](../../tests/fixtures/app/probe.py)和[示例页面](../../tests/fixtures/app/probe.page.json)。

| 字段 | 内容 |
|---|---|
| `pages` | 必填 `default`，可另给 `desktop`、`phone`。值是实际 JSON 页面，不是文件名或地址。每页最多 128 KiB，不同变体动作语义必须一致。 |
| `exports` | 每项含逻辑 `service`、`version`、`methods`、`slots`，可给按方法的 `needs`。方法、槽位和页面路由必须一一对应。逻辑名称只解释业务，不参与宿主选路。 |
| `requested_permissions` | 可能申请的能力上限，不代表实际授权。`needs.permissions` 必须是其子集。 |
| `egress_scopes` | 每项含 `id`、`target`、`purpose`、`categories`；使用 `data.egress` 必须声明范围，方法通过 `needs.scope_ids` 指定所需子集。无范围时用空数组。 |
| `icon_base64` | 可省略。标准 Base64 编码的静态 PNG，解码后最多 128 KiB。核对块类型、CRC 和最大 512×512 尺寸；客户端仍须安全解码。 |

页面与请求遵循 [Page Schema](../../contracts/ui/page.schema.json)、[Call Schema](../../contracts/ui/call.schema.json)及[语义校验](../../src/ear_core/gateway/ui.py)。应用不得指定账号、会话、绑定、私有分区或其他宿主字段。

## 在线功能与本人授权

先在认证前[核对 `/info`](../../API-Standard.md#服务信息与版本选择)。以下路径均以 `/api/dev0-2` 为前缀，要求用户认证。在线目录和我的授权都按 `role` 区分 `app` 与 `processor`；下文只讲 `app`。

- `GET /modules` 只列已通过准入的在线模块。App 默认未启用，`enabled` 与实际授予的权限是不同条件。`GET /modules/{module_id}/resources/{app_revision}/{key}` 返回 `icon` 或指定变体的页面；图标可在启用前查看，页面需要启用。
- `PUT /users/me/module-grants/{module_id}` 将在线项的 `policy_revision` 原样填入请求体 `base_policy_revision`，同时提交 `enabled`、完整 `granted_permissions` 和 `granted_scope_ids`。省略范围表示清空。响应如同在线目录项，完整外发范围从 `granted_scopes` 读取；写入时才提交对应的 ID 列表。停用只能保留或缩减已有授权，不能借停用扩权。升级时不自动授予新能力；同名外发范围的目标、用途或类别变化即失去该范围。失去最后一个范围时同时移除外发权限。
- `GET /users/me/module-grants` 列出本人已启用或仍保留授权的应用，包括离线项。`granted_scopes` 提供完整的已批准外发范围。`DELETE /users/me/module-grants/{module_id}?base_policy_revision=…` 使用**该列表**的 `policy_revision`，成功返回 `204`。撤销清空权限和范围并停用，不删除应用私有数据，也不改变该用户在该模块内的 `subject`。两种列表的修订不可互换；冲突时重新读取并由用户决定。

## 一次业务调用

```text
客户端 → Core   POST /app-calls：app_id、app_revision、service、version、method、arguments
Core  → App    当前 ear.app 绑定的 call({user_context})
App   → Core   ear.context.resolve({user_context})，tenon.call 携带原 invoke 的 parent_id
Core  → App    {subject, input, service, version, method}
App   → Core   可选 read_records({user_context, filter})
App   → Core   {status, body}，Core 复核后将业务对象返回客户端
```

[网关](../../src/ear_core/gateway/calls.py)先检查账号会话、版本、导出、用户授权及方法要求。缺少能力时，`403` 可带 `permission_request`，客户端须核对在线目录后再请求用户授权。写操作要有 UUIDv7 `request_id`，业务 `base_revision` 来自应用自己的文档，不能拿应用内容指纹 `app_revision` 或授权的 `policy_revision` 代替。超时或策略冲突不代表远端未写入；先读回，不换标识盲目重试。见[请求与权限提示示例](../../API-Standard.md#应用调用及按需询问)。

随机 `user_context` 最长 10 秒、最多 32 个在途。`resolve` 只能成功一次，核对真实调用模块和绑定并锁定运行实例。应用须按 `subject` 隔离私有状态，不能把句柄、分区或会话交给客户端。`read_records` 只查询本人记录，每页最多 20 条，要求方法声明且本人授予 `records.read`。会话、授权修订、运行实例或绑定失效后，后续受保护调用不再有效。

用户触发的 `generate` 可用 `begin_task({user_context,task_id,start,end})` 申请一次短期委派。时间窗必须对应页面参数的当地日期与时区。使用返回的 `task_context` 作为后续 `user_context`，并附相同的 `task_id`；`read_records` 不得越过该窗口。`end_task` 一次性复核最终资格；放弃时 `release_task` 只释放资格，不授予数据访问。最多 64 个委派，每个最长 120 秒。它不是永久后台授权，也不使应用写入与 Core 跨库原子化。服务许可不是操作系统沙箱；本阶段没有提供模型或外发代理。

## 隔离验收

按 [Tenon 联调说明](tenon.md)准备固定修订的宿主、Python 和独立 PostgreSQL。以非 root 账号在服务端仓库根执行：

```sh
uv sync --locked
uv run --locked python -m tests.integration.app --tenon /path/to/tenon
```

[联调驱动](../../tests/integration/app.py)创建临时实例并用回环 HTTP 验证双账号隔离、声明式页面、按需授权、撤权、故障与换绑、离线撤销、重启后私有标记和同名逻辑服务的独立路由。探针含故障注入，只能在隔离环境运行。它不代表客户端渲染或真实应用验收。
