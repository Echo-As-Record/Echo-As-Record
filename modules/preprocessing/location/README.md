---
audience: human
doc-type: reference
based-on: 录音、位置与 LibreChat 预处理源码、ingest 兼容接线、部署脚本与测试；设计 v1.2 §3、渠道扩展设计、手机客户端协议与 GPS 逆地理编码设计
---

# 位置预处理

位置模块保存带采样时间的 GPS 点，并维护地点归属。逆地理编码提供地址、楼宇等独立证据。录音与位置各有自己的数据入口。

| 职责 | 代码与入口 |
|---|---|
| GPS 材料转换 | [`geo_adapter/material_processing.py`](src/geo_adapter/material_processing.py)接收核心分派的手机 `gps_points`；网页手动上传使用[存储专用收件事务](../../core/storage/src/ear_storage/location_upload.py)。 |
| 地点归属 | [`ear_location_attribution`](src/ear_location_attribution/gps_matching.py)负责 GPS 验证、地点匹配及未知地点处理，[地点创建](src/ear_location_attribution/selected_place.py)处理显式反馈；分域写者由[位置归属服务](src/ear_location_attribution/service.py)维护地点、参考和 `place_attribution`，处理纠正与重判。旧轮廓见[兼容写者](../attribution_compat/README.md)。 |
| Web | 本模块 `web/` 提供模块清单、手动上传与详情视图，由[API 宿主](../../core/api/README.md#内置预处理视图)挂载。 |

## GPS 逆地理编码

`geo_adapter` 已实现为同一 uv 项目下的独立进程，依据[已采纳提案](../../../docs/proposals/gps-reverse-geocoding.md)。读取存储的待编码 `gps_point`，写追加式 `gps_geocode`，供活动提取作为原始证据使用；不创建归属的 `place`，不访问旧 Ear。

```bash
uv run geo-adapter dry-run
uv run geo-adapter once
uv run geo-adapter run --interval 60
```

- `dry-run` 只读取存储并报告待处理数量，不调用地图服务、不写存储；仍校验配置和两类读授权。
- `once` 扫描至待处理集合为空或一个点的瞬态重试耗尽；`run` 轮间默认等待60秒（1–86400），SIGTERM/SIGINT 在当前点的有限请求/写入完成后退出。并发持续导入时一轮可能持续处理新点。
- 高德用于本地中国陆地掩膜内坐标，先将 WGS84 换算为 GCJ-02；其他坐标用 Nominatim 兼容 `/reverse`。仅配置一个 provider 时全部使用它。粗分辨率掩膜在边境、海岸和小岛处可能有误差，数据来源及限制见[实现说明](../recording/ai-docs/implementation.md#8-gps-逆地理编码实现)。使用 Photon 时须提供 Nominatim `/reverse` 兼容接口。
- 地图结果提供地址和最近楼宇：高德取200米内商务住宅类别的最近 AOI/POI；Nominatim 仅取明确的楼宇名称，距离为 null。具体字段及筛选规则见[已采纳提案第3节](../../../docs/proposals/gps-reverse-geocoding.md#3-payload草案以契约为准)。两个 provider 的解析缓存均已升级 v2，旧缓存不会复用；已写入存储的记录不会自动重查。
- 瞬态重试耗尽立即结束本轮，不再请求剩余点；未超过最长等待不写记录，下一轮重试。仅当 UTC 墙钟距点的 `ingested_at` 超过最长等待时写 `failed`。非法坐标不请求地图，直接写 `provider=invalid`、`status=failed`，其余地图字段为 null，继续后续点。明确无结果写 `no_result`；已写的三种状态均结束活动提取的地名等待。配置/鉴权错误退出2，不写失败记录。存储临时不可用或提交结果未知留待下轮，`once` 返回1。正常或仅推迟返回0；`once` 写入 failed 返回1。`deferred` 为因瞬态故障结束本轮时仍待处理的总点数（包括未请求的后续页）。

配置仅取环境变量（模板见 [deploy/.env.example](../../../deploy/.env.example)）：

| 环境变量 | 含义/默认值 |
|---|---|
| `GEO_ADAPTER_STORAGE_URL`、`GEO_ADAPTER_STORAGE_TOKEN` | 必填，存储根地址与 adapter 身份令牌；不回退 EAR_ADAPTER 配置 |
| `GEO_ADAPTER_AMAP_KEY` | 高德 Web 服务 key；与下一项至少配置一个 |
| `GEO_ADAPTER_NOMINATIM_URL` | Nominatim 兼容服务根地址，可带路径前缀，不带 `/reverse`、查询参数或凭据 |
| `GEO_ADAPTER_DATA_ROOT` | 缓存目录，默认 `~/.local/share/ear/geo` |
| `GEO_ADAPTER_DELAY` | HTTP 请求起点最小间隔，默认1秒，范围0–60；包括重试，单进程限速 |
| `GEO_ADAPTER_TIMEOUT` | HTTP 超时，默认10秒，范围0.1–60 |
| `GEO_ADAPTER_ATTEMPTS` | 每点最大尝试次数，默认3，整数1–5 |
| `GEO_ADAPTER_MAX_WAIT_SECONDS` | 从点入库起允许等待的秒数，默认21600（6小时），有限非负数；0表示首次耗尽且入库时间已过去就写 failed |

`geo_adapter` 仍使用 `adapter` 身份，单独令牌至少授予 `read_types=["gps_point", "gps_geocode"]`，不需订阅；若两进程共享令牌，则在旧 Ear 的七类基础上增加 `gps_geocode`，共八类。旧 `ear-adapter` 仍只检查其七类输入。活动提取 extraction 身份须额外读取 `gps_geocode`。已有存储部署由运维核对 `gps_geocode` 的登记和读取授权，并按存储轮廓显式完成登记、身份签发和授权。

日志仅输出计数、状态和异常类，不输出凭据、坐标或地名。缓存包含地点数据，置于被忽略的数据目录，`geo-cache.sqlite3*` 也全局忽略。运行单个 geo-adapter 进程，按所用地图服务的限速要求配置间隔。
