# 功能模块与应用

[HTTP API 与通用约定](README.md)

以下路径省略 `/api/dev0-3`。用户登录后才能读取或修改本人授权。客户端按实例和账号隔离在线目录、授权、页面、草稿和业务缓存；不要将用户令牌转交模块。

处理器授权后可[提交任务](tasks.md#新批次重试与重发)。App 的启用表单、前端选择和业务调用见[应用授权与资源](apps.md#应用授权与资源)和[应用调用及按需询问](apps.md#应用调用及按需询问)。

## 目录与授权

**在线目录回答“现在能使用什么”，我的授权回答“我允许过谁”。** 两份列表均按完整模块 ID 升序，不分页。客户端按每项的 `role` 判别 `processor` 和 `app`，不要靠字段猜角色。没有对应项或遇到未知角色时，不自动开放能力。

| 方法与相对路径 | 成功响应 |
|---|---|
| `GET /modules` | `200`，`modules` 数组包含在线且通过业务准入的模块（含未授权项）；顶层 `permission_definitions` 提供[动态应用权限说明](#动态应用权限说明)。 |
| `PUT /users/me/module-grants/{module_id}` | `200`，直接返回更新后的在线项。请求体按该项角色选择，不提交 `role`。 |
| `GET /users/me/module-grants` | `200`，`grants` 数组，列出本人保留的授权，包括已离线模块。 |
| `DELETE /users/me/module-grants/{module_id}?base_policy_revision=…` | `204`，无响应体。使用授权列表中的修订，模块离线也能撤销。 |
| `GET /users/me/module-settings/{module_id}` | `200`，本人对该在线模块的完整有效设置、设置声明和独立修订。 |
| `PUT /users/me/module-settings/{module_id}` | `200`，全量替换后返回同一结构。不改变授权。 |
| `GET /modules/{module_id}/frontends/{app_revision}/{entry}` | `200`，已启用应用的静态 ZIP，非业务数据。 |
| `POST /app-calls` | `200` 直接返回业务对象或二进制；`202` 只代表应用接受任务。 |

`module_id` 是条目 `id` 的完整三段式名称，不是 UUID。在线项有 `name`、`version`（模块软件版本）和可选说明 `description`。列表可为空；没有在线模块时仍可查询本人历史和已有授权。离线不等于撤权，目录消失时应停止调用，不能从客户端缓存推定可用。

`policy_revision` 是不透明的 64 位小写十六进制字符串，只按相等比较，不是时间戳或 UUID。**在线项的修订用于批准和手工派单，授权项的修订仅用于撤销**。同账号、同模块的两种值也不可混用。服务重新绑定后必须重新读取在线项，即使显示名和版本没变。授权 `PUT` 使用 UTF-8 JSON，最多 16 KiB，提交在线项修订为 `base_policy_revision`。超时或 `409 policy-conflict` 时重新读取，不自动套用新修订覆盖；`503 service-unavailable` 时先刷新在线目录。

## 动态应用权限说明

`GET /modules` 在原 `modules` 同级返回 `permission_definitions`，即使没有在线模块也返回完整字典。键为权限 ID，值来自 [Core 维护的定义](../../src/eupho_core/modules/permissions.py)，不接受应用提供或覆盖。下例节选一项：

```json
{
  "modules": [],
  "permission_definitions": {
    "records.delete": {
      "id": "records.delete",
      "name": "删除记录",
      "description": "永久删除你选定的记录，无法撤销；来源原件仍会保留。",
      "category": "records",
      "risk": "destructive",
      "requires_scopes": false
    }
  }
}
```

1. 宿主按当前应用的 `requested_permissions`，或按本次 `exports[method].permissions` 和 Core 提示的缺项查字典。字典只是说明，不代表当前应用申请了这些权限，更不代表用户已批准。使用稳定字符串 ID 保存选择，不要把 ID 解析成只接受已知值的封闭枚举。
2. 在可信区域逐项展示 `name`、`description` 纯文本。`category` 只供分组，`risk` 用于提示：`sensitive` 敏感读取、`write` 写入或计算、`destructive` 不可恢复、`egress` 外发、`background` 后台。`requires_scopes=true` 还须核对并展示具体目标、用途和类别。应用自己的理由只能另外展示。用户明确同意后才按[完整策略](apps.md#应用授权与资源)提交，不按风险等级自动授予。
3. 标准交互已支持、定义完整且键与 `id` 一致的新增权限可动态展示。旧 Core 缺少字典时仅使用宿主已知的可信说明。定义缺失、键不符、风险或交互方式不支持时，停止批准该项，保留撤销入口；不能用丢失未知权限的表单覆盖已有授权。切换实例或账号时丢弃旧目录。

## 模块个人设置

在线处理器和 App 声明支持设置时，`GET /modules` 的对应项及授权成功返回的在线项附 `has_settings: true`；不支持则省略。目录和我的授权列表不返回设置值或声明。仅在线时可以操作，**本人在启用或授权前即可配置**。设置按实例、账号和完整模块 ID 隔离，不能授予权限、改变处理器的输入授权或触发重算，也不能用来传递凭据。停用、撤权、离线和同声明重启均保留设置。

`GET /users/me/module-settings/{module_id}` 示例（以下为合成值）：

```json
{
  "id": "lab.sound.main",
  "settings_schema": {
    "type": "object",
    "additionalProperties": false,
    "properties": {
      "threshold": {"type":"number","title":"阈值","minimum":0,"maximum":1,"default":0.5},
      "minimum_duration_ms": {"type":"integer","title":"最短持续时间","description":"毫秒","minimum":0,"default":200},
      "category_filter": {"type":"string","title":"类别","enum":["all","exclude_speech"],"default":"all"}
    }
  },
  "settings": {"threshold":0.5,"minimum_duration_ms":200,"category_filter":"all"},
  "settings_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
}
```

`settings_schema` 是[受限的平面 JSON Schema](../protocol/services.md#个人业务设置声明)。每项必须有类型、标题和默认值。客户端按 `boolean`、`integer`、`number`、`string`、枚举和边界展示控件，标题与说明均按纯文本处理。未保存时 `settings` 是全部默认值。新准入的声明发生变化（含改变默认值、标题或撤下声明）时旧设置整份失效；不按同名字段推测兼容性，恢复旧声明也不自动恢复旧值。

`PUT /users/me/module-settings/{module_id}` 使用 UTF-8 `application/json`，请求不超过 16 KiB。以下两个字段必填，`settings` 为**完整替换**，紧凑 UTF-8 JSON 不超过 8 KiB；不允许缺项、额外项、重复键、嵌套、`null`、非有限数或类型转换。若要恢复默认值，提交依据当前声明构造的完整默认对象。

```json
{
  "base_settings_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "settings": {"threshold":0.7,"minimum_duration_ms":300,"category_filter":"exclude_speech"}
}
```

成功返回与 GET 相同的四个字段，含新 `settings_revision`。这是绑定当前账号、模块、声明和准入代的 64 位小写十六进制字符串，不能代替授权、应用契约或文档修订。提交时使用上次读取的原值；首次写入也检查修订。同修订并发提交至多一个成功。`409 settings-conflict` 或超时先重读再由用户决定，不自动覆盖。`404 not-found` 表示在线模块没有设置声明，`503 service-unavailable` 表示模块不可用；无效字段或值返回 `422 validation-error`，重复键返回 `400 invalid-json`。不要将设置值放进 URL、日志、其他用户的缓存或授权请求。

设置在处理器**领取**时取快照（含显式重试），在 App **每次业务调用**时取快照。保存不会改动已领取任务、已交付调用或历史结果。设置与授权的生效时点彼此独立。

## 处理器声明与输入确认

以下是一个尚未授权的在线处理器示例。`inputs`、`outputs`、`granted_inputs` 和 `input_confirmation_required` 都位于条目顶层；处理器没有 App 的 `enabled` 开关。

```json
{
  "modules": [{
    "id": "example.samples.text_count", "role": "processor",
    "name": "文本字符统计", "version": "0.3.0", "description": "统计短文本中的字符数",
    "inputs": [{"type":"text_note", "unformatted":true, "media_types":["text/plain"]}],
    "outputs": [{"type":"character_count", "evidence":"computed"}],
    "granted_inputs": [], "input_confirmation_required": true,
    "policy_revision": "1111111111111111111111111111111111111111111111111111111111111111"
  }]
}
```

- `inputs` 每组必有 `type`，同组取交集，组间取并集。`formats` 匹配列举的任一格式；`unformatted=true` 只接受 `format=null`，与 `formats` 互斥。二者均未限制时接受任意格式。`media_types` 匹配列举的任一媒体类型，省略时不限，包括未知媒体类型。
- `outputs` 按完整 `(type, format, evidence)` 组合匹配；省略 `format` 表示纯文本。输出声明不授予读取或写入权限。
- 在线项的 `granted_inputs` 是已确认范围与当前声明的有效交集，分组和顺序可以不同。`[]` 表示没有可用输入授权。`input_confirmation_required=true` 表示至少有一部分当前输入尚未获批，**首次未授权时也是 `true`**。已有交集仍然生效。声明收窄后只保留交集，后来再扩大也不自动恢复。

首次批准或扩大范围前，展示模块身份、版本和当前全部输入条件。只在用户明确同意后发送 `PUT /users/me/module-grants/example.samples.text_count`，两个字段必填，`confirm_inputs` 必须是布尔值 `true`，不能传自选规则：

```json
{
  "base_policy_revision": "1111111111111111111111111111111111111111111111111111111111111111",
  "confirm_inputs": true
}
```

批准后使用响应中的最新修订。只影响后续首次收件；手动处理历史原件须另行[提交任务](tasks.md#新批次重试与重发)。停用处理器使用下述撤销操作，不发送 `confirm_inputs=false`。

## 我的授权与离线撤销

下例中处理器已获准处理纯文本；App 已启用但尚未获得记录读取权限。授权项不提供在线状态、页面或可用于派单的修订。

```json
{
  "grants": [
    {
      "id": "example.samples.text_count", "role": "processor",
      "granted_inputs": [{"type":"text_note", "unformatted":true, "media_types":["text/plain"]}],
      "policy_revision": "2222222222222222222222222222222222222222222222222222222222222222"
    },
    {
      "id": "lab.probe.main", "role": "app", "enabled": true,
      "granted_permissions": [], "granted_scopes": [],
      "policy_revision": "3333333333333333333333333333333333333333333333333333333333333333"
    }
  ]
}
```

- 处理器项只在本人仍有输入授权时出现，`granted_inputs` 表示保留的授权上限。App 启用或仍保留权限时出现，即使 `enabled=false`。`granted_scopes` 是已批准的完整外发范围，离线时仍可查看。不能从在线目录缺项推断用户曾撤销授权。
- 撤销前向用户说明影响。把授权列表中该项的 `policy_revision` 原样放入 **查询参数** `base_policy_revision`，不传请求体。`404 not-found` 表示无可撤销的本人授权，`409 policy-conflict` 表示修订已变化；超时或冲突后重读授权列表，不用新修订自动重试。
- 撤销会清空该模块本人权限：处理器不能再开始新任务，已领取的尝试仍可产生记录（详见[处理任务](tasks.md#处理任务)）；App 停用并清空权限及外发范围，旧资格不能再发起新的受保护操作。不会删除原件、记录、任务历史或应用私有分区，也不代表卸载模块。已合法交付的数据不能追回。
