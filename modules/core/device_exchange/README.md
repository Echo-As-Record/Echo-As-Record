---
audience: human
doc-type: reference
---

# 设备交换

新版 Ear 的可选核心模块，在已配对设备和服务端之间传输材料命令与文件。它核验设备身份和账号准入，把材料交给[源材料收件](../materials/README.md)持久保存、确认和分派。它既不是旧手机协议接收端，也不是 Web 代理或后台同步服务。

模块拥有独立的网络工作进程。启用受管部署时，宿主运行由模块提供的 `ear-device-exchange-worker`；锁定版本的 EarLink SDK 随工作进程一起构建，无需用户另装或维护 EarLink 服务。Web API 只通过私有 Unix 套接字与它通信，API 本身不因此取得 IP 网络。停用或重启不删除端点身份、配对关系或每户的材料库。

- [协议、账号权限和 opt-in 实例配置](../../../docs/modules/device-exchange.md)
- [运行和验证入口](ai-docs/implementation.md)
- [可丢弃 fresh-host 的分层交付验收](ai-docs/fresh-acceptance.md)
