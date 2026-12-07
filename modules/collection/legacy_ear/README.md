---
audience: human
doc-type: reference
---

# 旧 Ear Evidence 采集

`ear-collect-legacy`（Python：`ear_collect_legacy`）负责从旧 Ear 只读 Evidence API 取得已识别的录音结果，并在可信的只读 Brain inbox 中查找封口音频。它不重新识别、不接收手机上传，也不写业务记录。

- `ear_collect_legacy.source.HttpEarSource` 提供 Evidence 读取；旧服务不支持列表扫描时，由调用方显式提供 capture ID。`ear_collect_legacy.selection` 负责选择校验。
- 音频定位检查固定目录、媒体类型、文件大小及整文件 SHA-256，拒绝软链接、硬链接及非普通文件；返回路径引用，不复制音频字节。共享音频模型和文件校验工具来自录音模块独立发布的 `ear-recording-interface`，不需要安装录音处理服务。
- `ear-adapter` 仍是旧 Ear 导入命令；选择、转换、去重和迟到 Context 追加由导入编排与预处理负责。历史导入须显式发起。

手机上传是[核心收件的兼容路径](../../core/ingest/README.md#旧-ear-通知与兼容差异)，不是本模块的入口。职责分工见[渠道边界](../../../docs/design/channel-extensions.md#渠道与记录)。
