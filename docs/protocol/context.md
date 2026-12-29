# Eupho Context 3.0：在业务调用中读取本人记录

## 按需访问 Core

只有需要读取记录的应用才依赖 `eupho.context`。例如 [Records 的 `browse`](../modules/app.md#声明读取需要的权限) 在 `requested_permissions` 和对应方法的 `permissions` 中声明 `records.read`，并在应用模块的清单中增加：

```toml
[[modules.requires]]
service = "eupho.context"
version = "3.0"
```

按[装配和授权示例](../guide/modules.md)核对双向服务许可和本人授权。Core 在交付 [call](app.md#一次业务调用) 前检查本次方法；缺少所需权限时不交付。只在应用顶层声明权限，不会让其他方法也收到 `user_context`。不要用 `subject` 或客户端参数替代这个临时句柄。

## 调用 read_records

在原 `tenon.invoke` 返回前，通过当前 Core 绑定调用 `read_records`。`parent_id` 取原 `tenon.invoke` 编号，放在 Tenon 调用参数中，不塞进业务对象。下例只展示业务参数，句柄为示意值：

```json
{
  "user_context": "synthetic-only",
  "filter": {
    "start": "2026-12-25T00:00:00Z",
    "end": "2026-12-26T00:00:00Z",
    "time_match": "starts_in",
    "exclude_type": ["base"],
    "limit": 100
  }
}
```

- 两个字段都必填，不接受额外字段。`filter` 使用[记录查询模型](../../src/eupho_core/records/models.py)，不筛选时传 `{}`。日期只筛选结果，不限制授权范围。`limit` 为 1–100，默认 20；非法筛选、游标或超出页长返回 `invalid-input`。
- 返回对象含 `items` 和 `next_cursor`，例如 `{"items":[],"next_cursor":null}`。仅返回本人记录，去除 `user_id`；`raw_data_id` 只是来源标识，不授予原件访问权。
- [筛选规则](../api/records.md#查询与刷新)与客户端相同。`type` 和 `exclude_type` 在这里传字符串数组，例如上例在分页前排除基础记录；只查某种结构化格式可传 `"format": "example.characters.v1"`。
- 页长是上限。编码结果最多 768 KiB，包含游标等开销；放不下下一条时只返回本页能容纳的完整记录，游标指向最后一条已返回记录之后。仅当首条也放不下时返回 `input-too-large`，此时缩小页长无效。**不要根据条数判断末页**：保持筛选和排序，传回非空 `next_cursor` 作为 `cursor`，直到 `next_cursor` 为 `null`。新的 `call` 必须用新的上下文。
- 早期 `eupho.context` 3.0 实现不支持 `exclude_type` 或超过 20 的页长，且整页超限会报错。依赖新行为的应用须先核对 Core 实现版本，不能仅凭服务版本判断。
- 只把业务需要的字段交给页面。不要回传、持久化、记日志或跨应用转交句柄。处理并发调用时分别保存父编号、句柄和结果，不能用全局的“当前账号”。

## 判断回调是否仍然有效

1. [网关](../../src/eupho_core/gateway/calls.py)为本次调用创建上下文，最多有效 10 秒，原 RPC 结束立即失效，不可续期。首次获准读取锁定 Tenon 注入的真实运行实例。
2. 每次读取前，Core 检查实际调用模块与实例、原会话、运行代、期限、启用状态、授权修订和 `records.read`。撤权阻止下一次读取，重新授权也不能复活旧资格。资格无效返回 `permission-denied`。
3. 已准入的读取不会仅因随后撤权而回滚；交付读取结果时仍要核对原会话、上下文期限和运行代。登出或换绑后不能把迟到结果交给新会话或新实例。对照[网关测试](../../tests/test_apps.py)检查读取中撤权、登出及实例替换。

3.0 没有页面日期映射，不能凭 `generate` 名称推断受保护任务窗口，因此不开放 `begin_task`、`end_task`、`release_task`。应用自己的后台计算不会因此获得额外数据许可。处理器异步执行使用独立的[任务回调](task-context.md)，不能套用这里的父调用规则。
