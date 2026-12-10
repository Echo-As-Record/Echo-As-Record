---
audience: ai
doc-type: guide
based-on: 原生录音预处理源码与 GPS 逆地理编码实现
---

# 适配器：实现说明

录音的收件队列和原子发布详见[收件协议](recording-intake.md)与[录音预处理](recording-preprocess.md)。[音频转换器](../src/ear_adapter/_audio.py)将转写、局部说话人、声纹和环境声关联到同一录音；[发布信封](../src/ear_adapter/recording_envelope.py)为它们绑定可信渠道和可读文本。新录音不经外部 Evidence 服务，不产生 GPS 或手机状态记录。

## 8. GPS 逆地理编码实现

依据[已采纳提案](../../../../docs/proposals/gps-reverse-geocoding.md)。命令、授权与环境变量以[模块入口](../../location/README.md#gps-逆地理编码)为准。

- `geo_adapter/providers.py`：`Provider` 协议及 `AmapProvider`、`NominatimProvider`，归一化 payload。协议依据[高德逆地理编码](https://lbs.amap.com/api/webservice/guide/api/georegeo)、[Nominatim reverse](https://nominatim.org/release-docs/latest/api/Reverse/)。楼宇筛选遵循[提案第3节](../../../../docs/proposals/gps-reverse-geocoding.md#3-payload草案以契约为准)：高德合并商务住宅 AOI/POI 后取最近候选，`BUILDING_MAX_DISTANCE_M = 200`；忽略缺名称、无效或缺失距离的候选。Nominatim 使用 `zoom=18`，只从楼宇字段取名称，距离留 null。通用 User-Agent 为 `EchoAsRecord-GeoAdapter/0.1`。不跟随重定向。
- `china.json`：从 [Natural Earth 官方仓库的 1:110m countries](https://github.com/nvkelso/natural-earth-vector/blob/master/geojson/ne_110m_admin_0_countries.geojson) 提取中国 geometry，数据为[公有领域](https://www.naturalearthdata.com/about/terms-of-use/)。用作服务路由和坐标转换的粗分辨率陆地掩膜，覆盖主陆地和海南；离岸小岛、边境和海岸存在分辨率误差。射线法避免传统矩形误包含日本、韩国、蒙古等地区，境外坐标保持 WGS84。
- `geo_adapter/runtime.py`：`Runner` 每次取待处理集合第一页100点，写后重查第一页，不用偏移游标扫描正在缩小的集合。存储 memory/PostgreSQL 的 `unreferenced_by` 新增 raw 引用方支持，有版本引用方仍只看未替代当前版。引用字段是 payload 顶层字符串，与 `place_attribution.subject_id` 的查询方式一致，不需要额外 registry 字段，也不把 gps_point_id 设为全局唯一（允许未来不同 provider）。
- `Cache` 使用 data root 下 SQLite，文件0600。WGS84 四位小数取整后转换、请求并保存；解析缓存命名空间为 `amap:v2` / `nominatim:v2:<reverse URL>`，隔离旧解析结果；缓存键含 provider、服务端地址、语言和实际查询坐标，payload 中 query_coordinate 保留真实请求值。`ok`/`no_result` 持久缓存，`failed` 不缓存；无 TTL。每点重新附加自身 gps_point_id 和时间。改变服务端可隔离缓存，但已写存储的点不会自动重查；换 provider 的历史补写需另行显式操作，本扫描器只处理无任何结果的点。
- 地图超时/传输错误、HTTP 429/5xx、无效 JSON/结构与高德瞬态错误按次数上限重试，退避1、2、4、8秒。耗尽后停止整轮请求；`Runner.resolve` 在尚未超时返回 None，不写存储，下轮重扫；只有注入的 `wall_clock`（默认 UTC 墙钟）减 `point.ingested_at` 严格大于 `max_wait`（环境变量 `GEO_ADAPTER_MAX_WAIT_SECONDS`，默认21600秒）时返回 failed，写后仍停止本轮。`clock` 单调时钟仅用于限速，不能与入库时间比较。`deferred` 用存储 count 统计停止时剩余全部待处理点（含未请求的后续页）。非法、非有限或越界坐标直接返回 provider=invalid、status=failed，其余地图字段全 null；不选 provider、不查缓存、不请求地图，写后继续。HTTP 其他非成功状态、无效 key/权限/配置停止，不记录响应体。Nominatim 明确 `Unable to geocode`（含404）及高德成功空结果为 no_result。未识别的高德错误保守作为配置错误，不伪装成功或无结果。
- 原始记录使用 `ear_contract_primitives.ids.deterministic_id`，来源继承 GPS 点，时间保持相同，版本 `geo/0.1.0`。存储去重键为 `{gps_point_id}:geocode:{provider}`。写入 CommitUnknown 使用同一 ops/context/request_id 最多重放三次；仍未知/存储不可用交给下轮扫描，绝不转换为地图 failed。进程重启靠存储引用查询与确定性 id/去重键恢复，不靠缓存判断完成。
- CLI 复用模块 SDK 的间隔校验与脱敏 JSON 输出。扫描前显式检查两类读权限；信号只设置停止标志，在当前点处理结束后停。超时是 HTTP 各阶段上限；限速是单进程，多个进程不共享速率预算。
- 测试 `tests/test_geo.py`、`tests/test_geo_cli.py` 用 MockTransport/替身，不请求地图服务；`test_storage_integration.py` 的 GPS 用例沿用 PostgreSQL/NATS 双门控。真实地图、真实凭据、持久存储及实际进程信号须另行联调。
