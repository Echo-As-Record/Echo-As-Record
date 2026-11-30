---
audience: human
doc-type: reference
---

# 时序记录

录音、转写及启用后可读的 LibreChat 记录入库后，即可独立于活动提取按事件时间浏览。`web/` 维护独立清单和业务视图，由 Web 宿主挂载。

- [服务端时序视图](src/ear_sequential_records/source_timeline.py)按当前用户的权限读取并投影记录；HTTP 和鉴权由 Web 宿主接线。
- [页面行为、来源筛选和 URL](../../core/api/README.md#时序记录应用)
- [时序记录与源材料的区别](../../../docs/glossary.md#采集到应用)
