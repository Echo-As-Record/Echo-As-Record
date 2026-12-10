---
audience: human
doc-type: reference
---

# 活动与笔记

按日只读浏览已生成的活动和 Markdown 笔记。`web/` 保存应用清单和业务视图，由 Web 宿主提供导航、设置和挂载。

- [页面行为与 URL](../../core/api/README.md#只读活动与笔记)
- [活动、规则与笔记如何生成](../../extraction/activity/README.md)

应用通过 `ear.builtin.v1` 注册只读 HTTP 入口，按账号启用后从 `/v1/apps/activity_notes/` 查询活动、笔记和日历覆盖。读取不检查提取 worker 或模型网关在线状态；没有对应查询授权不挂载入口，且不会影响用户原有的共享记录读权限。
