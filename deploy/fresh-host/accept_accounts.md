---
audience: human
doc-type: guide
based-on: fresh v2 账号开通、受管账号 HTTP 和反馈读写契约
---

# 一次性双用户验收：验证真正的账号就绪与隔离

[验收程序](accept_accounts.py)只用于**可以整体丢弃的专用安装**，不是生产健康检查。它会创建两个普通账号、为每户申请实际运行资源、各写一条带不同合成标记的私有反馈，；默认保留两户和数据，不会重置安装或补造 ready。只有下述显式生命周期验收才会永久清除本轮刚创建的一户。网页看到的是同一套真实 HTTP API，本程序不需要浏览器、数据库直连、Storage 私钥或业务数据。

1. 按[新宿主指南](README.md)在专用测试机完成 bootstrap、root 准入和 `enable-accounts`。默认模式的状态目录必须是服务用户家目录的直接子目录，名如 `ear-acceptance-demo` 或 `ear-accept-demo`。必须已有同代 v2 binding、account-only 服务收据、空的 lane 目录，且 API 中唯一的账号是初始管理员 `owner`。不要把线上目录改名来绕过这些检查。
2. 将**本次安装**的管理员凭据按正常安全交接流程交给运行验收的 UID/GID 1000 用户：私有 `0700` 目录中的普通 `0600` 文件，JSON 含 `subject` 和 `credential`。验收不从服务容器提取凭据，不要把 token 放在参数、环境变量、Shell 历史、终端输出或报告里。
3. 在测试机上明确授权这次写入：

   ```sh
   python3 -IB deploy/fresh-host/accept_accounts.py \
     --state "$HOME/ear-acceptance-demo" \
     --owner-file "$HOME/private-test-credentials/owner.json" \
     --create-two-test-accounts
   ```

默认等待开通 900 秒，可用 `--timeout` 指定 5–3600 秒。程序只通过该代 `/run/ear-<站点标识>-web.sock`（systemd PID 1 创建、`1000:1000/0600`）发送本地 HTTP；无 TCP、外部站点、代理或重定向回退。

**通过意味着什么：** 两个新 bearer 都先确认自己的 `/v1/me`，再各自经历 `uninitialized → POST 202 pending → GET 200 ready`。之后两户用相同请求 ID、不同标记向 `/v1/feedback` 写入创建**禁用**规则的反馈，各从 `/v1/records/feedback/{id}` 读回自己写入的实际内容和来源，交叉读取对方的已知 ID 必须双向返回 `404/not_found`。此外两户分别尝试把对方的角色写为其已具有的 `user`，必须双向返回 `403/admin_required`，管理员最后读回的账号目录不变。仅反馈 202、同名路由 404、无账号 pending 或没有写后读回都不能通过。

**不代表：** 这不是任意业务路径越权审计，也不声称直接用一户的内部 Storage 凭据访问过另一户的端口。程序不启动常驻调度、不启用录音/提取、不提交媒体、不调用模型，不证明公网、GPU、RPC 或反馈实际处理完毕。输出仅为汇总计数，不输出凭据或记录内容。单元测试使用模拟 HTTP/开通时序与内存 Storage，不能代替真实安装上的这次运行。

## 已准入的清除能力与同代复验

对于明确可丢弃的 `account-purge-v1` 或 `account-purge-earlink-v1` 测试代，在上述命令追加 `--purge-new-fixture-in-generation <genesis-id>`。程序要求该 ID 与实际绑定一致，且管理员接口明确开放清除。它只以本次随机生成的 A 户名称和从管理员接口读到的 revision 请求清除，不允许指定任意待删账号。通过还需观察 A 凭据被拒、票据从 `pending` 变为 `completed`、B 的原凭据仍能读回原反馈，且所有非目标账号行不变。失败与超时分别报告，不自动重试。每个测试代的安装状态目录均须直接位于服务用户家目录；只有显式固定 genesis 的模式才允许该目录不以 `ear-accept` 命名。

在 EarLink 测试代，使用绑定中的 `device_purge_generation`（不是迁移前的 `device_never_generation`）。先从管理页确认模块已启用并检查实际服务可用；验收程序不会为销户临时启用模块、修改中继或恢复凭据。这里只验证宿主与在线模块能完成一次真实账号销户，即使本户从未上传过设备材料；要验证已经配对和写入的目标及其余账号的设备数据，再按[设备交换验收](../../modules/core/device_exchange/ai-docs/fresh-acceptance.md)使用隔离的设备夹具。

同代复验无需重建实例：仅在上一轮 A 已确认清除、B 是唯一保留的物理通道、目录恰为 owner 和上一轮两户时，额外指定 `--after-fixture-run <上一轮12位标识>`。程序核对原 B 的 stock plan，重新创建一对账号并只清除**新 A**。不恢复旧凭据，不复用旧账号作为新验收样本。若残留状态不匹配，应先保留现场并核查，不能仅凭部分回执认定成功。

验收全程以状态目录的共享锁排除安装、以单独文件的排他锁排除其他验收。不要在外层对状态目录再取排他锁：真实清除执行器也要读取同一目录的安装回执。
