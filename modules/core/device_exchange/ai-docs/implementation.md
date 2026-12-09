---
audience: ai
doc-type: guide
based-on: 负责人已确认的现有 EarLink SDK 两两通信、设备自助配对与统一材料收件设计；基础提交 5993144，SDK 2ebfac12
---

# 设备交换实现与核对边界

- [设备交换服务](../src/ear_device_exchange/service.py) 管单个实例、设备登记、短时邀请、临时文件准入和操作回执。配对必须由锁定 SDK 回调给出匹配认证的 EndpointId；设备身份不能从命令参数自报。SDK 仅有一个邀请槽，服务明确串行兑换，忙时不覆盖。
- [SDK 适配器](../src/ear_device_exchange/sdk.py) 隔离私有 SDK 接口，仅替换预写入收件点及注册两条材料命令。升级固定 SDK 时先复跑真实回环测试；普通环境不导入它。
- [API 接线](../../api/src/ear_api/device_config.py) 绑定受管账号和经授权的物理收件目录。仅在保护配置明确启用时组合。最终收件在账号共享准入锁内执行；关闭账号或撤销设备不删除既有收件。
- [材料归档](../../materials/src/ear_materials/inbox.py) 在该账号 Inbox 保留通过有界 gzip/JSONL 校验的 Context 原始字节；归档 `dispatched` 不表示产生时序记录。音频交给原有材料消费者，收件不表示业务队列已消化。暂存是传输态，实例重启会清理未持久交接的 SDK 断点，手机必须保留原始材料直到业务回执。

## 实例管理设置

服务管理面提供 `get_admin_settings()`、`set_admin_settings(body)` 和 `check_admin_settings()`；不注册为设备可调用的 EarLink 命令。API 宿主负责管理员鉴权。[设置实现](../src/ear_device_exchange/admin.py) 在持有交换实例锁时使用私有登记库的独立设置行与凭据表。备份 `state_dir` 时须按含私钥和中继凭据的私密资料保护。设置行只存凭据引用；部署引用不复制部署凭据，替换或清除与修订号比较在同一事务中完成。这里不是带独立主密钥的加密保管库。

- `allow_new_pairing` 立即门控签发、兑换和 SDK 审批；未使用的邀请和在途审批失效，已有设备的准入另行核验。
- `relay` 为保存值，`effective_relay` 为本次 SDK 实例的生效值，`restart_required` 比较两者（含不外显的凭据）。重启时重新采用保存值。禁用使用 `url=null`；固定 SDK 对没有 URL 的配置使用禁用中继模式，HTTPS 的默认 QUIC 发现端口为 7842，和 URL 中的 TCP 端口无关。网页新目标仅允许 HTTPS origin。同一有效目标可保留凭据；改变 URL/QUIC 端口须明确替换或清除已有凭据。设置界面不改变外部的出站或中继批准策略。
- `check_admin_settings()` 仅检查当前 SDK endpoint 和监听任务；对启用中的中继做限时三秒的服务端 TLS 握手（历史 HTTP 仅 TCP），不请求网页、不发送凭据、不访问未生效的目标。握手不能证明中继批准、QUIC 通路、外网手机配对或材料交接。固定 SDK 的中继连接凭据与中继管理服务的审批是独立边界。

## 便携部署运行边界

宿主只在网络沙箱中运行[模块入口](../src/ear_device_exchange/runtime.py) `python -IBm ear_device_exchange.runtime /state/data`（原生增加 `--native`）。宿主持有只读挂载给模块的 `control/worker.json` 独占锁，每次激活替换文件并更换 RPC 凭据。模块在有租约且管理员已启用时才启动内部网络进程，按激活代际和意向修订号重启，经私有 RPC 核实就绪并复核租约、修订后向 `rpc/observed.json` 写入回执。回执只表示已应用，不代表实时健康。失去租约时原生入口退出，Compose 入口停止内部进程并等待下次激活；无有效授权不启动监听。账号准入、私有配置和套接字复用 API 包的现有安全原语，不要求宿主安装设备包或 SDK。见[生命周期测试](../tests/test_runtime.py)。

### 便携设备收件库交接

[受保护的收件库适配器](../src/ear_device_exchange/materials.py)只支持当前普通便携布局，不适用于启用销户证明的代际或自定义路由。可信宿主须在整个打开、取切点或交付期间持有目标账号的 `device_admission(subject, prebound=False)` 授权。`account_inbox(root, subject)` 只读发现；没有路由返回 `None`，已有目录缺库、来源不明或身份变化均拒绝，不迁移或重建。读取与交付复核注册表中该账号的设备来源（含已撤销设备）、目录和数据库身份，授权不等于可以回填旧材料。

首次授权时在 `with arm_inbox(root, subject) as inbox:` 内取得材料切点。仅此路径与已准入的设备写入路径可互斥地首次分配空库；不在该锁内上传、转写或分派。未配对时无需伪造设备或初始化注册表。跨调用的持久切点与库身份仍由消费模块负责校验；已有切点对应的库丢失不能视为首次授权。见[普通设备收件库测试](../tests/test_materials.py)。

## 受管工作进程

