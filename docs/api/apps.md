# 应用授权、前端与调用

[HTTP API 与通用约定](README.md)

本页路径省略 `/api/dev0-3`。宿主使用当前账号的 Bearer 令牌访问[在线目录与授权接口](modules.md#目录与授权)，不向网页或模块交付令牌。先取得 `role=app` 的在线项，确认用户已启用应用，再下载入口并调用导出方法。

## 应用授权与资源

`role=app` 的在线项除身份、软件版本和在线 `policy_revision` 外，还提供以下字段：

| 字段 | 客户端含义 |
|---|---|
| `enabled` | 本人是否启用；目录仅含在线项，启用不代表批准任何额外能力。 |
| `app_revision` | 稳定的契约指纹，64 个小写十六进制字符。模块 ID、软件版本、前端声明（含摘要）、导出、权限、外发声明或设置声明不同会改变指纹；个人设置值不参与，同内容重启不变。仅作相等比较及资源、调用选择，不是运行资格、用户授权或文档修订。 |
| `frontend`、`icon` | `default`、`desktop`、`phone` 中至少一项，每项含最低运行版本 `runtime`、ZIP 字节数 `size` 和小写 `sha256`。通用图标待 Tenon 支持；本版 `icon=false`，不开放旧图标路径。 |
| `exports` | 方法名 → `{permissions, scope_ids}`。空映射表示无业务方法；不存在隐式导出、页面槽位或第二层逻辑服务版本。 |
| `requested_permissions`、`egress_scopes` | 应用声明的权限和外发上限。每项外发范围有 `id`、`target`、`purpose`、`categories`，分别是标识、目标、用途和数据类别。 |
| `granted_permissions`、`granted_scopes` | 本人已批准的完整权限集合和完整外发范围。范围 ID 从各项 `id` 取得，`granted_scope_ids` 只用于写入。停用时即使保留也不生效。 |

启用和授权相互独立；应用权限按方法核对，互不推导。具体组合与参数见 [App 回调](../protocol/context.md#方法与权限)。客户端须向用户分别说明：

| 权限 | 允许的范围 |
|---|---|
| `records.read` | 本人的全部记录，含未来新增类型。不含原件和处理完整性。 |
| `raw_data.read_metadata` | 本人原件元数据，含文件名、采集说明、设备标识和摘要；不能下载或上传文件。 |
| `processing.read` | 本人处理历史、失败原因与部分成功缺口、在线处理器能力及本人的有效输入范围。 |
| `processing.submit` | 主动派单、重处理和失败重试，可能消耗计算资源、产生新记录；不能授予处理器权限或修改设置。 |

`raw_data.read_content`、`model.invoke`、`data.egress`、`background.run` 分别表示原件内容、模型、指定范围外发和主动后台工作；声明这些权限并不会开放相应的 Core 回调。旧客户端遇到不认识的权限不得自动授予，也不要以丢失未知项的列表覆盖授权。

启用时可以不授予任何额外能力。示例 `PUT /users/me/module-grants/eupho.records.main`：

```json
{
  "base_policy_revision": "4444444444444444444444444444444444444444444444444444444444444444",
  "enabled": true, "granted_permissions": [], "granted_scope_ids": []
}
```

`enabled`、`base_policy_revision`、`granted_permissions` 必填；`granted_scope_ids` 省略表示清空。提交的是**完整替换**，不是增量。权限和范围不能重复或超出声明；仅在授予 `data.egress` 时必须且可以指定非空外发范围。停用时发送 `enabled=false`，只可保留或减少原授权，不能新增。新版本扩大权限须另获确认，同 ID 外发范围改变目标、用途或类别时不继承旧批准。取消全部授权使用[离线也可用的撤销接口](modules.md#我的授权与离线撤销)。

更新成功直接返回该在线项。下例启用了 Records，`browse` 仍缺 `records.read`，修订号和归档元信息仅作结构示意：

```json
{
  "id": "eupho.records.main", "role": "app", "name": "Eupho 记录", "version": "0.1.0",
  "description": "按时间浏览自己的记录。",
  "enabled": true, "icon": false,
  "app_revision": "a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7",
  "policy_revision": "5555555555555555555555555555555555555555555555555555555555555555",
  "requested_permissions": ["records.read"], "egress_scopes": [],
  "granted_permissions": [], "granted_scopes": [],
  "frontend": {
    "default": {"runtime":"1.0", "size":21989, "sha256":"05a554a26b066abdb8e5cb6be0b3899bd57596b65b428d1c8f91804657766c23"}
  },
  "exports": {"browse":{"permissions":["records.read"], "scope_ids":[]}}
}
```

`GET /modules/{module_id}/frontends/{app_revision}/{entry}` 返回附件 `application/zip`、准确的 `Content-Length`、`X-Content-Type-Options: nosniff` 及 `Cache-Control: private, no-store`。按平台优先选专用入口，未声明才选 `default`，未提供的合法入口 `404`；不兼容、被拒或校验失败不能换入口绕过。宿主完整核对长度、SHA-256、[ZIP 安全约束](../protocol/app.md#前端归档)再原子切换。内容相同可复用已验证的静态副本，但仍要重新取得当前应用资格。不能直接加载任意用户选择的 ZIP，也不提供任意文件路径或 Range。

保留本地草稿，重新连接后核对实例、账号、模块、授权和业务修订。指纹不变也不能复用旧上下文、授权表单或在途响应。身份不明、切号、退出或撤权时锁定相关视图，不能按名称或日期归并。

## 应用调用及按需询问

`POST /app-calls` 使用 UTF-8 JSON。基本信封只有以下四个必填字段；宿主固定当前页面对应的 `app_id` 和 `app_revision`，不得相信页面自报身份。可选 `response_type` 为 `json`（缺省）或 `binary`。不接受旧 `service`、`version` 或未知顶层字段。

```json
{
  "app_id": "eupho.records.main",
  "app_revision": "a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7",
  "method": "browse",
  "arguments": {}
}
```

`method` 精确匹配 `exports`。`arguments` 是应用对象，内部同名字段不能覆盖可信上下文。拒绝重复键、原型污染键、过深嵌套、非有限数、超出 JS 安全整数范围的整数和非法字符串。平台不规定写入请求 ID、文档修订或业务去重。普通成功直接返回 JSON 对象；`202` 仅表示已接手，后续状态由应用表达，不使用处理器批次接口。

- **附件输入**：请求改用 `multipart/form-data`，只包含一个 UTF-8 JSON 文本字段 `metadata`（上述信封）和一个带文件名的 `file`，可为空文件。文件名不参与路由；媒体类型为不带参数的 `type/subtype`，省略按 `application/octet-stream`。不支持上传的宿主在发送前拒绝，不得静默丢弃附件。
- **二进制结果**：`response_type=binary` 时成功仅 `200`，返回原始附件、`Content-Type`、`Content-Length`、`Eupho-Content-SHA256`（小写十六进制）、`nosniff` 和 `private, no-store`；媒体类型不是可信证明。宿主核对摘要和实收字节，向注入脚本传总长度；脚本再与 `Blob.size` 比较，一致才交付。中断、截断、错摘要不得交付部分 Blob。失败仍是 `application/problem+json`，先看 HTTP 状态与预期类型，不猜文件扩展名。
- **限制**：信封最多 256 KiB，二进制输入、输出各最多 10,000,000 字节，multipart 总长度上限为文件及信封上限之和另加 16 KiB。读取请求体最多 30 秒；Core 网关另设 30 秒总期限，最多 32 次并发调用，其中最多 4 个二进制处理名额（含 multipart 读取）。满时返回 `429 overloaded`。不提供自动重放、渐进播放和断点续传。
- **业务失败**：`422 app-error` 的 `app_error` 含稳定 `code`、公开 `message` 和可选 `details`。只有这种受控分支映射为 `source=app`；其他问题为平台错误。业务文案与 `details` 不能触发宿主授权、登录或自动重试。

**一次调用的授权边界**：Core 在交付前检查本人会话、目标应用和该方法所需权限。已准入的普通操作可完成，随后停用应用或收窄授权不会将这次操作改判为策略冲突；下一次业务调用和应用新发起的受保护请求须另行准入。原会话失效或运行代改变时不再交付响应；这不保证服务端未写入。客户端已切换账号、退出或得知撤权时丢弃迟到响应，锁定相应视图，不自动重发写入。

当前方法需要但尚未获准的能力，由 Core 在转发前以 `403 permission-denied` 和可选 `permission_request` 提示：

```json
{
  "type": "https://example.com/problems/permission-denied",
  "title": "当前账号未授予所需权限", "status": 403,
  "permission_request": {
    "app_id": "eupho.records.main",
    "app_revision": "a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7",
    "policy_revision": "5555555555555555555555555555555555555555555555555555555555555555",
    "method": "browse",
    "missing_permissions": ["records.read"], "missing_scope_ids": []
  }
}
```

仅在用户明确操作时，重新核对实例、账号、应用 ID、契约指纹和在线授权修订。结合原请求和 `exports[method]` 中的 `permissions`、`scope_ids` 和范围详情，展示具体理由。用户确认后合并现有授权，按完整策略提交；取消则不改设置。没有该扩展的 `403` 不作为授权弹窗依据，不按模块文案或错误自动授权、自动重发调用。

| 情况 | 客户端处理 |
|---|---|
| `401` / `403 module-disabled` | 暂停受保护访问，锁定旧账号或已停用应用的视图及草稿。 |
| `404 not-found` / `method-not-exported` / `409 app-revision-mismatch` | 重新读取目录和页面，不复用旧调用。 |
| 授权表单 `409 policy-conflict` | 重新读取授权并由用户确认。该冲突不是应用写入结果；保留未决请求与草稿，仍能访问时先读回。 |
| `409 revision-conflict` / `request-conflict` / `generation-running` | 业务修订过期、请求标识与参数冲突或生成任务在途。保留草稿，重读内容或查询进度。 |
| `422` / `413` / `415` | 先区分业务拒绝和平台错误，再核查参数、长度和媒体类型。 |
| `429 overloaded` / `502 invalid-app-result` / `503 service-unavailable` / `504 deadline-exceeded` / 断线 | 不能据此认定未写入。先核对原业务状态，不换 ID 自动重发。 |
