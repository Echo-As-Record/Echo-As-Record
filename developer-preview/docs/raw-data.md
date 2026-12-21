---
audience: human
doc-type: guide
based-on: Ear HTTP API dev0-1，#111 67e7841f3cfd9ed5a6c96b4894a6e8e5b0860f5d
---

# 把已结束的对话片段作为 Raw Data

在 `developer-preview/` 下用 Python 3.11+ 运行，不需要安装依赖：

```bash
python uploader.py
python -m unittest discover -s tests
```

第一条只读取随[上传示例](../uploader.py)提供的[合成对话](../fixtures/conversations/basic.json)，输出 14 个公共采集字段，不询问密码、不联网。路径相对脚本，不依赖当前目录。第二条执行预览测试；[上传测试](../tests/test_uploader.py)自造字节并模拟 HTTPS。

这里参考[服务端重写分支的 dev0-1 契约](https://github.com/Echo-As-Record/Echo-As-Record/blob/67e7841f3cfd9ed5a6c96b4894a6e8e5b0860f5d/API-Standard.md)，不是 `dev` 分支的手机上传入口。`agent_conversation` 和 `demo.conversation.v1` 是预览约定，不是新增的公共接口或官方格式。

## 冻结一次，按原字节计算

`make_metadata(payload, raw_id, device_id, file_name)` 接收原文件字节、片段 UUIDv7、首次导入它的安装 UUIDv7 和不含路径的原文件名。它只构造元数据，不分配 ID、不读会话目录、不验证消息语义，也不上传。

- `id` 标识**这一份冻结文件**，不是文件内的 `session_id`。`capture_device_id` 标识安装，不是硬件序列号。本例未认定独立来源，`source_type`、`source_id` 和 `capture_note` 显式为 `null`。
- `started_at` 和 `ended_at` 从 UTF-8 JSON 读取，表示非空的左闭右开区间。预览只接受 UTC `Z`、整秒或 1–6 位小数秒。不要把还在增长的会话当成 `ended_at: null` 的瞬时事件。导出方负责让每条消息落在片段区间内。`timezone` 是采集时的 IANA 名称，未知时显式填 `null`；`UTC` 和 `Asia/Shanghai` 不需系统时区库，其他名称用系统时区库核验。
- `type`、`format` 与 `media_type` 分别描述业务类型、内容版本和 `application/json` 媒体类型；`file_name` 保留原名。`file_size_bytes` 与 `sha256` 按所有原始字节计算，包括换行和空白，不重新序列化对话。

自行制作新合成片段时，为**每个新片段**生成并持久保存新的小写 UUIDv7。一起保存原件、全部采集字段和目标 `(instance_id, user_id)`；不要复制示例 ID，不要拿同一个 ID 覆盖后续消息。命令行不提供任意文件上传。

## 可选：仅在明确获准的测试实例上联调

**下面会登录并写入服务器，不是预演。** 先通过可信渠道核对 HTTPS 来源、实例 UUIDv7 和测试账号的正整数 ID。使用独立的测试安装 UUIDv7，首次分配后固定保存。以下为不可用的占位地址；如要检查正式提交的元数据，可先单独传 `--device-id` 离线运行。

```bash
python uploader.py --upload https://ear.example.invalid \
  --instance-id 01941f29-7c00-7a31-8d92-34a6d38c1e74 \
  --user-id 1 --username demo \
  --device-id 01941f29-7c00-7a31-8d92-34a6d38c1e73
```

1. 脚本只发送固定样例。字节摘要与内置值不同（包括换行变化）就停止，不发请求。HTTPS 直连、验证证书，不跟随重定向。先匿名 `GET /info`，确认实例匹配、支持 `dev0-1` 且模式为 `normal`。`mock` 不能用于确认写入。
2. 只在可隐藏输入的终端输入测试密码，不要传入命令行。以该安装 ID 登录，核对登录用户与 Bearer `GET /api/dev0-1/users/me` 返回的账号 ID 和用户名。登录可能替换相同账号与安装的旧会话；脚本不保存令牌，也不自动退出，服务端会话可能仍有效。
3. `PUT /api/dev0-1/raw-data/{id}` 只发两部分：无文件名的 `metadata` 文本（完整 JSON 一次编码），以及带文件名的 `file` 原始字节。不提交 `user_id` 或 `uploaded_at`。首次 `201`、相同副本 `200` 均须核对回执的 ID、大小、摘要和上传时间，再 `GET` 同一路径比对所有采集字段、账号及上传时间。成功不表示已下载验证原件或已产生 Record。

## 出错后不要直接重跑

脚本不自动重试，也不删除本地文件。超时或详情核对失败不表示写入失败；先在原账号查同一 ID 的详情。若确需人工重试，重新确认授权，沿用同一实例、账号、安装 ID、原件和全部采集字段。`409` 表示冲突，`422` 要检查输入；都不能靠换 ID、改摘要或换账号绕开。`401` 先核对会话，限流遵守 `Retry-After`。

这是单次联调工具，不维护跨进程账号绑定、回执库或上传队列；每次都需要明确给出原目标，不能据此自动恢复任务。文件和表单放在内存里，网络操作超时 15 秒，JSON 响应最多 1 MiB；这些是示例限制，不是协议承诺。部署容量、请求大小等以授权实例的实际配置与 OpenAPI 为准。自动切片、跨端来源映射、持久重试和真实会话采集不在本例范围内。
