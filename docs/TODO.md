# Ear 服务端待办

只记录已经明确、但推迟到后续阶段处理的事项。到达对应阶段时逐项验收，完成后随改动移除。

## 原始数据上传接口定稿前

- [ ] 与 EarRecorder、EAR Desktop 核对[公共模型](../API-Standard.md#原始数据公共模型)：统一首批 `type`、`source_type` 的拼写和语义，确认各端自有 `format` 的命名空间、版本及说明维护方。确认 `capture_note` 长度上限（建议 4096 个 Unicode 码点）。
- [ ] 按[开发期 multipart 映射](../API-Standard.md#原始数据上传)完成两端联调。用同一份合成文件核对直传、经 EarLink 转发和重试：原件、ID 和全部采集字段保持一致；另测未知来源、瞬时事件、批量采样边界及同 ID 不同采集说明的冲突。

## 旧版数据迁移前

跨阶段跟踪：[个人数据交换 #112](https://github.com/Echo-As-Record/Echo-As-Record/issues/112) · [旧数据备份和迁移 #113](https://github.com/Echo-As-Record/Echo-As-Record/issues/113)

- [ ] 三端约定独立转换工具的输入、输出和失败清单。明确旧 ID 映射与重复转换去重、关联保留、缺失采集设备和事件时间的处理；用合成备份验证重复执行不会重复建档或静默丢失数据。
- [ ] 演练备份、恢复、转换和用户手动导入，核对原件数量、字节数、摘要、关联和失败项。保留已验证可恢复的独立备份；升级不自动清理旧数据，清理须经用户确认。若升级必须先清空本地数据，先验证备份可独立恢复并明确回退步骤。

## 开放原始数据删除或实际升级存储前

- [ ] 实现[指定副本删除](../API-Standard.md#副本与删除)前，处理与上传、下载的竞争和同 ID 重建，确认不会误删其他副本。当前不提供原始数据删除接口。保留来源记录时，同一原始数据 ID 再上传不能重复创建基础记录；须另行确定用户已删除基础记录后的重建语义。
- [ ] 在合成实例中演练数据库和原件目录的成套备份、恢复和异常中断后的对账。明确临时文件、未关联原件的报告与人工处理流程，不自动清理未确认的数据。

## 处理器和记录跨端联调前

- [ ] Tenon 已接入合成测量包和 [短录音转写](https://github.com/Echo-As-Record/ear-speech/blob/9bace52aa32a17dc729ced6beaedc16cb8495cb2/README.md)。切换到标准服务后验证同一模块重装不丢失未撤销的原范围授权、旧任务失效且新增范围需确认，补齐同类多提供者选取、跨版本与故障对账测试。验证格式定义在模块更新、卸载后仍可读取；未识别格式的客户端不得用正文替换结构化内容。
- [ ] 两端核对 `processing_id`、`revision` / `base_revision`、`updated_after` 边界，实测跨日去重、修改时间后移出原范围、分页失败、旧修订冲突与删除后重传。核对 #116 的用户编辑和缓存刷新语义。

## 跨模块共享记录格式

- [ ] 初期由模块开发者自行约定记录格式。不同处理器共用同一格式标识时，结构定义和文本模板必须一致，冲突时拒绝新定义，不覆盖已有格式。后续由 Ear 整理并维护公共记录格式标准，明确命名、版本演进和兼容规则，供处理器和应用共同使用。

## 扩展短录音转写和正式使用前

- [x] [G3.3 隔离硬件对照](https://github.com/Echo-As-Record/ear-speech/blob/9bace52aa32a17dc729ced6beaedc16cb8495cb2/README.md#g33-中文合成语音硬件对照)：验证合成普通话、冷启动与短驻留、模拟授权域切换、中断和空闲回收；不代表真人质量或上线验收。

- [ ] [受限解码器](https://github.com/Echo-As-Record/ear-speech/blob/9bace52aa32a17dc729ced6beaedc16cb8495cb2/tests/audio.py) 已在本机验证合成 M4A/AAC、WAV。后续用目标平台的无个人内容合成录音核对 iOS/Android 容器差异、编码延迟及 ARM64 性能；模块内部停滞超时不得延长平台总时限。
- [ ] [G3](https://github.com/Echo-As-Record/ear-speech/blob/9bace52aa32a17dc729ced6beaedc16cb8495cb2/README.md) 目前限 60 秒和单批有界结果。需针对术语误判、重叠插话遗漏和跨窗断句验证改进，另验长音频、真实授权链路和共享负载，确定模型与算力、跨帧候选的原子提交、外发和费用授权、未知执行状态的人工对账。未经确认不补扫历史、不向外发送任何原件。

## 首次正式发布前

- [ ] 确认官方错误文档 URL 和长期 `type` URI 前缀，协调三端按不兼容变更替换 `https://example.com/problems/`，核对接口、示例和客户端错误匹配。见[错误处理](../API-Standard.md#3-错误处理)。


## 应用网关公开联调前

- [ ] 按 [#116](https://github.com/Echo-As-Record/Echo-As-Record/issues/116) 由 Desktop 和 Phone 验证真实目录、添加与移除、按需授权、停用锁定、升级后旧草稿、未知字段只读和多端冲突。App 交互不得自动同意新增范围。
- [ ] 核对 Tenon 部署、Ear 业务授权与应用私有存储，演练备份恢复、重装及多模块包处置。按 Module ID 迁移前先检查角色、授权范围和历史身份冲突；旧的离线登记仍只接受单模块包。
- [x] 建立[以 Package 为单位的开发模板](https://github.com/Echo-As-Record/ear-package-template)并独立验证，再按模板分离[声音处理器](https://github.com/Echo-As-Record/ear-speech/blob/9bace52aa32a17dc729ced6beaedc16cb8495cb2/README.md)。模板不强制任何 SDK 或语言；区分 Tenon 支持的多模块包与当前 Ear 的单模块登记限制。
