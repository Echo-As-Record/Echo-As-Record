# 从空应用到只读本人记录

先用[空模板](getting-started.md)验证启动和交付。要让用户真正读到数据，对照单独的 **Eupho Records**。它是本教程唯一的 WebView 业务示例，不需要把处理器或旧应用装进模板。

## 取得 Records

在空模板之外的新目录，用[版本表](versions.md)中的 `RECORDS_REV` 取得已审阅的完整提交。先在 Linux 上用合成用户测试，不需要任何登录凭据：

```bash
git clone https://github.com/eupho-project/eupho-records.git records
git -C records fetch origin "${RECORDS_REV:?请设置 Records 的完整提交}"
git -C records checkout --detach "$RECORDS_REV"
cd records
RECORDS="$PWD"
uv sync --locked --no-dev --no-install-project
.venv/bin/python -B -W error -m unittest discover -s tests -v
```

`tests/test_records.py` 验证筛选与返回字段，`tests/test_module.py` 用真实 SDK、合成 Tenon 帧和本地管道验证交付与并发。只想体验阅读界面，可直接[构建离线预览](ui.md#先看真实界面)。

## 在两个包中找出差异

| 检查位置 | 空模板 `example.blank.main` | Records `eupho.records.main` |
| --- | --- | --- |
| `package.toml` | 提供 `eupho.app` 3.0，启用 Pipe | 在左侧基础上，必需 `eupho.context` 3.0 |
| `main.py` 的 `describe` 结果 | 一个 `default` 入口，`exports: {}` | 一个 `default` 入口，只导出 `browse` |
| `call` | 拒绝业务调用 | 核对方法、分区和本次上下文，调用 `records.py` |
| 个人设置与存储 | 无 | 无；不在本地保存用户记录 |

两个包都有服务端入口。`get_frontend` 交付的是静态文件，不是某个用户的首页数据。Core 创建 `receive` 管道，应用核对调用者、服务、版本、入口及方向后领取**写端**。先回复 `{"accepted":true}`，再异步写入已声明的 ZIP 并关闭。如果等到写完才回复，读端也在等回执时就会卡住。

## 声明读取需要的权限

Records 的 `describe` 除了 `frontend`，还包含下面两个字段：

```json
{
  "exports": {"browse": {"permissions": ["records.read"]}},
  "requested_permissions": ["records.read"]
}
```

顶层列出应用可能申请的权限，方法声明这次操作需要什么。管理员允许 Records 消费 `eupho.context`，并不等于某个用户已授权。用户可先启用应用而不允许读取，此时仍可加载静态页面，`browse` 请求会在交付前被拒绝。`records.read` 覆盖本人记录，包括未来类型；日期是筛选条件，**不是授权边界**，也不授予原件访问、编辑或外发能力。

## 从页面追到业务函数

1. `web/reader.js` 调用 `window.eupho.call('browse', params)`。宿主补全目标应用和契约修订。页面不接触 Bearer、Core 地址或 Tenon 绑定。
2. Core 检查启用状态、方法和授权，以 `call({subject, method, input, user_context})` 交付。`subject` 只标识这个账号在本 App 的分区。业务参数原样放入 `input`，绝不合并到外层；Records 拒绝额外的身份、权限、页大小和文件参数。
3. `main.py` 核对 `tenon.invoke` 的来者是 `eupho.core.main` 且实例有效。它从当前 `eupho.context` 绑定中选择 Core，把本次请求编号和短期 `user_context` 传给 `records.py` 的 `browse`。SDK 的 `peer.call(..., parent=parent_id)` 在线上写入 `params.parent_id`；值是原 `tenon.invoke` 编号，不是新回调编号、账号或页面请求号。
4. 每次 `read_records` 都由 Core 重新核验。必须在父调用返回前完成，不能在下一页复用上下文，也不能在换绑时改投其他实例。只投影 `id`、`type`、`content`、`started_at`、`ended_at`，不透传结构化内容、句柄或内部错误。

空页的成功回执为 `{"status":200,"body":{"items":[],"next_cursor":null}}`。前端 Promise 直接得到 `body`。业务拒绝走独立分支，例如 `{"error":{"code":"invalid-input","message":"查询范围或游标无效"}}`；不要把拒绝或坏页解释为成功零条。

## 验证两个人不会串页

在 Records 根目录单独运行下面的测试：

```bash
.venv/bin/python -B -m unittest discover -s tests -p test_module.py -v
```

找到 `test_two_users_reversed_replies`：两个合成用户先后发起请求，模拟 Core 先回答第二个。分别检查回调中的父编号、短期上下文及对应结果。再看取消、撤权和换绑用例。不要把当前用户、上一页或当前授权保存在全局变量中。

如果自己的 App 还要写数据，分区键应来自可信 `subject`。业务对象 ID、冲突检测、幂等、草稿和写入确认由应用设计；超时不能证明没有写入，不要盲目重放。它们不是 Records 的导出，也不是所有页面必须携带的字段。

[WebView 页面和 Bridge](ui.md) · [应用协议](../protocol/app.md) · [业务上下文](../protocol/context.md) · [安装与分层验收](testing.md)
