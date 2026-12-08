---
audience: human
doc-type: guide
based-on: 受管账号执行锁、显式实例生命周期与设备模块安装边界
---

# 已有销户代的 EarLink 单向迁移

[专用迁移入口](migrate_earlink.py)只将一个已完整开通的 `account-purge-v1` 转到 `account-purge-earlink-v1`，不会推送镜像、启用公网入口或注册新防火墙规则。已有普通设备实例、旧静态侧车、部分首装、备份拼装的目录及未开通的销户代均不在此转换范围。全新部署直接使用[新代安装器](README.md#可选随发行包交付设备交换模块)。

## 迁移前

1. 在授权的维护窗口备妥完整私有备份和已审阅的同版新 API、worker 镜像。按来源核对并记录旧 API 容器及镜像 ID、旧 `device_never_generation`、原 `mapped-release/sealed.json` 的 SHA-256。恢复整个备份是单独的灾难恢复，不是覆盖部分账户、恢复旧权限的手段。镜像均须已在原 rootless daemon 中，迁移只接受显式 `sha256:…` 镜像 ID。
2. 当前站点必须已有批准的外部 HTTPS origin、原始 admission、正常 API/PG、可核验的原 rootfs、slot 和目录。设备状态与材料所在的 Linux 本地文件系统必须支持 `user.*` xattrs；脚本只在新建私有暂存域中的匿名空文件上验证，不能用旧资料当测试对象。先解决全部未完成/失败的销户及初始化；已完成销户的 journal 和其他用户保留原位。拒绝 standby、额外资源、静态户、来源漂移或需要替换其他 host helper 的安装。该工具保留同一内核网络命名空间和原网络准入，不负责跨重启刷新失效的代绑定。
3. 从**独立可信的运维入口**持久禁用并排空本代入口 socket/服务、账号 provisioner 与 purge timer/oneshot；阻断额外自建网关、可信端的直接 UDS 写操作，以及其他运维写者；让已有请求完成。保留 PG、每户 Storage/Gateway 等业务服务及其归属证据。**不要为了通过检查而创建空的服务、锁、journal 或 marker。** 工具检查 stock `ear-…-web` 和两个可选根网关：可选的 socket+service 若从未安装，必须双双可证 `not-found`；已安装则必须双双 inactive 且 socket 持久 disabled。用户账号及销户执行器必须是原代并满足围栏。自建拓扑或不可证的围栏不能直接套用。

## 执行

在可信 checkout、该代注册的 UID 1000 环境中，只使用已复核的值：

```sh
python3 -IB deploy/fresh-host/migrate_earlink.py --state "$STATE" \
  --old-container "$OLD_API_CONTAINER" --old-image "$OLD_API_IMAGE" \
  --old-generation "$OLD_LIFECYCLE_ID" --old-seal-sha "$OLD_RELEASE_SEAL_SHA256" \
  --api-image "$NEW_API_IMAGE" --worker-image "$NEW_WORKER_IMAGE"
```

- 同时取得 state、原 execution 和已清空的 slot 锁；在原可验证 API 上核对用户状态与已完成 journal，以及数据库/队列/服务归属。无任何“当前没有设备，故从未存储”的推断。
- 在私有新目录准备空设备布局、Bearer、挂载 inode 和独立配置投影；固化只向前的迁移日志。旧 API 正常停机且不再自动重启，保留旧容器。复核原封印，仅对四个负责设备与销户证明的 host 脚本逐文件做旧/新字节比较和替换；不换已批准的 rootfs、解释器、网络或不相关脚本，也不把新的应用源码冒充原 rootfs 的来源。
- 仅在仍绑定原账号目录且无未完成票时，把两个 marker 单向转换为新的、绑定目录 inode 的随机代号，撤下旧 admission 后才发布受管配置。旧二进制/参数不能把新 marker 当作从未使用设备；新代没有自己已发布的 admission 时也不能宣告清理。所有旧单户回执原位保留；实例旧开通回执单独归档，不当成新开通结果。
- 新 API 仍 `network=none`。只有 API 得到私有 device UDS；布局助手只读一份不含 Socket bearer 的 API 配置投影。安装器创建停止的、带独立事务标签的 worker；不会把模块的启用意图改成 true。只安装专用、可出站的模块网络；不代表已批准额外宿主网络开放。
- 任一检查失败保留围栏。中断后检查现场，**只用原来全部参数**恢复，禁止改 WAL、手动补票、删除原卷或重写旧 marker。预检尚未落 WAL 的中断可能留下未发布的私有暂存目录，工具不会采用其凭据；在核对后另作清理。非预期第三种文件内容/容器身份/网络/服务不自动修复。不要使用前端单文件发布工具回退后端。

## 完成开通与验收

迁移返回 `prepared-not-admitted` 不是开通成功。保持公共入口关闭；将站点配置的 `lifecycle_profile` 改为 `account-purge-earlink-v1`，保留原 state/origin/Docker 等字段，填入与输出回执一致的 `device_exchange: true`、`device_worker_image`、`api_image`。从可信宿主恢复**原来的** `ear-…-accounts.service` 为 enabled/active，再按以下顺序验证：

```sh
python3 -IB deploy/fresh-host/install.py verify --site "$UPDATED_SITE"
python3 -IB deploy/fresh-host/install.py enable-accounts --site "$UPDATED_SITE"
```

只有校验新绑定、原有网络准入和服务单元、启动销户 timer、实际运行一次空闲且成功的销户 oneshot 后，才发布新代的最终 seal 并以 owner 身份读回 `purge_enabled`。忙/不确定不能开通。激活过程中断后用同一站点重复 `enable-accounts`，不要手动恢复旧开通标记。

管理员可显式开启设备模块并验证 listener-ready。模块停止或失联时销户只能失败、保留撤权；系统不自动启动 EarLink。恢复模块后按同一账号显式重试。用专用验收实例与两户合成数据核对：传输期撤权、拒绝新写入、单户删除凭据和材料、另一户的内容及实例设置保留；核对已销户账号不可重建权限，正常后再按独立操作恢复入口。备份和外部设备本地数据不在在线销户范围。
