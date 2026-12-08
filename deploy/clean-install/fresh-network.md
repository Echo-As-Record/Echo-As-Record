---
audience: human
doc-type: guide
---

# 独立 fresh 代的本地网络准入（C32）

[控制器](fresh_network.py)只管理一个当前代、一个宿主 netns 和一个 `inet ear_fresh_mapped` 表。仅在获准退役旧代时，支持一次性原子替换精确的 `inet ear_c32_clean`；不是接管其他防火墙的工具，也不属于 API 镜像。它不给 **UID 110000 的宿主 netns 套接字** DNS、外部模型、任意 TCP/UDP 或 IPv6 通路；仅允许 `127.0.0.1` 上已登记的 Storage / Gateway TCP 及 Gateway 对已建立本机连接的应答。API 必须独立 `--network=none`、无发布端口，通过 UDS 服务；不能用这个表代替 API 的容器核验。Storage 是受信的 UID 1000 宿主服务；其 PostgreSQL/NATS 连接不走 mapped UID 放行集。

## 前提

- 仅适用于 stock Linux rootless C32：宿主 UID/GID 1000，映射 `0 1000 1; 1 100000 65536`，helper UID 110000，cgroup v2、nft、ss、setpriv、systemd 用户服务。state 必须是 UID 1000 家目录的私有直接子目录，`host/lanes` 为 0700，rootfs 为 state 内的冻结目录。使用该 rootfs 的 Python 启动 supervisor，不能拿系统 Python 或旧代 Python 代替。
- 在专用主机或有**独立维护围栏**时操作：禁止旧代 supervisor、独立启动器、自动重启、并行安装抢用同一 UID。安装前停止所有该 UID 的宿主网络 helper；此控制器核对进程，不会替你停止进程或实施跨部署锁。与 retained 一起运行、共享 UID 却希望两套不同外联权限，均不支持。仅历史 v1 在 `ear-c32-clean/host/lanes` 原有精确路径继续使用旧控制器；v2 指向该路径直接拒绝。
- 先独立审核冻结代码、assembly、镜像、映射、拟授权的排除端口。**可信宿主 provisioner，不是同 UID 1000 上的敌对任意代码**；不要把 sudo、Docker、unit 管理、宿主 lane 目录给 API 或 mapped 用户。开放给一个 UID 的已登记端口不是隔户身份认证；Storage/Gateway 仍须执行原有业务鉴权。

## 安装 / 启动顺序（需单独授权，不是检查命令）

1. 先完成新代准备，保持 runtime disabled。把已签收的[控制器](fresh_network.py)与[可选开机单元](ear-fresh-network.service)放进独立 **root 控制的 staging**，在该处对照独立取得的 SHA-256 复验；不从可写 checkout/home 执行 root Python。系统 Python、`/usr/local/libexec` 及其祖先必须是 root:root、无组/其他写权限。不满足时停止审核，不自动改宿主权限。
2. 下面示例在宿主真正的 root 会话中运行，`PG_PORT`、`PUBLIC_PORT` 必须由管理员填入实际的 PostgreSQL 发布端口和 API 入口端口；把所有本机管理面和保留端口追加到逗号清单。末尾 `unlimited` 表示新代不以账号数量限流，仍逐项验证全部端口、所有者与完整快照。历史数值回执只按原批准范围核对；新版程序不能把旧回执自动升为 `unlimited`。不要复制密钥或读 inventory 内的 DSN 给控制器。`install` 不启动 Ear。

   ```sh
   test -d /usr/local/libexec || install -d -o root -g root -m 0755 /usr/local/libexec
   install -o root -g root -m 0755 /root/reviewed/fresh_network.py /usr/local/libexec/ear-fresh-network
   install -d -o root -g root -m 0700 /run/ear-fresh-network
   state=/home/aytony/ear-fresh
   /usr/local/libexec/ear-fresh-network install "$state" "$state/mapped-release/rootfs" "${PG_PORT:?},${PUBLIC_PORT:?}" unlimited
   ```

   `install` 拒绝已有同名表、已登记的代、活跃的宿主 mapped UID；只能创建新表。它先从空集合开始，真实验证当前 boot 的合成本机 Storage/Gateway TCP 可达、相邻端口被拒、新建 mapped 服务端能回复宿主，然后清空临时元素。不会更改旧表或宿主默认策略。失败时可能留下本代的拒绝表；测试元素有短 TTL，不存在成功准入回执。**若 retained 规则仍拒绝新的精确端口，正向包验证将失败，而且应该失败。不要为通过验证手工清空或删除 retained 表。** 如需退役已独立批准的旧代，必须在首次执行任何安装前选择下述替换模式。
