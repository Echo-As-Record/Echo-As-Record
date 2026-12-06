---
audience: human
doc-type: reference
---

# LibreChat 源适配器（可选）

`ear-preprocess-librechat` 提供原有的 `librechat_adapter` Python 包和 `librechat-adapter` 命令。[LibreChat 采集](../../collection/librechat/README.md)负责只读导出；本模块把**一个个人 LibreChat 账号**的会话、消息和附件转成 `chat_session` / `chat_message` / `chat_attachment` 原始记录，经 `AppendRaw` 写入存储。附件字节写进 Ear 私有文件卷；编辑追加修订，源端删除不移除已归档的数据。

```bash
uv run librechat-adapter dry-run --from-file export.ndjson
uv run librechat-adapter once
uv run librechat-adapter run --interval 300
```

默认不启动、不部署，命令默认直接处理。远程入库前须显式登记三种数据类型并授予专用 `adapter` 身份读取权限（`librechat-adapter registry` 打印定义）。配置字段、权限、版本限制以及退出码见[实现说明](ai-docs/librechat-source.md#5-运行)。

远程执行 `once` / `run` 必须在受信宿主配置 `EAR_LIBRECHAT_COLLECTION_CHANNEL_ID`，绑定一个账号下的一个具体采集实例。导出帧不提供此 ID。三种类型都是已登记的时序记录，预处理器为 `librechat-chat`；归档修订和附件私有卷的语义不变。`dry-run` 可在临时内存库使用模拟实例。

仅使用受信导出命令的 `once` 可通过 `EAR_LIBRECHAT_MATERIAL_ROOT` 显式接入[共享持久收件](../../core/materials/README.md)。队列接收完整原生 NDJSON（含附件字节，最多 512 MiB）；存在积压时先重试，不取新快照。只有业务写入及文件落盘确认后才推进水位。启用前请阅读[持久分派设置](ai-docs/librechat-source.md#51-显式持久分派仅-once)。
