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

### 私有 Web 的唯一受支持覆写

无 drop-in 的原拓扑仍可用。唯一例外是 `--state /home/aytony/ear-live-v2` 的 `ear-fresh-private-web.socket` 和 `.service` **同时**使用下表的覆写。迁移器在获取执行锁前后都做只读检查；不会停用单元、重载 systemd、安装覆写或替你排空请求。对所有受检单元，要求返回精确的 unit ID、`NeedDaemonReload=no`、`Job` 为空、`inactive/dead`；启用入口（socket、timer、accounts）必须持久 `disabled`，配对覆写的转发 service 必须为 `static`。

以下路径均相对于 `/etc/systemd/system/`。两份同名单元主文件及覆写均须为 root:root、0644 的普通单链接文件，所有父目录须为 root:root、0755 的真实目录。迁移器核对已审阅的主文件与覆写 SHA-256，`.d` 目录各仅含所列文件，systemd 报告的路径必须与磁盘相符。

| 覆写文件 | 唯一允许的效果 | 覆写 SHA-256 |
| --- | --- | --- |
| `ear-fresh-private-web.socket.d/origin-hop-group.conf` | `[Socket]` 只设置 `SocketGroup=ear-fresh-web-hop`、`SocketMode=0660` | `8c08929427bfee23a8bc32f38b4b56ef74aca21cd8372f8eb554a1d5a3ae9125` |
| `ear-fresh-private-web.service.d/60-live-v2.conf` | `[Service]` 先以 `BindReadOnlyPaths=` 清空，再将 `/home/aytony/ear-live-v2/private/mapped/api-run` 只读绑定到 `/run/ear-fresh-private-target` | `d514a9c330e2e17fc0a17346172006c486d54654531d8dab049c79e975887445` |

同时核对 systemd 生效的组、模式及唯一只读绑定；挂载源须是指定 state 下未被符号链接重定向的 `private/mapped/api-run`。单边安装或覆写、其他路径/字节/directive、其他单元的覆写均拒绝。此例外不证明其他网关或写者已停用，不授权改动它们。

## 执行

在可信 checkout、该代注册的 UID 1000 环境中，只使用已复核的值：

```sh
python3 -IB deploy/fresh-host/migrate_earlink.py --state "$STATE" \
  --old-container "$OLD_API_CONTAINER" --old-image "$OLD_API_IMAGE" \
  --old-generation "$OLD_LIFECYCLE_ID" --old-seal-sha "$OLD_RELEASE_SEAL_SHA256" \
  --api-image "$NEW_API_IMAGE" --worker-image "$NEW_WORKER_IMAGE"
```

- 同时取得 state、原 execution 和已清空的 slot 锁；在原可验证 API 上核对用户状态与已完成 journal，以及数据库/队列/服务归属。无任何“当前没有设备，故从未存储”的推断。
- 暂存 helper 仅能读写本事务独占新建的三个空目录：`device-exchange` 的暂存项位于 `private`，`device-rpc` 和 `layout-config` 的暂存项位于 `private/mapped`，均与最终项同父，带随机事务 ID。不会将整个 live `mapped` 挂入 helper。核验临时目录为空、初始 inode 未变、初始化后的 owner/mode 正确，才将事务和三个目录的身份写入 v2 暂存回执。发布时在同一父目录内无覆盖重命名，无须宿主写入 10001 所有的 0700 目录或增加 `FOWNER`。重试仅接受每一项在暂存名或最终名二者之一且身份与本次回执一致；旧嵌套暂存格式的 WAL 不兼容，继续保持围栏，不要修改或删除 WAL 后重试。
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