3. 仅授权可信 UID 1000 provisioner 用 `sudo -n` 调用 `set-local` 和 `gate`；不授权 `install`、`restore`、`seal-boot` 或任何指定文件/程序的通配 sudo。使用 `visudo` 安装并核对命令解析；例（把 `earhost` 换成实际 UID 1000 用户名，不能换成 API 用户）：

   ```sudoers
   earhost ALL=(root) NOPASSWD: NOSETENV: /usr/local/libexec/ear-fresh-network set-local *, /usr/local/libexec/ear-fresh-network gate *
   ```

   两入口均检查 `<64位当前代标识> <claim:storage:gateway:nats,... 或 ->`；大型快照可按完整 claim 分为多个参数，合计不超过 1 MiB，完整校验后一次提交，只接受整数精确端口并拒绝重叠/受禁端口。标识绑定 lane 路径/设备/inode 与冻结 Python 设备/inode，**不是密码**。NATS 只用于排除，不进入内核允许集合。`set-local` 和 `gate` 由[宿主 guard](../account-runtime/clean_network_guard.py)根据所有受保护的 plan 生成；不接受 API 指定命令、provider、规则文本、文件路径或 lane 范围。
4. **需要开机恢复时，在空集合、尚无宿主 helper 的本次安装中**由 root 执行以下命令；它们不重启服务，也不启用 Ear runtime。

   ```sh
   /usr/local/libexec/ear-fresh-network seal-boot
   install -o root -g root -m 0644 /root/reviewed/ear-fresh-network.service /etc/systemd/system/ear-fresh-network.service
   systemctl daemon-reload
   systemctl enable ear-fresh-network.service
   ```

   `seal-boot` 排他创建 `/etc/ear-fresh-network.json`（root:root 0600），只存审核过的代、控制器、排除项、其它表指纹，不存允许端口或旧 boot 的成功记录。下次开机在 home 与 nftables 后、UID 1000 用户管理器前运行 restore；逐项重验，重新创建**空**表并重新做包验证，绝不重放旧授权。如果系统原本会全量保存 nftables，必须审查其配置，**不能持久化此动态表**；restore 拒绝接管同名表。其它表或设备号在重启中合法变化也会阻断，需重新审核。没有这项开机设置时，每次 boot 都要 root 重新安装并验证。两种情况下缺少成功回执都会让运行时 guard 拒绝。
5. 控制器安装成功并不授权改变 inventory、启动任何服务或切换入口。另获批准后，正常 fresh 运行时才注册新端口、启动 Storage 与 Gateway，并在发布 ready 前复核。缺少控制器、sudoers、当前代/boot 核验、或有未知监听者，全都阻断。Gateway 独立 unit 使用 `--fresh-gateway`，每次重启先 gate（不自行扩权）；Storage 使用原有 host/NNP unit，独立重启不运行 sudo，本身不是受过滤的 mapped helper。

## 一次性退役旧网络表（仅独立 root 显式选择）

此操作会永久删除整个 **`inet ear_c32_clean`**，包括其端口、默认拒绝以及所有历史 EarLink 例外，不迁移任何旧授权。仅限已得到退役授权、无旧服务依赖的维护窗口。管理员须排空该 UID 的宿主网络 helper，围栏所有其他 nft 写者（包括旧 unit 的启动/重启、开机恢复、配置管理和防火墙持久化）；保持围栏直至完成验收。一次进程采样、控制器自己的 `flock` 都不能代替此围栏；脚本不会停用或修改旧 unit。

