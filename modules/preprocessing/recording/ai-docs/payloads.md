---
audience: ai
doc-type: reference
based-on: 原生录音音频转换、时序记录契约与 GPS 逆地理编码契约
---

# 时序记录的 payload 字段：录音、位置与历史手机状态

本文描述预处理后入库的记录。[源材料协议](../../../../contracts/source-material/source-material-v1.schema.json)描述上传元数据，文件内容另传。应用按 [时序记录契约](../../../../contracts/records/sequential-record.schema.json) 的 `data_type` 选择 payload；通用视图可直接展示 `display_text`。存储补齐 `version=1` 和 `ingested_at`。以下示例均为合成数据。

| 数据 | 完整 JSON 示例 |
|---|---|
| 录音 | [原文件引用](../../../../contracts/records/examples/sequential-record.audio-ref.valid.json)、[环境声](../../../../contracts/records/examples/sequential-record.ambient-sound.valid.json) |
| 语音 | [转写](../../../../contracts/records/examples/sequential-record.transcript-segment.valid.json)、[局部说话人](../../../../contracts/records/examples/sequential-record.local-speaker.valid.json)、[声纹](../../../../contracts/records/examples/sequential-record.voiceprint.valid.json) |
| 位置 | [GPS 点](../../../../contracts/records/examples/sequential-record.gps-point.valid.json)、[地图解析](../../../../contracts/records/examples/sequential-record.gps-geocode.valid.json) |
| 历史手机状态 | [快照](../../../../contracts/records/examples/sequential-record.phone-snapshot.valid.json)、[变化事件](../../../../contracts/records/examples/sequential-record.phone-event.valid.json) |

字段可扩展。声明为可空的必填字段仍须提供键，未知时填 `null`。Schema 校验单条记录的结构；引用是否存在、是否属于同一录音、时间范围和向量维度一致性需结合生产代码或关联数据检查。

## 原生录音共同约定（ear_adapter）

- 外层事件时间一律 UTC。按 `audio_ref_id` 关联同一录音，按事件区间定位片段，不从记录到达顺序推断其他阶段已完成。
- `audio_ref_id`、`local_speaker_id`、非空的 `voiceprint_id` 和 `transcript_segment_ids` 内的值是记录 UUIDv7。未识别出真实人物不影响显示局部标签。
- `upstream` 只用于排查，记录源材料及关联片段标识；不要依赖它做业务判断。
- `collection_channel_id` 来自可信收件或进程配置。每条输出的 `payload.source_system` 由预处理器写定：原生识别是 `ear-native`。它区分材料系统，不是渠道实例，也不参与账号鉴权。
- 不写置信度：原生录音不输出转写和环境声置信度（设计：不使用置信度；原始数据只来自确定计算）。

## audio_ref：一段录音

时间为整段录音。

| 字段 | 说明 |
|---|---|
| `file_ref` | `{path, sha256, size}`，path 相对数据根目录，受管任务引用本账号 spool 中的原始音频 |
| `media_type` | 例如 `audio/mp4` |
| `upstream` | `service`、`capture_id`、`record_id`、`group_id` |

## local_speaker：一个音频块里的一个说话人

时间为这个说话人在该块里所有转写段的范围。**只在一个分离作用域（单个音频块）内有意义**：两个块里的 `S1` 是两条不同的数据，是否同一人由 归属 通过声纹判断。

| 字段 | 说明 |
|---|---|
| `audio_ref_id` | 所在录音 |
| `label` | 录音中的局部标签，例如 `S1` |
| `upstream.diarization_scope_id` | 分离作用域 |

## voiceprint：一条声纹（归属结果到人物）

每个生成了声纹向量的局部说话人一条。语音太少或质量不合格时不生成，这个说话人就没有声纹。时间为生成它所用的转写段范围。

| 字段 | 说明 |
|---|---|
| `local_speaker_id` | 对应的局部说话人 |
| `audio_ref_id` | 所在录音 |
| `embedding` | `{values, shape, dtype, provenance}`：向量直接放在 payload 里（ECAPA 为 192 维，约 2 KB）；`provenance` 含归一化方式等，可能为 null |
| `sample_quality` | 样本质量，可能为 null |
| `transcript_segment_ids` | 生成向量所用的转写段（不一定是这个说话人的全部发言） |
| `model_version` | 声纹模型版本 |
| `upstream.resolution_id` | 上游说话人处理标识 |

`embedding.values` 是非空、非全零的一维有限数值数组；`shape` 为单项数组，其值等于向量长度。`dtype` 为 float16、float32 或 float64。证据段 ID 非空、不重复，均引用该局部说话人的转写。不同模型可以有不同维数，合成示例使用短向量。

## transcript_segment：一段转写

