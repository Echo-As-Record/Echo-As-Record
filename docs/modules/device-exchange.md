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

## 实例管理员：多端同步

管理员用自己的受管登录身份打开「设置 → 多端同步」。在[从零安装的受管实例](../../deploy/fresh-host/README.md)上，站点准入设备交换后，点 **启用模块**。安装制品包含固定版本的 EarLink SDK；无需另下 EarLink、手写服务单元或给 Web API 开网络。模块使用一个独立工作进程，与 API 通过私有 Unix 套接字通信。所有账号共用连接配置；「我的设备」仍按账号生成邀请、列出和撤销设备。

如果站点安装时选了 `account-purge-v1`（按户清除在线数据），该配置要求实例从未启用设备交换，因此不能再在网页中打开受管设备模块。关停工作进程只会停止传输，不能作为「设备数据不存在」的证明。

普通用户需要的是站点发行方交付的**工作进程镜像**，不是 EarLink 源码或访问令牌。维护者可用受权 checkout 在构建机制作镜像；安装端只接收已审核的不可变镜像标识。仓库没有内置一个可匿名拉取的官方镜像地址，不要用可变标签、把私有 SDK 拷进公开仓库或把 Git 凭据传进容器来绕过这个条件。

启用后，先等宿主确认，再点「重新读取设置」。请求已保存不等于进程已经启动；宿主上次确认启动，也不能替代当前连接检查。**停用模块**会停止设备传输，保留端点身份、配对和材料；**重启此模块**用于重新加载运行配置，不重启 Web API。两者都不同于下方的「允许配对新设备」。旧的进程内和外部运维侧车组合仍可用，但不显示宿主启停控件。

- **允许配对新设备**默认为开启。关闭后立即停止新邀请、兑换和未完成的配对，并使旧邀请失效；重新开启后需重新取码。已配对设备的材料传输不受这个开关影响。要断开某台已配对的设备，在所属账号的「我的设备」撤销。
- **实例对外 HTTPS 地址**只读，来自 API 部署的 `server.external_https_origin`。邀请中的地址来自设备交换进程；两者应一致。手机先访问这个地址兑换邀请，再通过 EarLink 连接。中继 URL 是另一处地址，不能用它替代实例域名。
- **中继**可关闭或指定 HTTPS 地址。QUIC 端口留空时使用 SDK 默认，不从 HTTPS URL 的端口推断。凭据可保留、替换或清除，页面只显示是否已配置。已配置凭据时更换中继地址或 QUIC 端口须显式替换或清除。网页不负责向中继运营方申请准入，不修改防火墙和出站允许列表。
- 保存页面会校验修订号。另一管理员先保存时，重新读取后再决定是否修改。配对开关立即生效；中继配置分别展示已保存值和运行值。显示**待重启**时，受管模式点「重启此模块」，等宿主确认后再读取运行值；只点保存不会触发重启。使用旧的自定义部署时，由运维人员在维护窗口重启实际承载 EarLink 的进程。手机保存配对时取得的连接信息；更换域名或中继后，应另测已配对设备能否重连。若设备仍使用旧地址，启用新配对并用新的邀请更新连接，不要删除已收材料或清除手机数据。
- **连接检查**只检查当前运行配置，不接收自定义探测地址，不发送中继凭据。服务能响应、入口地址一致、服务器到中继的传输层连接可用，是不同的结论；都不能替代中继准入、QUIC 或外网设备材料回执验收。

**迁移到另一台服务器。** 新实例先配置正确的外部域名和 HTTPS 反代，选择进程内或侧车模式，准备受保护的状态卷、账号准入和按户材料目录，并接好录音消费者。迁移同一实例时，先停止旧实例的交换进程，受保护地搬迁完整 `state_dir`（含端点身份、SDK 信任、设备登记及管理员设置），同时按原绑定另行迁移账号和材料库；不要让新旧进程同时使用同一身份。新建独立实例则使用全新身份并重新配对。检查域名、DNS、监听和到获准中继的出站规则后，用外网设备取得一份合成材料的持久回执，再判断迁移成功。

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