1. 在独立受信管理会话固定旧表完整快照：`LC_ALL=C /usr/sbin/nft -s list table inet ear_c32_clean > reviewed-old-table.nft`。检查命令成功，审阅每条规则、对象和集合；用 `sha256sum reviewed-old-table.nft` 取得并单独记录批准值。摘要基于准确 stdout 字节（含结尾换行），不是 JSON、全 ruleset 或安装包的摘要。**不要把安装时现场现算的摘要当作批准值。**
2. 已签收的 root 包：`bash ./enroll.sh --replace-ear-c32-clean "$REVIEWED_SHA256"`。若按前文分步安装控制器，对应入口为 `/usr/local/libexec/ear-fresh-network install "$state" "$state/mapped-release/rootfs" "${PG_PORT:?},${PUBLIC_PORT:?}" unlimited --replace-ear-c32-clean "$REVIEWED_SHA256"`。两者择一；只接受 64 位小写十六进制，不接受自选表名、文件路径或规则文本。不在 sudoers 或普通用户站点配置授予此操作。
3. 此模式仅供首装：要求旧表存在、摘要匹配、无当前代/开机回执、无同名新表；不能作为失败后强制接管。控制器预检一批固定规则，复查无其他映射进程和摘要后，用**单个 nft 提交**创建空授权的 `inet ear_fresh_mapped` 并删除精确旧表。包处理只看到旧或新策略，无两次提交间的无保护窗口。读取 SHA 与内核提交不是 compare-and-swap，其他 root 写者必须已被围栏。
4. 其余表指纹比较从事务前开始：仅在事务前排除这两张 `inet` 表；提交之后、运行 gate 及开机恢复只排除 fresh 自管表。`ip ear_c32_clean` 等同名其他 family、Web 回源表和其他规则变化仍计入，旧表重现会阻止准入。内核计数与对象 handle 不当作规则变更。通过核验后，现场回执 `replaced_ear_c32_clean_sha256` 仅供审计；开机回执不带替换授权，`restore` 不再删除任何旧表。
5. 摘要不符或 nft 拒绝提交时不更换表；事务已提交后，包验证、指纹或写回执失败时，**不会恢复旧表、不会放通、不会回退普通安装**。留现场给管理员核对（测试元素短期过期），不要重试替换去覆盖未知状态。无参数安装自始至终不删除其他表。

## 在同一台测试机上重建已运行的 fresh v2

`handoff-empty-dev69` 只适用于明确允许丢弃数据、沿用同一物理路径、前代是 `dev` #69 控制器的专用测试实例。它不是在线升级、不是恢复账号的工具，也不会停止旧服务。无需建立第二套运行环境。

1. 先准备后继软件（不启动第二套服务），验证镜像、冻结 rootfs、完整录音配置和可用管理窗口。使用旧控制器，在独立管理围栏内阻止公网和本机业务写入、自动重启、其他 nft 写者及此 UID 的其他执行入口。核对并排空**仅这一代**的账号协调器、所有 Storage/Gateway、私有 Web 与数据库转发；禁用其启动入口。遇到未知进程或占用即停止。不重启机器。
2. 在原代目录与控制器仍在原位时，由管理员确认已无该 UID 的宿主网络 helper 后，撤销原代的已登记端口，再用原代 `gate` 验证空集。**必须独立审阅并记录当时的** `/etc/ear-fresh-network.json` 和 `/run/ear-fresh-network/active.json` 两个完整文件的 SHA-256，保留前代控制代码和审核记录。不要把在交接命令中现场计算的摘要当成审核值，也不允许通过用户 sudoers 授权交接。
3. 围栏保持至验收。封存旧代、停止或封存原容器后，在原路径从空目录准备新代（不能覆盖旧目录中的文件），使用新的目录和 rootfs 身份；保留全部原排除端口，并加入新的专用端口。独立 root 管理会话审核新网络控制器、端口、安装包及其外部可信摘要，安装准确版本到固定 root-owned 位置。下列调用**不创建、不删除、不替换任何 nft 表**；仅对已验证策略做与首装相同的短期回环包测试。若不能提供这样的独立 root 会话或完整围栏，不要先停旧服务。

   ```sh
   /usr/local/libexec/ear-fresh-network handoff-empty-dev69 \
     "$STATE" "$STATE/mapped-release/rootfs" "$ALL_EXCLUDED_PORTS" \
     "$REVIEWED_SEALED_SHA256" "$REVIEWED_EMPTY_ACTIVE_SHA256"
   ```