[工作进程入口](../src/ear_device_exchange/worker.py)随模块 wheel 发布。构建镜像选 `ear-device-exchange[worker]`（仓库中 `uv sync --locked --package ear-device-exchange --extra worker`），固定 SDK、Iroh、管理协议和受管账号准入依赖一并安装。进程启动不下载代码。以绝对路径执行 `ear-device-exchange-worker /…/worker.json` 或等价的 `python -IB -m ear_device_exchange.worker /…/worker.json`。旧的 API 侧车入口只是兼容委托。

- 管理协议仍为现有 `device-rpc/v1`，只在专用 0700 目录中监听 0600 UDS，要求专用 bearer；监听进程没有 Docker 或系统管理权限。持久状态、材料、RPC 和账号目录均分开；宿主应只读挂载原账号目录（不是副本，否则失去实时共享锁）、工作进程配置和交换配置。账号目录只应含账号目录自身的哈希/元数据，不应附带明文业务凭据。
- 宿主写入的保护配置包含 `socket_path`、`bearer`、`origin`、`directory_file` 和 `exchange_config`；所有路径是容器视图下的绝对路径。交换配置的受管形态为 `state_dir`、`materials_root`、`audio_target` 和 `bind`，中继仍为可选部署默认值。两个私有根均预建为 0700，不同账号通过逻辑账号的 SHA-256 派生不同的私有收件根。不会根据手机输入选择账号、为未就绪账号开通资源或从此进程初始化账号。旧静态 `accounts` 配置仍沿用原允许列表，不与动态路由混用。
- 工作进程持有状态根单写锁和 RPC 名称锁。持久挂载整个状态根（含 SDK 密钥/信任、登记及设置库）和材料根，勿以临时容器层代替。正常 TERM 停止监听并退出；异常退出后仅在已有私有锁内核对记录的设备号、inode、ctime、权限和 `ECONNREFUSED` 后回收自己的 UDS，未知文件和仍在使用的 socket 一律拒绝；无法证明所有权时保持关闭，不强删。收件是独立持久 ACK，不代表音频已被转写或 Context 已产生业务活动。

### 与账号销户的边界

停用账号或确认销户会先撤权。已配对、已连接、甚至已暂存附件的设备也不能再提交材料；撤权本身不删除回执。三种销户证据各有来源，不能互相替代：

- `account-purge-v1` 只承认初始化时从未有设备的双标记。旧静态侧车则由[按户清理处理器](../../api/src/ear_api/device_retention.py)核实其固定路由，两者都不用于受管动态路由。
- `account-purge-earlink-v1` 由宿主把代际、状态根、材料根及初始清册的设备号/inode 写入只读配置。[动态布局](../src/ear_device_exchange/managed_layout.py)在初始化/重新打开 SQLite 前核对这些证据，首次为某户分配材料库时持久登记其位置。还要求 Linux 状态卷/材料卷支持 owner 写入 `user.*` 扩展属性，用来区分本代资源及其角色。首次初始化或新户分配中断留下的半成品，以及未经登记、丢失或被替换的目录/库，均不能当成空库或自动接管。旧的、没有这组绑定的受管部署不因此自动获得删除权。
- [受管清理器](../src/ear_device_exchange/managed_retention.py)在私有 UDS 接受 `capture → remove → absent`；每次验证目录、逻辑账号、物理归属和当前待处理修订，只接受本代的资源证明。清理目标户的材料与设备记录，不删除其他户、实例身份、配对策略或中继凭据。模块停用、在途写入未排空或证据漂移时不出成功回执。销户不会自行启动或重新启用网络模块；恢复已批准的工作进程、核实证据后再显式重试。

旧设备无存储证明不能延伸到新代。[宿主标记迁移](../../api/src/ear_api/device_lifecycle_migration.py)只在宿主围栏旧写者后、持账号目录锁向前转换，保留完成的票；在最后发布新批准前，新旧配置都不能完成销户。清理针对在线存储，并不覆盖手机及独立备份。

## 验证入口

```sh
uv sync --locked --all-packages --extra device-exchange
uv run --no-sync pytest -q modules/core/device_exchange/tests modules/core/materials/tests \
  modules/core/api/tests/test_device_http.py modules/core/api/tests/test_external_https_origin.py
node --test modules/core/api/tests/ui/results-settings.test.js
```

[工作进程验收](../tests/test_worker.py)以实例私有配置真正启动子进程，经私有管理 RPC 签发邀请，使用固定 SDK 通过回环 QUIC 完成配对、音频和压缩 Context 交接；优雅重启后沿用原 endpoint 与配对重连，验证重复回执和材料行数。另验运行中新账号准入、跨账号隔离、撤销账号和测试进程异常退出后的 UDS 所有权验证。

[可选 OCI 验收脚本](../tests/oci_worker_probe.py)接受本机已构建的不可变 worker 镜像 ID，不拉取镜像、不挂宿主目录、不发布端口。两套全新合成卷分别启动默认镜像入口的两代容器，独立客户端夹具仅共享 worker 的隔离回环网络。检查实际 UID、能力、挂载、重启后重复回执和材料行数，最后按本次唯一标签回收测试容器和卷。这是本机 rootful Docker 镜像验收，不代替 fresh-host 的 rootless 安装和公开网络验收。

[真实 Iroh 回环用例](../tests/test_exchange.py)使用合成文件和私有目录，覆盖配对、未授权文件拒绝、双材料传输、部分上传续传、持久重放、撤销。API 测试另验 Origin、账号权限与可选启动，Web 测试不代替浏览器/手机真机。生产图形入口、公网中继、真机后台和实际转写不由这些本机测试证明。
