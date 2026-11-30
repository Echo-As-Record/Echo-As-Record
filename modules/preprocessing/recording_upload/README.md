---
audience: human
doc-type: reference
---

# 录音预处理

录音路径把音频变成录音引用、转写、环境音、局部说话人和声纹；人物归属用声纹维护说话人与人物的关系。录音不依赖 GPS；不知道人物身份时，已生成的转写仍可查看。

- 本目录的 `web/` 保存模块清单、上传和结果视图资源；兼容地址 `/recording-upload/` 仍由 [API 宿主](../../core/api/README.md#内置预处理视图)提供。
- 当前识别和录音队列的代码在共享 `ear_adapter` 包；见[识别 worker](../adapters/ai-docs/recording-preprocess.md)。人物归属使用[共享归属实现](../attribution/README.md)，并非另一个采集模块。
- 新手机材料由[核心收件](../../core/materials/README.md)转交录音队列。收件、交付队列、确认入库是不同阶段；旧 Ear Evidence 导入不会走原生识别。
