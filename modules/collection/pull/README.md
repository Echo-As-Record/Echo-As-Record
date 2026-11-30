---
audience: human
doc-type: reference
---

# 服务端主动采集

`ear-collection` 放来源特有的读取和协议校验：LibreChat 的导出传输与帧格式、旧 Ear 只读 Evidence 和封口音频定位。业务记录转换、写入和原 CLI 的编排留在[预处理模块](../../preprocessing/adapters/README.md)。手机配对上传入口是核心收件，不在这里另登记一个采集模块。

`librechat-adapter` 保持现有导出格式、归档卷、修订和水位；`ear-adapter` 保留选择指定录音、去重、只追加迟到的 Context，不重新识别。两个现行命令不会因为开启通用材料收件而换道，也不会自动开始导入历史。

LibreChat 的 `once` 可[显式接入通用材料持久分派](../../preprocessing/adapters/README.md#librechat-源适配器可选)：转交的是原生导出 NDJSON（含附件字节），业务入库仍由预处理负责。
