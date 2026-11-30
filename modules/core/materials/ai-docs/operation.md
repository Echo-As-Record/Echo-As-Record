---
audience: ai
doc-type: guide
based-on: 当前服务端实现、手机协议以及用户确认的采集与分派边界
---

# 源材料收件配置与验收

默认关闭。隔离验收时，为配对 `ear-ingest`（直连和中继看见同一状态）设置 `EAR_MATERIAL_ROOT`（绝对实际路径，当前 UID 持有的 `0700` 目录）和 `EAR_MATERIAL_POLICY`（`0600` 的常规 JSON 文件）。两路径及其父目录由可信部署者管理，不使用符号链接。接收仅接受已单独配对的设备令牌，不接受共享接收令牌。不在新旧实例共用真实手机或复用无配额目录做试跑。

合成示例配置：

```json
{
  "targets": [
    {"id":"speech","accepts":{"recording_audio":[1]}},
    {"id":"places","accepts":{"gps_points":[1]}}
  ],
  "routes": [
    {"source":"phone:synthetic-device","kind":"recording_audio","versions":[1],"target":"speech","max_bytes":134217728},
    {"source":"phone:synthetic-device","kind":"gps_points","versions":[1],"target":"places","max_bytes":65536}
  ]
}
```

目标名是部署配置选择，不是客户端输入。`accepts` 描述目标 worker 的格式能力，一个来源的一种材料只配一个目标。改策略文件后重建收件进程实例；旧队列仍要保留旧目标，直到处理或由管理员决定如何结束。不提供自动改派、业务写入复跑或历史扫描。

录音目标以同一接收 UID 访问收件卷：`uv run ear-material-dispatch --root <材料卷> --target speech --kind recording_audio --recording-root <原生录音卷>`。只转交一件；要消费下一件，外部再调用。正常录音识别仍由 `ear-native-worker` 负责，隔离验证应先在空卷建立其明确切换点。不要为了重放旧任务重新创建原生录音卷或回拨切换点。

GPS 目标：`uv run ear-material-dispatch --root <材料卷> --target places --kind gps_points`。使用专用适配器进程，仅该进程注入 `EAR_MATERIAL_GPS_STORAGE_URL` 和既有 `adapter` 写入身份的 `EAR_MATERIAL_GPS_STORAGE_TOKEN`（需可读 `gps_point`）；只写 GPS 类型。没有新增授权机制或把写权限发给手机。地点归属继续由原有归属模块完成，逆地理编码仍是另一路。存储命名空间区分已核验的来源，同来源重复点按规范后的采样时间和坐标去重。

`accepted` 是收件已提交，`dispatched` 是下游已确认收件/写入，`rejected` 是下游明确判定格式不可消费；同一 ID 重传返回当前状态。目标临时故障则保留待办，显式重试。录音下游按稳定材料绑定去重，GPS 使用固定记录 ID 与请求 ID。这里是可重试的持久交接，不承诺跨库 exactly-once。禁用新入口时移除收件环境配置，不删除卷，不把旧积压迁给新目标。

队列用 SQLite WAL（仅同主机受信本地文件系统）；接收阶段同时可能占用上传暂存、收件暂存和 WAL/数据库空间。运维需设置专用私有卷与配额，按并发预留空间、监控积压和磁盘；不把收到成功的旧数据自动转存或回填。确认投递或明确拒绝时逻辑删除材料字节，保留幂等元数据；SQLite 空页/WAL 不等于安全擦除，备份和保留应按私有数据管理。尚未交付生产配额、生命周期维护或跨主机队列。
