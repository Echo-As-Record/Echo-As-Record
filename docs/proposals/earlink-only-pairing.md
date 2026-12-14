---
audience: human
doc-type: proposal
status: proposed
based-on: origin/dev 的 device-exchange 实现（service.py create_invitation / redeem / approve）与 docs/modules/device-exchange.md；2026-12-14 在 vps-hw 受限模式实例上的部署验收；EarRecorder 负责人 2026-12-14 决定
generated-by: Claude
generated-at: 2026-12-14
---

# 设备配对只依赖 EarLink

**提议：** 新增一种配对方式。网页生成邀请时直接签发 EarLink SDK 邀请，并写进二维码。手机扫码后经中继完成配对，全程不访问实例的 HTTPS 地址。现有的「HTTPS 兑换邀请」方式保留，作为兼容选项。

这样，实例只要能出站连到获准的中继就能接收设备，不再要求手机能访问一个带公认证书、监听 443 的公网域名。手机端（EarRecorder）会同时支持两种二维码。服务端是否采纳、默认用哪一种，由服务端负责人决定。

## 为什么

[设备交换](../modules/device-exchange.md)现在的配对分两段：

1. 手机扫码拿到 `ear-device-pair:?origin=…&token=…`，用同源 HTTPS 调 `POST /v1/devices/redeem`，交出 `token` 和自己的 `endpoint_id`。服务端预登记该端点，再调用 `create_invite` 返回 SDK 邀请。
2. 手机用 SDK 邀请经 EarLink 配对，`approve()` 核对来访端点与预登记的一致。

配对之后的上传只走 EarLink，但第 1 段要求手机能访问实例的 HTTPS origin。[原生 Web 入口](../../deploy/portable/native/README.md#自定义-web-入口)已允许非标准 HTTPS 端口，但仍需要受信域名证书。

2026-12-14 在华为服务器 vps-hw 部署时，这一条成了真机测试的唯一外部依赖：

- 容器只映射了 20000–20009 端口，没有 80/443。当时带端口的 origin 被校验拒绝。
- 拿不到公认证书：HTTP-01 / TLS-ALPN 验证都需要 80 或 443，DNS 验证需要域名管理员参与。
- 改用其它公网入口（别人的网关、域名、隧道）都要第三方批准。

而 EarLink 本身已经提供了经中继的、端点加密认证的连接。中继只接纳在其管理页审批过的设备 ID，实例出站即可。HTTPS 兑换这一步只是在「把这个端点绑到哪个账号」，这件事在 EarLink 配对流里也能完成。

## 设计

### 二维码

```
ear-device-pair:?v=2&invite=<URL 编码的 SDK 邀请（earlink-pair: 开头）>&device_id=<服务端签发的设备 ID>[&origin=<实例 HTTPS origin，可选>]
```

- `v=2` 表示 EarLink 直连配对。没有 `v` 的旧文本（`origin` + `token`）含义不变。
- `invite` 与现在 `redeem` 返回的是同一种 SDK 邀请。
- `device_id` 在生成邀请时签发，归属发起邀请的账号与设备类型，手机按现有方式保存。
- `origin` 只供 App 打开网页查看结果，配对和上传不使用它。

### 服务端

- `POST /v1/devices/invitations` 新增可选字段 `"pairing": "earlink" | "https"`，默认值由服务端负责人决定。
- earlink 模式：
  1. 检查「允许新配对」、模块运行状态和 SDK 邀请位。
  2. 签发 `device_id`，调用 `create_invite(expires_in=…)`。
  3. 登记一个**尚未绑定端点**的待配对记录（账号、设备 ID、类型、截止时间）。
- `approve(request)`：若待配对记录尚未绑定端点，就把 Iroh 认证后的 `request.endpoint_id` 登记为该设备的端点。端点已属其它账号或类型、已撤销时拒绝，规则与现在一致。旧模式「来访端点必须等于预登记端点」的检查不变。
- 过期、撤销、关闭新配对、重启模块时，待配对记录一并失效，复用现有清理。
- 材料收件协议（`material.prepare` / `material.submit` / 回执）与来源绑定不变。

### 安全性

| 方面 | HTTPS 兑换（现状） | EarLink 直连（本提案） |
|---|---|---|
| 邀请凭据 | 一次性 `token`，短时 | 一次性 SDK 邀请，≤ `_PAIR_TTL`（120 s） |
| 端点身份 | 兑换时自报，配对时 Iroh 认证核对 | 配对时 Iroh 认证，当场登记 |
| 账号绑定 | 兑换时 | 生成邀请时（签发 `device_id`） |
| 网络暴露 | 实例需公网 HTTPS | 实例只需出站到获准中继 |

两种方式下，拿到有效二维码的人都能在有效期内配对一台设备，所以二维码仍然只能在已登录页面展示，且不进日志。

### 代价

- 固定 SDK 只有一个邀请位，邀请有效期最长 120 秒。所以二维码要在 2 分钟内扫，同一实例同一时刻只能有一台设备在配对。
- 无法从 App 内直接打开 Ear 网页，除非另行提供 origin 并且手机能访问它。
- 没有 HTTPS 兑换，就拿不到 [两条上传通道](phone-upload-channels.md) 提案里随兑换下发的 HTTPS 备用凭据。用 earlink 模式配对的设备只有 EarLink 一条通道，除非另行设计凭据下发。

## 影响范围

- `modules/core/device_exchange`：邀请生成、`approve`、待配对状态。
- API「我的设备」页面：邀请模式参数、二维码内容。
- `docs/modules/device-exchange.md`：配对流程说明。
- 手机端、桌面端：识别 `v=2` 二维码。

## 原型与验收

我们在部署分支 `deploy/vps-hw-v2` 上实现了原型（不进 dev），热替换到 vps-hw 测试实例上验收：

- prts-a 生成 v2 邀请。
- 测试设备只用二维码里的 SDK 邀请经中继配对，不发任何 HTTPS 请求。
- 上传材料，拿到持久回执，重复提交去重。
- 跨账号隔离、识别出转写记录。
- 旧模式邀请仍可生成。

验收数字补在本 PR 的讨论中。原型的代码只供参考，最终实现由服务端负责人决定。

## 待决定

1. 是否采纳 earlink 模式，以及网页的默认模式。
2. earlink 模式的设备是否需要、以及如何获得 HTTPS 备用凭据，例如配对后经 EarLink 下发。
3. 是否提高 SDK 邀请位数量或有效期，以支持多台设备同时配对。
