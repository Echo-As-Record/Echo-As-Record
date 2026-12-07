---
audience: human
doc-type: reference
---

# 设备交换：EarLink 材料提交

设备交换是可选核心能力。手机主动连接新版 Ear，使用现有 EarLink SDK 的双向控制流和附件流。业务层不区分 PC 与服务器角色。收件、分派和结果浏览继续由各自模块负责。此入口不使用旧 `recording.import`，不复用旧配对，不代替现有 HTTPS 上传。

## 网页配对与权限

在已登录的 Ear HTTPS 页面打开「设置 → 我的设备」。`POST /v1/devices/invitations` 创建短时一次性邀请，返回可扫描的二维码矩阵及可粘贴文本 `ear-device-pair:?origin=…&token=…`。邀请码不是账号令牌；只能在该实例兑换，且不应复制到日志或第三方网页。

设备在本机保存自己的 EarLink 密钥。它通过已确认的同源 HTTPS 向 `POST /v1/devices/redeem` 提交 `token`、`endpoint_id`、`name`，请求带同源 `Origin` 而不带账号令牌。服务端返回 SDK 邀请 `invite`、设备 ID `device_id`。仅在 Iroh 认证的端点符合预登记身份时允许配对；网页展示的邀请不直接授予业务或管理员令牌。普通用户只能列出、撤销自己登记的设备。撤销不删除已收材料。

App 用同源 HTTPS 打开已配对实例的 Ear Web，网页仍按账号登录与访问控制读取；不将设备密钥注入 Web。中继只转发加密流量，不授予材料收件权限。若部署用了人工审批型中继，自助体验仍取决于该中继准入配置；此入口不替中继自动申请审批。

## 独立材料交接

每个材料分别执行 `material.prepare`，按需要发附件，再执行 `material.submit`。两条命令的业务参数一致：

```text
material: {kind, version, material_id, captured_at, ended_at?, media_type, capture_id?}
attachment: {name, size, sha256}
```

元数据遵循[现有材料契约](../../contracts/source-material/source-material-v1.schema.json)。`material_id` 在同一来源内固定，`capture_id` 用于关联同一采集段，不合并收件。首轮格式：

- `recording_audio` v1：手机发送 `audio/mp4` 原始 M4A；服务端也接受 `audio/wav`。材料送已有录音分派。
- `recording_context` v1：`application/gzip`，保存原始 gzip JSONL；独立归档，不自动生成 GPS 或手机状态记录。没有 Context 授权时不产生该材料。

`prepare` 返回 `{upload_required:true}`，或在持久材料已存在时返回 `{upload_required:false,receipt:{id,state,duplicate}}`。附件流 ACK 不等于收件。`submit` 的 `{id,state,duplicate}` 才是材料持久回执；`accepted`/`dispatched` 不代表转写或笔记已生成，`rejected` 不允许清理本地原始材料。业务错误返回 `{error:…}`。重试沿用原材料 ID、元数据和附件；不要用变更的内容覆盖同一材料 ID。两个附件可以分别完成，不用为了 Context 再次入队已确认的音频。

## 本地或隔离验收配置

由主机显式安装可选依赖 `uv sync --locked --package ear-api --extra device-exchange`。使用受管生产账号模型与配置的外部 HTTPS origin。在 API 进程设置 `EAR_API_DEVICE_EXCHANGE_CONFIG` 指向所有者私有的配置文件；未设置则行为不变。文件形状示例（路径须预先创建，彼此物理隔离并符合 `0700` 要求）：

```json
{
  "state_dir": "/srv/ear-test/device-exchange",
  "bind": "127.0.0.1:0",
  "accounts": {
    "test-account": {
      "root": "/srv/ear-test/materials-test-account",
      "audio_target": "speech"
    }
  }
}
```

以上回环仅适合本机测试。公网使用明确配置的中继或经过审核的直连地址。本配置仅允许指定账号的设备使用原生录音和 Context 收件能力；添加或撤销设备无需改文件。录音消费者复用[既有材料分派](../../modules/core/materials/ai-docs/operation.md)，需另部署和核验该账户专用的录音队列。每户材料根应预留暂存、归档和数据库空间。

API 没有 IP 网络的实例，可改以 `EAR_API_DEVICE_SOCKET_CONFIG` 组合宿主侧车；它与 `EAR_API_DEVICE_EXCHANGE_CONFIG` 互斥。API 配置只含 `socket_path` 与独立 `bearer`，两端均用私有文件加载，Socket 权限须为 `0600`。只有已经核验既有 HTTPS 反代会校验并重写准确的 Host 和 Origin，才启用 `EAR_API_DEVICE_REWRITTEN_INGRESS=1`；不信任普通转发头，写请求仍要求准确 Origin。该模式不修改宿主防火墙或自动授予中继。没有到侧车的可用 Iroh 路径时，即使 HTTPS 页面可载入、接口鉴权正常，也不能认为已可扫码传输。
