---
audience: human
doc-type: proposal
status: proposed
based-on: 2026-12-13 组会（服务端有五种录音传输接口、同意统一用 EarLink）；EarRecorder 负责人 2026-12-14 决定只留两条上传通道；origin/dev 0404583 的 ingest、materials、device-exchange 实现
generated-by: Claude
generated-at: 2026-12-14
---

# 手机录音只走两条上传通道

**提议：** 设备录音只保留两条上传通道。主通道是 [EarLink 设备交换](../modules/device-exchange.md)；备用通道是同一账号、同一设备身份下的 HTTPS 材料上传。其余为兼容保留的收件入口，在手机端和桌面端都切换完成后下线。

手机端（EarRecorder）已按本提案实现客户端，备用通道在服务端支持前自动停用。服务端是否采纳、何时下线旧入口，由服务端负责人决定。

## 现状：五种录音收件入口

| # | 入口 | 代码（`modules/core/ingest/src/ear_ingest/`） | 身份 | 回执 |
|---|---|---|---|---|
| 1 | `POST /api/v1/record` 及 `/api/v1/instances/{instance}/service/api/v1/record`；配对设备经 `/api/v1/pair` 后用证书 pin 直连同一路由 | `app.py`、`record.py`、`pairing.py` | 共享 Bearer 或旧配对设备 | 旧模式无持久回执；原生模式为 intake ID |
| 2 | `POST /api/v1/relay` 加密中继（手机另有 HTTP 回退中继） | `relay.py` | 旧配对设备 | 同 1 |
| 3 | `POST /api/v1/source-materials` | `material_http.py` | 旧配对设备，单设备 | 材料回执 |
| 4 | 旧 EarLink 多对端同步（手机 `earlink_sync`） | `earlink.py` | 旧 EarLink 对端 | EarLink 本地回执 |
| 5 | EarLink 设备交换 `material.prepare` / `material.submit` | device-exchange 工作进程 | 账号下登记的设备 | 材料回执 |

1–4 都属于单机收件服务 `ingest`，不感知多用户账号。只有 5 按账号登记设备、按来源去重。两个客户端分别用了其中不同的几种，桌面端仍有使用旧接口的情况。

## 目标：两条通道

### 主通道：EarLink 设备交换（不变）

沿用 [device-exchange](../modules/device-exchange.md) 的邀请、兑换、`prepare` / 附件 / `submit` 和回执语义。手机和桌面都作为设备接入，业务层不区分角色。

### 备用通道：HTTPS 设备材料上传（新增）

用途：EarLink 连不上（中继不可达、UDP 被封、SDK 故障）时，设备仍能用普通 HTTPS 把材料交到同一实例。它和主通道共用设备登记和回执库，只换传输方式。

拟议契约（手机端已按此实现，可调整，但两端须同步）：

1. **凭据**：`POST /v1/devices/redeem` 的响应增加可选字段 `https_upload: {credential}`。这是该设备专用的上传凭据，只能提交材料，不能读取原件，不是账号令牌。撤销设备时一并失效。不返回此字段即表示实例不提供备用通道。
2. **鉴权**：`Authorization: Device <device_id>.<credential>`。来源和账号由服务端按设备登记确定，客户端不能自选。
3. **接口**，参数与 EarLink 命令一致：
   - `POST /v1/device-materials/prepare`，JSON `{material, attachment}`，返回 `{upload_required:true}` 或 `{upload_required:false, receipt:{id,state,duplicate}}`。
   - `PUT /v1/device-materials/{material_id}/attachment`，请求体为原始字节，带 `X-Content-SHA256`（小写十六进制）和材料的 `Content-Type`。200 只表示暂存，不是收件。
   - `POST /v1/device-materials/submit`，JSON 同 prepare，返回持久回执 `{id,state,duplicate}`。
4. **去重**：两条通道共用同一张按 `(来源, material_id)` 去重的回执表。同一材料先后从两条通道到达时，后到的一次返回 `duplicate:true` 和同一个 `id`。
5. **错误**：401/403 表示凭据无效或已撤销；404/405/501 表示实例不支持，客户端停用备用通道并在 24 小时后重新探测；其他错误由客户端退避重试。
6. **限制**：只接受 HTTPS；单附件上限与 EarLink 一致（256 MiB）；材料类型首轮只有 `recording_audio` v1 和 `recording_context` v1。

客户端的切换规则：网络在线，但某份材料经 EarLink 连续 10 分钟没有送达，就改走 HTTPS。EarLink 恢复后，已用 HTTPS 取得回执的材料不再重发。

## 下线

前提：手机端和桌面端都发布了只用两条通道的版本，且现有设备已重新配对到新实例。之后：

- 删除入口 1–4（`/api/v1/record` 两条路由、`/api/v1/pair`、`/api/v1/relay`、`/api/v1/source-materials`、ingest 的旧 EarLink 接收端）以及只为它们存在的旧 Brain inbox 写入模式、原生队列的单设备限制配置（`EAR_INGEST_NATIVE_PHONE_*`）。
- `ingest` 中仍有用的部分（如 `transcription` 实时转写转发）是否保留，单独评估。它不是录音上传通道，不在本提案范围内。
- 旧 Ear（EarRecognition）只能从入口 1 收录音，入口 1 下线后即与新链路断开。转写改由新 Ear 自己的录音运行时或计算服务 `inference` 承担。
- 更新[手机协议](../modules/phone-client-protocol.md)、`modules/core/ingest/README.md`、[独立手机采集](phone-recorder-extraction.md)中描述旧入口的部分。

## 影响模块

- 设备交换 / API：兑换响应新增字段；新增三条 `/v1/device-materials/*` 路由，复用设备登记和材料收件。
- 源材料收件：回执表须对两条通道统一去重。
- ingest：入口 1–4 下线。
- 桌面端：从旧接口迁到 EarLink。

## 验收

- 两个账号、各一台合成设备：EarLink 和 HTTPS 分别提交同一 `material_id`，只生成一份收件，第二次为 `duplicate:true` 且 `id` 相同。另一账号查不到。
- 撤销设备后，HTTPS 凭据立即返回 401/403，已收材料保留。
- 不支持备用通道的实例对三条路由返回 404，旧版客户端行为不变。
- 入口 1–4 下线后，现有生产实例的手机和桌面上传均经两条通道之一完成，并有持久回执。
