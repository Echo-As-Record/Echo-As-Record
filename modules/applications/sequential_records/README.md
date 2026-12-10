---
audience: human
doc-type: reference
---

# 时序记录

采集材料经预处理写入时序记录后，即可独立于活动提取按事件时间浏览。用户看见的默认文字来自预处理器提供的 `display_text`，不是对源材料、文件或结构化 `payload` 的自由读取。

## 列表读取

页面使用应用自己的 `GET /v1/apps/sequential_records/source-timeline`。下列兼容入口有相同的响应和限制：当前用户认证、应用启用、部署查询授权与 Storage 的类型读取授权缺一不可。已有数据不要求预处理器或模型在线。

- `GET /v1/source-timeline` 返回 `{"kinds":[...]}`。只列出已登记为时序记录且获准读取的类型；聊天记录另需启用聊天读取。未登记为时序记录的原始数据（例如反馈）不会列入。
- `GET /v1/source-timeline?view=records&kind=...&start=...&end=...` 按时间窗口读取一种类型的记录。`start`、`end` 均为 UTC `Z` 时间戳，跨度不超过 26 小时。可选 `collection_channel_id` 精确匹配具体渠道实例；省略表示不按渠道过滤。每页至多 16 项，游标不能替代授权。默认按渠道筛选后再分页；显式启用有效时间投影时先取投影页再按渠道筛选，可能返回空的 `items` 和非空的 `next_cursor`，应继续读取直到游标为空。
- 项目字段为 `id`、`kind`、`collection_channel_id`、`preprocessor_id`、`preprocessor_version`、`start`、`end`、`display_text`、`truncated`。列表文本最多返回 2000 个字符。具体 `payload` 不作为列表项返回；应用应当按纯文本显示 `display_text`。

已安装的旧浏览器仍可按 `source=all|legacy-ear|librechat` 查询原五种类型；不传 `view`、`collection_channel_id`、`source` 的单类查询也使用这套显示。旧界面显示分类不等同于渠道实例 ID。其录音分类只采用显式上游标记；转写关联到同渠道录音后才能继承分类；无依据则标示为其他。旧聊天界面仅显示已确认的 LibreChat 归档消息流；旧来源分类用于解释已入库记录，不启用采集或导入。这只是对**新记录**的旧界面投影，不兼容旧存储格式；旧浏览器不会自动展示未知类型。

[服务端投影](src/ear_sequential_records/source_timeline.py)不根据设备名称、转写内容或临近录音推测来源，也不解析显示文本。事件时间与采集、预处理的关系见[术语表](../../../docs/glossary.md#采集到应用)。
