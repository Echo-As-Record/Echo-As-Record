---
audience: human
doc-type: reference
---

# LibreChat 采集

`ear-collect-librechat`（Python：`ear_collect_librechat`）负责只读取材：通过受信命令或本地文件读取 `ear-librechat-export/1` NDJSON，并解析导出帧。包不依赖预处理，不写存储、不维护水位，也不接收手机客户端上传。

- `ear_collect_librechat.sources` 提供 `ExportRequest`、`CommandSource` 和 `FileSource`；命令按 argv 启动，请求经 stdin 传入，子进程只继承允许的环境变量。
- `ear_collect_librechat.wire` 提供帧类型与解析；仓库内的[只读导出器](scripts/librechat_export.mjs)按固定账号与版本取材。
- [LibreChat 预处理](../../preprocessing/librechat/README.md)拥有 `librechat-adapter` 命令，负责卷归档、持久分派（显式启用）和业务入库。权限、导出限制与启用方式见[实现说明](../../preprocessing/librechat/ai-docs/librechat-source.md)。

渠道职责见[采集与收件的边界](../../../docs/design/channel-extensions.md#采集与收件的边界)。
