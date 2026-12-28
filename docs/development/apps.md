# Eupho App 3.0：提供前端与业务方法

本页定义 Core 0.16.0 与应用进程之间的契约。客户端只调用 [HTTP dev0-3](../../API-Standard.md#应用授权与资源)，页面只使用 [JavaScript Bridge 候选接口](../proposals/webview.md#w5-javascript-bridge)。先跑[空应用](../developer/getting-started.md)，再看 [Records 的业务实现](../developer/app.md)。旧版 [2.0 协议](https://github.com/eupho-project/eupho-server/blob/9fad7392b5b5bb466d658329bd74583079ad1466/docs/development/apps.md)不适用于本分支。

## 先判断应用是否需要回调

应用模块声明 `pipe = true`，提供 `eupho.app` 3.0，由 Core 消费。不需要单独注册、HTTP 端口或用户凭据。只有要受控读取本人记录时才反向依赖 `eupho.context` 3.0。Tenon 许可只决定能否路由，不代替账号启用和授权。核对[模块身份和角色](role-services.md#如何识别一个功能模块)，不能相信业务输入自报的调用者。

```toml
[modules.provides]
"eupho.app" = ["3.0"]
```

每次 `tenon.invoke` 都要核对 `caller.module` 为 `eupho.core.main`、实例、服务与版本。普通应用也有程序入口，不能把一份静态 ZIP 当作可安装的模块。

## 从绑定到在线目录

Core 按获准的当前绑定调用 `describe({})`，同一运行实例返回稳定、与用户无关的对象。身份、软件版本、名称和描述来自绑定，不在对象中重复。以下为一个没有任何业务方法的合法空应用。

```json
{
  "frontend": {"default": {
    "runtime": "1.0", "size": 300,
    "sha256": "f023263ce643a3669c8f9fb2c3c85a433715618ca2690be1cf566617d03701d0"
  }},
  "exports": {}
}
```

| 字段 | 约定 |
|---|---|
| `frontend` | 必填对象，键仅 `default`、`desktop`、`phone`，至少一个。值为最低 `runtime`（主.次，同主且宿主次版本不低于要求）、`size`（ZIP 正整数总字节数）、`sha256`（原始 ZIP 的小写十六进制摘要）。没有通用 Web 能力表。 |
| `exports` | 必填对象，0–32 个方法。键为最长 64 字符的小写蛇形方法名，值为 `{permissions, scope_ids}`，两项都可省略，缺省空数组。空导出不是通配符。无需 `index`、`load` 或任何预设操作。 |
| `requested_permissions`、`egress_scopes` | 各自缺省空数组，权限最多 6 个，范围最多 32 个。每个方法要求的权限、范围均为声明的子集；权限和范围 ID 不重复；`data.egress` 与非空范围须同时存在。声明不表示对应受保护服务已经开放。 |
| `settings` | 可省略的[个人设置声明](role-services.md#个人业务设置声明)，不含用户值。 |

不接收未定义的字段、显式空值、旧页面、逻辑服务、图标或操作槽。Core 对归一化声明加入 `module_id`、`module_version`，按对象键排序、保留数组顺序、UTF-8 紧凑 JSON 编码，前置 `eupho.app.revision.v2` 和一个零字节后计算 SHA-256，得到 `app_revision`。它包括归档摘要，不含账号授权、个人配置值和绑定。客户端只比较相等性，不自行拼装指纹。换绑或短暂角色冲突后，旧资格不能因指纹相同而复活。

## 前端归档

1. Core 为每个入口分别在原绑定创建 `receive` Pipe，调用 `get_frontend({entry, pipe_id})`。App 按实际调用者和创建者方向领取写端，先回 `{"accepted":true}`，再异步写 ZIP 并关闭。不要等写完才发回执。Pipe 不接收路径，不替代业务许可。参见 [Tenon Pipe](https://github.com/eupho-project/tenon-host/blob/96370915c357f82a95ceff36e7044dec2296bc99/docs/protocol/pipe.md)。
2. 一份普通 ZIP，根目录非空 `index.html`，资源使用包内相对路径。只允许 Store 和 Deflate，ZIP 和单文件分别最多 32 MiB，总解压量最多 128 MiB，最多 4096 个条目；中央目录最多 4 MiB。路径最多 512 个 UTF-8 字节，非 ASCII 用 UTF-8 标志。拒绝加密、链接、特殊文件、越界路径、跨平台冲突、文件与目录重名、损坏及大小不符。建议固定文件顺序、权限和时间，避免无意义的版本变化。
3. Core 等待 `describe` 及每次取包的控制回执各最多 5 秒，单入口传输总计 30 秒，读取停滞最多 5 秒；核对实际长度、EOF、SHA-256、归档与绑定。所有入口通过后才发布，任一失败整项不准入。内容不合格时修正后重启该模块重新准入；只有缓存容量暂时不足时才在释放后重试。当前为在线运行代内存缓存，按声明总计最多 128 MiB；换绑时撤下，不在用户间共享访问资格。宿主下载后须独立校验，摘要不能证明来源可信。

## 一次业务调用

Core 只向当前绑定交付 `call`。下例是已启用并授权的 Records 收到的参数形状，示意句柄不可用于真实请求：

```json
{
  "subject": "019b0000-0000-7000-8000-000000000001",
  "method": "browse", "input": {}, "user_context": "synthetic-only"
}
```

- `subject` 是 Core 分配给本实例、账号与模块的私有分区标识，不是凭据。按它隔离业务数据，不从 `input` 取身份。`input` 只来自客户端的业务参数，不能覆盖任何外层字段。应用自行校验语义、冲突与去重。声明了设置时另有顶层 `settings` 快照；设置变化只影响下一次调用。
- 普通成功返回 `{"status":200,"body":{"items":[],"next_cursor":null}}`。`body` 必须是对象；`202` 只表示接手，业务结果须能区分完成状态。业务拒绝返回独立的 `{"error":{"code":"invalid-input","message":"无效查询"}}`，可带 JSON `details`；`code` 为 1–128 个字母、数字、点、下划线或连字符，`message` 为 1–1024 字符。禁止回传令牌、分区、临时资格或内部诊断。App 错误不产生系统授权请求。
- 准入前检查当前会话、运行代、内容指纹、方法、本人启用与权限。撤权不回滚已合法交付的操作。返回时核对原会话、运行代及输出；超时、失联或结果无效不表示没有写入，不重放。详见 [D035](../DECISIONS.md#d035-应用调用直接交付受保护操作单独准入)。

### 业务附件

输入和输出相互独立。均采用 Core 创建的单向 Pipe，最多各一个，引用在 `input` **外层**；没有附件的字段省略。App 不支持时拒绝请求，不可丢弃附件继续写入。

- `input_file` 有 `pipe_id`、`size`、`sha256`、`media_type`。App 以创建者 `send` 方向领取读端，Core 在 RPC 期间并发写入。App 在业务成功前读至 EOF，核对字节数及摘要，包括空文件。
- `output_file` 只有 `pipe_id`。App 以 `receive` 方向领取写端。先准备好内容并返回 `{"status":200,"file":{"size":0,"sha256":"e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855","media_type":"application/octet-stream"}}` 这样的元数据，再异步写入并关闭。失败只回错误，不能用普通 JSON 成功结果代替文件。双向时先完整接收输入再发送输出。
- Core 在内存限额内核验实际长度、EOF 和摘要后才交付 [HTTP 结果](../../API-Standard.md#应用调用及按需询问)。每向最多 10,000,000 字节，RPC 默认 10 秒，读停滞 5 秒，网关总计 30 秒。失败关闭端点，未领取项尽力撤回，不另开管道重试。业务端不得把已获准的一次读取扩展成在 RPC 结束后继续申请数据的资格。

## 按需访问 Core

只有方法声明并获得 `records.read` 才附加本次 `user_context`。通过反向服务调用 `read_records({user_context, filter})`，`parent_id` 来自原始 `tenon.invoke`。上下文最多 10 秒，原 RPC 结束立即失效，不落盘、不跨应用。回调核对真实调用模块、运行实例、期限、原会话、运行代和当前授权。一次读取获准后撤权阻止下一次读取，不使旧资格复活。结果只读本人记录，每页最多 20 条，编码结果最多 768 KiB，不返回用户 ID、原件或其他账号数据。

3.0 没有页面日期映射，不能凭 `generate` 名称推断受保护任务窗口，因此不开放 `begin_task`、`end_task`、`release_task`。本次上下文不能续期。业务自己的后台计算不因此获得额外数据许可。

## 隔离验收

[真实网关联调](../../tests/integration/app.py)使用独立的[合成探针](../../tests/fixtures/app/probe.py)，覆盖多账号、受保护回调、停启和正反向附件，不把测试能力加入产品。空模板验证安装和资源，Records 验证业务读取。按[配套版本](../developer/versions.md)和[检查步骤](../developer/testing.md)复验。服务器、模拟 Bridge 和真实客户端分别验收。
