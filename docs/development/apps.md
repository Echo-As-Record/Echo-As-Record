# 开发 Eupho 应用：从接收请求到访问公共记录

要实际改一个页面，先看[清单业务](../developer/app.md)和[页面绑定](../developer/ui.md)。这里定义 Core 与 App **进程之间**的协议。客户端使用 [HTTP 应用接口](../../API-Standard.md#功能模块与应用)，不直连 Tenon。安装和服务许可见 [Tenon 操作指南](tenon.md)，设计依据见 [D035](../DECISIONS.md#d035-应用调用直接交付受保护操作单独准入)。

## 先判断应用是否需要回调

只管理自身文档的应用，提供 `eupho.app` 2.0 即可。Core 消费该服务。应用不需要 `eupho.context`、登录令牌、数据库凭据或额外 HTTP 端口。即使用户已经向这个应用授予读取公共记录的权限，一次普通保存也不因此获得读取资格。

```toml
[modules.provides]
"eupho.app" = ["2.0"]
```

只有需要向 Core 请求受保护能力的应用才增加相应依赖和服务许可。例如，[网关测试应用](../../tests/fixtures/app/package.toml)还消费 `eupho.context` 3.0，演示读取和短期委派。Tenon 服务许可决定能否路由，用户授权和方法声明决定能否访问数据。它们都不能替代进程或文件系统隔离。

**从旧包迁移**：Core 自 0.10.0 起使用新的应用服务主版本。`ear.app` 1.x 的 `call({user_context})` 和 `ear.context` 2.x 的 `resolve` 不再提供；不能只改版本号。更新接收逻辑、清单和服务许可，保留原 Module ID 和私有数据。新旧 Core、App 需按配套版本验收；旧客户端基础数据兼容开关不提供 App 协议转换。Core 0.12.0 的服务改名另需[显式升级到 v7](../../README.md#已有重写库的显式升级)，不改变现有 HTTP 调用信封。

## 从绑定到在线目录

通过 [标准服务](role-services.md) 发现获准的 App 后，Core 向该绑定调用 `describe({})`。应用先检查 Tenon 提供的真实调用者是 `eupho.core.main`，只返回下列字段。身份与软件版本来自宿主，不从描述中读取，也不由应用主动注册。

| 字段 | 约定 |
|---|---|
| `pages` | 必填 `default`，可另给 `desktop`、`phone`。值是 JSON 页面，不是路径。每页最多 128 KiB，平台变体的操作语义一致。 |
| `exports` | 逻辑 `service`、`version`、`methods`、方法到操作槽的 `slots` 和可选的 `needs`。页面调用与方法一一对应，不用业务服务名选择 Tenon 提供者。 |
| `requested_permissions` | 可能申请的权限，不代表已经获准。每个方法的 `needs.permissions` 必须是其子集。 |
| `egress_scopes` | 外发范围；`data.egress` 需要明确的范围，方法以 `needs.scope_ids` 引用。没有则传空数组。 |
| `settings` | 可省略。[个人业务设置声明](role-services.md#个人业务设置声明)，仅声明规则和默认值，不含用户值。 |
| `icon_base64` | 可省略。标准 Base64 编码的静态 PNG，解码后最多 128 KiB，宽高各不超过 512。客户端仍需安全解码。 |

参见 [页面 Schema](../../contracts/ui/page.schema.json)、[HTTP 调用 Schema](../../contracts/ui/call.schema.json)、[语义校验](../../src/eupho_core/gateway/ui.py)和[探针页面](../../tests/fixtures/app/probe.page.json)。

[目录](../../src/eupho_core/modules/catalog.py)核验角色和历史授权上限，提交时确认绑定仍然有效。`app_revision` 是[契约指纹](../../src/eupho_core/modules/description.py)，对象键排序，数组保留顺序，图标按解码字节统一编码；实例、绑定和个人授权不参与。每次准入另建独立运行代，换绑或短暂角色冲突后，旧句柄和在途响应不能归入新的运行代，即使契约指纹未变。

设置声明参与 `app_revision`，用户修改自己的设置不会改变应用指纹或授权修订。未声明设置的应用维持原指纹计算与调用形式。

## 只读日期列表

统计等只读页面使用 `requires: ["dated_list", "readonly_list"]`。仅实现和导出 `index`、`load` 两个操作槽；页面 `actions`、`List.edit` 和 `List.operations` 都为 `[]`，不声明生成操作。`List.bind` 直接指向 `document.source` 与 `document.list_field` 拼成的数据路径，例如 `data.load.sheet.items`。客户端不生成草稿，不展示写操作；不认识 `readonly_list` 时不要加载该页面，也不能更换变体绕过。只读页面不授予读取 Core 记录的权限。

## 一次业务调用

用户点击保存时，Core 先检查会话、应用启用状态、契约指纹、导出方法和用户授权。通过后只向已选定的绑定发送一次 `eupho.app.call`。下面是 App 收到的 `arguments` 示例，不是客户端请求体：

```json
{
  "subject": "019b0000-0000-7000-8000-000000000001",
  "service": "example.daylist",
  "version": "1.0",
  "method": "put",
  "input": {
    "date": "2026-12-25",
    "id": "019b0000-0000-7000-8000-000000000002",
    "base_revision": null,
    "items": [],
    "request_id": "019b0000-0000-7000-8000-000000000003"
  }
}
```

- `subject` 是 Core 分给这个应用和账号的私有分区标识。按它隔离文档和幂等回执。它不是凭据，不能用它请求公共记录，也不能从 `input` 中另选身份。
- `service`、`version`、`method` 描述应用自己的业务方法；这里的 `1.0` 不是 `eupho.app` 的版本。`input` 对应客户端的业务参数。应用负责自身字段校验、文档修订、去重与提交，不把账号验证委托给页面。
- 若应用声明了 `settings`，Core 在每次调用开始时另在顶层提供 `settings` 完整值快照。它不属于 `input`，不含设置修订；执行期间的设置变更只影响后续调用。设置不是凭据，也不能代替权限声明或用户授权。
- 返回 `{"status":200,"body":{…}}` 或 `202` 和业务对象。禁止返回分区、令牌、句柄或内部诊断。Core 只把业务对象交给原会话，检查响应结构、运行代和会话是否仍有效。普通调用不创建回调句柄，也不要求对端回传已收到的参数。整个网关最多 32 个在途调用，含无回调的调用。

**撤权不回滚已经准入的操作。** 例如 A 保存时 B 在另一台设备停用应用，已经交付的保存仍可完成；下一次调用会被拒绝。若原会话已失效，或回复来自失效的运行代，Core 不交付结果。这不证明应用没有提交。超时或中断先核对状态，不自动换号重试。

## 按需访问 Core

仅当本次方法在 `needs` 声明 `records.read` 且用户已经同意，`call` 才额外附上 `user_context`。应用可以不使用它。使用时通过获准的 `eupho.context` 3.0 绑定回调，派生调用的 `parent_id` 为原 `tenon.invoke` 编号。句柄最多 10 秒，原调用结束即释放，不落盘、不转交其他应用。

[网关](../../src/eupho_core/gateway/calls.py)逐次检查真实调用模块、运行代、期限、会话和当前授权。首次获准的回调锁定 Tenon 根据连接提供的运行实例，不接受业务参数自报实例。重新授权不会使旧句柄复活。一次记录读取准入后，策略收窄影响下一次读取；交付查询结果前仍检查原会话、运行代、句柄和期限，普通读取和委派读取均如此。

| 方法 | 作用 |
|---|---|
| `read_records({user_context, filter})` | 只读本人记录，每页最多 20 条；不提供原件或外发能力。 |
| `begin_task({user_context, task_id, start, end})` | 仅 `generate`，至多成功委派一次。日期及其时区必须与用户发起的自然日窗口一致，返回 `task_context`。 |
| `end_task({user_context, task_id})` | 一次性检查委派的最终资格。业务写入仍由应用负责，没有跨库事务。 |
| `release_task({user_context, task_id})` | 放弃委派。原实例可在撤权后释放仍有效的委派，不获得任何新数据。 |

委派后以 `task_context` 的值作为后续 `user_context`，并附相同 `task_id`。读取须使用原起止时间，只可再给分页和方向参数；不能扩大窗口。最多 64 项、每项最长 120 秒，不能用来启动新的后台工作。普通读写无须实现这组方法。

## 隔离验收

按[联调说明](tenon.md#复现)运行 `tests.integration.app`。该[测试探针](../../tests/fixtures/app/probe.py)包含故障注入，只用于验证普通、受保护两类调用及委派，不是产品应用。实测[三模块模板](../developer/testing.md)时分别选 `example.samples.daylist`（无回调）和 `example.samples.record_count`（受保护读取）。模拟客户端不等于 Desktop 或 Phone 真机验收。
