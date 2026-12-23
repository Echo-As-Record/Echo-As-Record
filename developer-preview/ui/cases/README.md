---
audience: human
doc-type: guide
status: proposed
based-on: Ear D3/D4 集中评审稿 R1 与三端讨论 #116
---

# 跨端验收向量 · 使用约定

这些 JSON 是输入与预期值，不是可执行脚本。Desktop、Phone 和未来模拟服务可各写一个测试适配器；适配器读取测试事件，页面本身不能取得测试驱动、模拟账号或任意请求能力。R1 的校验限于结构、引用、请求映射与部分静态规则，不是完整状态机测试结果。0.2 已实现的部分见[本机联调说明](../local.md)。

## 互动

[interactions.json](interactions.json) 的每项包含 `id/page/initial/steps/expect`。每例从全新场景开始；默认使用 [catalog](../examples/catalog.json) 的 `alpha` 账号测试视角，应用已启用，当前变体 `default`，能力齐全，日期按上海日历解释。`report`/`rehearsal` 是样例文件名前缀，不是渲染器可据以判断业务的常量。

1. `loaded` 引用 [calls](../examples/calls.json) 中同 ID 的成功响应。`loaded_value` 是直接提供的响应。`draft_from` 指向一次保存的 `request.arguments`，按声明逆向装入草稿：文档 ID、基准修订和有序列表，排除 `request_id`。`grants_from` 引用该向量的授权前置条件。`running:true` 覆盖初始生成状态。
2. `do` 是测试动作。`edit` 在已有对象上克隆，否则分配 ID；`add` 追加空白项；`input` 以条目 ID 与字段定位；`move` 将指定项移至 `before` 前；`move_up` 是无障碍等价操作；`undo` 恢复原身份和顺序。`allocate_id` 是固定 ID 源注入，不要求用户填写。
3. `expect_call` 比较完整的请求，`expect_arguments` 只替换该动作的业务参数；两者都使用对应槽的部署路由。请求 ID 由测试时固定的 UUID 源提供，不能写死在应用描述中。`reply` 注入指定方法样例的 `status` 和 `response`；行内 `status/body` 或 `problem` 直接注入。`tag` 配对异步读；`from_user` 表示响应原请求归属，不能覆盖当前登录身份。无 `do` 的响应事件表示完成上一次相应请求。`refresh` 和 `reopen_same_identity` 触发加载。计数只针对本例动作，不包含初始装载。
4. `save_offline` 是已知离线的本地保存尝试，`persist_ok` 表示设备安全存储已确认写入；`os_kill` 清空所有内存状态。`response_lost_after_commit` 在应用已提交后丢弃响应；`timeout` 不假设已提交；`reopen_after_window` 时去重保证已过期。`switch_date` 使旧读失效。`change_user`、`new_delivery` 由宿主模拟，绝不是页面可调用的业务动作。
5. `expect` 为部分断言，未列字段不要求相同。`order` 比较当前可见有序 ID，`revision` 一律指只读服务器对象修订，`draft_text` 为被改行的正文值。`writes` 数发出的写请求，`commits` 数真正生效的写入，`automatic_resubmits` 不包含用户明确重试；`calls` 只计应用业务请求，不计发现和资源读取。`allow_copy_if_authorized` 不允许跨账号、跨安装、失去资格后复制。其余布尔值检查 UI 语义或可用操作，键盘、窄屏与放大字号需真实端侧验证。

`report-unknown-field` 和 `rehearsal-unknown-field` 的 `loaded_value` 仅为已有条目增加扩展字段。必须显示已知内容并提示只读；保留完整原响应和未确认请求，但不发出写入。参考客户端从 `read_only` 取状态；`pending` 仅作核对，发起重试用 `retry_save()`，仍需宿主复核当前身份和权限。

## 权限、并发和反例

`bad-target-policy` 测试申请外发但未选范围，策略写入返回 422；`bad-target-expired` 先获准，再移除当前有效目标，旧授予不能批准新的生成调用，返回 403。第二种是测试适配器改变模拟部署目录，不给页面开放控制权。

- [access.json](access.json) 使用 `operation/grants/context/expect`。这是规则表而不是 API 方法。默认 `alpha`、当前安装、启用、会话有效、目标就绪、正确实例与交付修订；未给出外发目标批准时一律不准外发。`session:false` 表示无有效登录。`previously_admitted` 不使后续调用自动获准。`task_input` 是任务限定输入，不是用户的全库读取。`generation_commit` 只检验末次写入资格。`allow` 是前置条件满足，不能被视为业务已成功。`replay` 表示回放原回执，`discard` 表示迟到任务不能提交结果。
- [rejections.json](rejections.json) 每例复制目标再做一次 JSON Pointer 指定的属性设置或数组项替换，例间不共享修改。`*.page` 指对应页面，其他目标指方法向量的 `request`。`reject_at` 区分 `schema`（结构）、`semantic`（描述与清单）、`gateway`（路由及修订）、`business`（业务对象和并发）。后两层样例应该通过通用结构校验，这能发现把通用检查误当鉴权的错误。`reason` 仅供审阅，不是稳定错误标识。
- [markdown.json](markdown.json) 采用[规范化语义树](../markdown.md)，不比较实际像素。安全副作用和源码往返需要另行验证。

**通过条件**：两个不同业务应用共用同一实现，`id`、字段、服务和样例正文不是运行时分支；所有确定性断言在两端等价成立。账号与任务准入还需要服务端独立验证，不能只依赖客户端。