4. 工具在控制器锁内验证前代固定软件摘要、两份 root 专属回执及其一致性、当前 boot/netns、相同 state 路径、全新 inode、其他表指纹、本表结构、两个空端口集与空进程盘点。通过才签发新代 `unlimited` 空授权；不从前代导入任何 lane、设备或用户。先发布开机回执，再发布当前空回执。中途断电、结果未知或两份摘要不再吻合时，保持围栏，人工核对文件和内核状态，不自动重试、不恢复旧数据。最后按同代正常流程复核 enrollment 与空 gate，再开账号服务，做两户写读、隔离和显式单户删除验收。不得提前开放公网。

### 仅本测试机的一次性管理员 sudo 许可

若管理方明确批准**本次**从 `vm-octopus` 的 `/home/aytony/ear-live-v2` 重建新 `account-purge-v1` 代，完成上述同一围栏、旧空集合回执审阅和新代真实容器/绑定/制品核验后，可选固定命令 `sudo /usr/local/libexec/ear-fresh-network approved-handoff-once`。无其他参数。必须由 UID 1000 的真实管理登录会话经既有管理 sudo 发起，不接受普通服务 cgroup、其他机器、其他路径或裸 root 调用。**不要添加 sudoers 规则。** 现有业务 `gate`、`set-local` 均不能进入此分支；`install`、`restore`、常规交接仍拒绝由 sudo 代替独立 root 会话。

审批人应从独立审核记录在 **root 私有目录内**新建 `/root/ear-fresh-handoff-once.json`（root:root、0600、普通单链接文件，≤16 KiB），不是从业务用户目录读取一份“批准”。只接受下列 JSON 字段（尖括号为占位；两个时间字段必须是整数 epoch 秒）：

```json
{
  "version": 1, "action": "handoff-empty-dev69", "host": "vm-octopus", "boot_id": "<boot UUID>",
  "issued_at": 1800000000, "expires_at": 1800000300,
  "state": "/home/aytony/ear-live-v2", "rootfs": "/home/aytony/ear-live-v2/mapped-release/rootfs",
  "new_site": "<新 lanes 和冻结 Python 所得的 site 标识>", "excluded": ["<含全部旧、新和控制器 DENY 端口的已排序不重复整数列表；勿使用字符串>"],
  "controller_sha256": "<实际安装且审核通过的新控制器 SHA-256>",
  "manifest_sha256": "<新 rootfs.manifest.json 的 SHA-256>", "seal_sha256": "<对应 sealed.json 的 SHA-256>",
  "sealed_approval_sha256": "<前代封存批准的 SHA-256>", "empty_active_sha256": "<前代空集合当前回执的 SHA-256>",
  "api_container_id": "<经独立实际预检的完整新 API container ID>", "api_image_id": "sha256:<该容器的不可变镜像 ID>"
}
```

有效期至多 300 秒，只能在签发后、到期前且 boot 未变时使用。控制器核对已审核摘要、同代 site、两份私有应用回执，以及根规则、前代回执与空集合；不以 root 执行来自应用的程序，也**不把应用回执当作实际容器预检**。在解析许可或尝试内核探测前便排他消费有效文件，留存同目录 `.json.consumed`；失配、超时、断电或结果不明均不可重放。不要删除消费见证来重试，不重置防火墙。需要新决定时，维持围栏，从独立 root 管理流程重新核查现场。

## 故障边界与验证

检查是**准入时**的现场复核，不是无限期证明或持续守护。端口已登记但服务尚未 bind 时存在窗口；依赖受信任宿主管理、独占部署和原有身份验证。固定拒绝规则及精确动态集合常驻内核，退出 supervisor 或停止 oneshot 不会放通。发现 drift 不得继续派工、不得绕过 gate。切代/撤销应在独立围栏下先停全体相关 supervisor、units 和 helper，复核当前代、进程、监听、表和回执，由管理员单独审核处理**仅此代**的 root 状态；没有自动回滚、清空全 ruleset 或跨 UID 接管。若在 nft 事务和状态落盘之间进程被杀，现场不一致拒绝准入，必须在围栏内复核。`--network=none` 不表明账号 provision、真实 provider/录音、跨重启或生产部署已经验收。

离线单测及可选的无外网 kernel 回归（在支持 subordinate IDs 的本地 Linux，只在新的 user/net namespace 内测试 nft，不用 sudo）：

```sh
EAR_FRESH_NETNS_TEST=1 uv run pytest -q deploy/clean-install/test_fresh_network.py deploy/account-runtime/test_clean_network_guard.py
```
