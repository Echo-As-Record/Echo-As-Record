---
audience: human
doc-type: reference
---

# 设备交换

新版 Ear 默认安装、由管理员启用的核心模块，在已配对设备和服务端之间传输材料命令与文件。它核验设备身份和账号准入，把材料交给[源材料收件](../materials/README.md)持久保存、确认和分派。它既不是旧手机协议接收端，也不是 Web 代理或后台同步服务。

便携部署由宿主提供隔离的网络运行环境和激活租约，设备模块自行管理网络进程、重启和就绪确认。锁定版本的 EarLink SDK 随模块一起构建，无需用户另装或维护 EarLink 服务。其他受管部署仍可使用独立入口 `ear-device-exchange-worker`。原生和 Compose 便携部署都不直接调用这个内部入口。Web API 只通过私有 Unix 套接字与它通信，API 本身不因此取得 IP 网络。停用或重启不删除端点身份、配对关系或每户的材料库。

账号本人同源 `POST /v1/devices/invitations` 可传 JSON `{"device_type":"desktop"}` 生成桌面邀请；空请求体、`{}` 或显式 `phone` 生成手机邀请。类型绑定在服务端一次性邀请中，设备名称、兑换请求及上传均不能指定来源。`GET /v1/devices` 返回每台设备的 `device_type`。同一端点重配须使用原账号和原类型，即使已经撤销；撤销只停止新上传，不改变既有材料的归属。

历史手机 ID 仍为 32 位十六进制串；桌面 ID 使用独立的 `desktop_` 前缀，来源为 `desktop:<完整设备 ID>`。客户端应把设备 ID 当作不透明值。无需改表，但应同步升级 API、设备服务与读取/清理程序；配对桌面后不可直接让旧版服务写入该库，否则会把桌面来源误识别为手机。

- [协议、账号权限和 opt-in 实例配置](../../../docs/modules/device-exchange.md)
- [运行和验证入口](ai-docs/implementation.md)
- [可丢弃 fresh-host 的分层交付验收](ai-docs/fresh-acceptance.md)
