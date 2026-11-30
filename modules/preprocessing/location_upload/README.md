---
audience: human
doc-type: reference
---

# 位置预处理

位置路径保存带采样时间的 GPS 点，地点归属独立维护这些点属于哪个地点；没有录音仍可处理，不把归属写回录音。逆地理编码提供地址和楼宇证据，不取代地点归属。

- 本目录的 `web/` 保存位置模块清单、手动上传和详情视图，随 [API 宿主](../../core/api/README.md#内置预处理视图)打包。
- 网页手动 GPS 收件由[存储的专用入口](../../core/storage/src/ear_storage/location_upload.py)入库。新手机 `gps_points` 由[核心收件](../../core/materials/README.md)转交[材料处理入口](../adapters/src/ear_adapter/material_processing.py)。两条兼容路径不依赖录音。
- 地点关联调用[共享归属实现](../attribution/README.md)，逆地理编码另见[预处理入口](../adapters/README.md#gps-逆地理编码)。