| 字段 | 说明 |
|---|---|
| `text` | 模型原始输出，不包含用户纠正 |
| `language` | 可能为 null |
| `local_speaker_id` | 说话人 |
| `voiceprint_id` | 该说话人的声纹；没有声纹时为 null。活动提取 通过它查归属关系得到人物（与 活动提取 的草案一致） |
| `overlap` | 是否与他人重叠 |
| `audio_ref_id`、`model_version` | 原录音引用、识别模型版本 |
| `upstream` | `speech_segment_id`、`audio_chunk_id`；外层时间为这段讲话的实际区间 |

## ambient_sound：一个环境声事件

| 字段 | 说明 |
|---|---|
| `label` | 模型原始类别 |
| `taxonomy` | 分类体系，例如 `audioset` |
| `audio_ref_id`、`model_version` | 原录音引用、声音分类模型版本 |
| `upstream.audio_event_id` | 上游事件标识；事件时间可与讲话重叠，无需转写引用 |

GPS 和手机状态不是录音模块的输出。位置转换与归属见[位置预处理](../../location/README.md)。

## phone_info：历史手机状态

仅约定[已有合成样例](../../../../tests/fixtures/observations.json)的读取格式。旧 `phoneContext` [只归档](recording-intake.md)，当前没有自动提取这些记录的写入器。两类均含 `source_system`，外层起止时间为同一采样或变化时刻。

- `kind=snapshot`：`state` 是非空对象，已知字段有电量 `battery_percent`（0–100）、是否充电 `is_charging`、是否锁屏 `is_locked`（布尔）。缺字段不表示 false。追溯用 `upstream.context_snapshot_id`。
- `kind=event`：`event_type` 标识事件，如 lock。`details` 提供 `field`、`kind`、`before`、`after`；当值类型为 boolean，前后值均为布尔。追溯用 `upstream.context_event_id`。

## gps_point：一次定位

每条记录表示一个 WGS84 点，`latitude` 范围为 [-90, 90]，`longitude` 为 [-180, 180]，单位为度。`accuracy_m` 是非负米数或 null，未知精度不填 0。

当前 `material-gps` 与 `location-upload` 均写入 `sampled_at`，分别使用 UTC 和保留输入时区的时间。时间须含明确偏移（拒绝 -00:00），与外层 UTC 起止时间代表同一瞬间。旧记录可无此字段，按 `event_start` 读取。

## gps_geocode：一个 GPS 点的地图结果

依据[已采纳提案](../../../../docs/proposals/gps-reverse-geocoding.md)，由独立 `geo_adapter` 写入；作为活动提取所用的地理原始证据，地点归属另行维护。机器定义在 [raw-record Schema 的 gps_geocode 定义](../../../../contracts/records/raw-record.schema.json)，合成示例见 [gps-geocode](../../../../contracts/records/examples/raw-record.gps-geocode.valid.json)。来源继承对应 gps_point，时间相同；去重键 `{gps_point_id}:geocode:{provider}`。

| 字段 | 说明 |
|---|---|
| `gps_point_id` | 对应原始点 UUIDv7；作为 unreferenced_by 的引用字段 |
| `status` | ok / no_result / failed，三者都解除活动提取的 geocode_pending |
| `provider`、`language` | amap / zh-CN 或 nominatim / zh-CN（OSM 无中文名时为当地名称）；非法坐标为 invalid / null |
| `formatted_address` | 完整地址，未知为 null |
| `country`、`province`、`city`、`district`、`township`、`street` | 行政区和街道，未知为 null；高德直辖市的 `city` 取省级名称（如“北京市”） |
| `building_name`、`building_type`、`building_distance_m` | 最近楼宇的名字、原始类型和距离（米）；筛选规则见[提案第3节](../../../../docs/proposals/gps-reverse-geocoding.md#3-payload草案以契约为准)。高德仅取200米内候选，Nominatim 距离恒为 null；无楼宇时三项均为 null |
| `query_coordinate` | `{latitude, longitude, crs}`，实际请求坐标，provider=invalid 时为 null；crs 为 WGS84 / GCJ-02。原始 WGS84 先取四位小数用于缓存，再按 provider 转换 |

no_result / failed 的地址及楼宇字段为 null；failed 仅表示瞬态重试耗尽且自 ingested_at 起超过最长等待（`GEO_ADAPTER_MAX_WAIT_SECONDS`，默认6小时），或坐标非法。后者 provider 固定为 invalid，除 gps_point_id、status、provider 外所有字段均为 null。暂时故障未超时不写记录，结束本轮后下轮重试；配置/鉴权错误不写记录。失败响应正文与 key 不进入 payload。换 provider 不覆盖旧记录；当前自动扫描只补完全没有结果的点。
