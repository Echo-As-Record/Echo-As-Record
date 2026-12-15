---
audience: human
doc-type: guide
based-on: C30–C32、独立 fresh 安装器与 mapped 运行器；生产开通和录音分别验收
---

# 在新服务器上部署受管 Ear

这条路径不使用旧实例、旧账号、旧 GPU 锁或测试数据库。先部署私有 Web/API 与 PostgreSQL，再由宿主管理员准入隔离策略，最后才开账号服务。**看到登录页不是个人空间已就绪；账号开通也不代表录音已经可用。** 从旧安装升级、删库重来或接管不明容器均不在此命令范围内。

## 1. 配置一次，重复执行同一命令

目标环境是 Debian Linux amd64、systemd/cgroup v2、UID/GID 1000 的可信服务用户、有 ACL 的本地文件系统、专用 rootless Docker 引擎和 Unix socket。当前 mapped 后端只支持 `0 1000 1; 1 100000 65536` 的 UID/GID 映射。制品构建使用 `uv`、CPython 3.12 和目标系统原生共享库；系统 Python 需 3.11+。不要在 rootful Docker、任意 UID 或共享 mapped 业务 UID 上套用这套模板。rootless 用户服务应在注销后仍常驻。初次构建需能获取已锁定的依赖和基础镜像，或预装相同不可变制品。

空 Debian 主机先按 [rootless 前置环境指引](debian-rootless.md)运行仓库的检查或显式安装命令。已有合规专用引擎时不必重装。默认在目标机从源码编译还需要系统安装的 Docker Buildx 插件；离线主机可使用独立构建机从同版仓库生成的 `api_image`。

在干净的、已审阅的版本 checkout 中，以服务用户运行；复制[站点示例](site.example.json)到仓库外，并改成自己的 HTTPS 域名和允许的模型基址。`reserved_ports` 填本地管理端口和已有的回源端口；不要在站点文件中填写 API Key、账号口令或 DSN。`state` 必须是该用户家目录的直接子目录，首装时**不能已存在**。**先按下节选择一种获准的 EarLink 来源，或明确退出。** 示例不内置镜像地址、摘要或凭据；下面的命令假定站点已填写 `device_worker_image`。

```sh
python3 -IB deploy/fresh-host/install.py plan      --site ~/ear-site.json
python3 -IB deploy/fresh-host/install.py bootstrap --site ~/ear-site.json
python3 -IB deploy/fresh-host/install.py verify    --site ~/ear-site.json
```

- `plan` 不联网、不创建目录；它检查来源选择和本地克隆目录是否存在，不能证明镜像可拉取或私有源码符合锁定版本。对已有代只核对站点回执，不探测运行状态（已有设备代的 `device_module_enabled` 返回 `null`）。`bootstrap` 包含 `install` 和 `prepare-runtime`：创建独立库、私有 Web、首个管理员；检查真实登录；构建冻结 rootfs、生成六项运行配置、固定客户端/daemon/挂载/锁身份；验证 PostgreSQL 回环代理的 SCRAM 正反例；最后输出给 root 审阅的包。API/PG 均 `network=none`、不向 Docker 发布 TCP 端口；新建的 PG 转发只监听 `127.0.0.1`。业务服务不挂载 Docker socket。
- 自定义 Docker 路径用 `--docker /绝对路径/docker` 和站点字段 `docker_socket`；`api_image` 可指定独立核对的本地同版 API 镜像 ID（`sha256:…`），否则从 checkout 构建。PG/NATS 用固定 digest。构建和下载需要满足各自的供应链与网络前提。
- **重跑不是重置。** 在未开账号的完整代上，第二次 `bootstrap` 核对原容器、原锁、原集群、运行制品及同一份宿主交付包；不会重发管理员口令。已启用且有开通回执的代再次 `bootstrap` 时转为核对原开通服务，不会重装备品。只查私有服务可用 `verify`。`verify` 是私有核心检查，不表示所有用户可用。
- owner 凭据只在此代的 `private/mapped/bootstrap/owner.json`，由管理员本地安全交接；目录不挂入业务 API，不打印凭据。恢复请使用完整受保护的备份；不要仅复制这个文件或删除锁。

### 新代默认包含 EarLink

新代默认安装设备交换模块，但**不启动收件进程**。需配置 `external_origin` 和以下一种来源。缺少来源时 `plan`、`install` 和 `bootstrap` 都会在创建状态或联系 Docker 之前失败。没有匿名公共镜像兜底，也不会降级成无设备代。

- **发行镜像**：在站点 JSON 加入 `"device_worker_image": "<registry>/<repo>@sha256:<64位摘要>"`，或使用已导入专用 rootless daemon 的 `sha256:<本地镜像ID>`。镜像须经批准并有分发权限；若注册表需认证，先通过受信流程导入，再交付本地 ID。
- **维护者构建**：不填镜像字段，给新代的 `plan` 和 `bootstrap`（或单独的 `install`）各追加 `--earlink-checkout <有权访问的源码克隆>`。首装在创建状态目录前离线核对固定提交的子树 ID，构建时仅导出并复核[锁定的 SDK 子树](build_device_image.py)，作为 BuildKit secret 交给构建器。工作进程不挂载源码或 Git 凭据。复验不用再次提供克隆。
- **明确退出**：新代不安装设备模块时，在站点 JSON 指定 `"device_exchange": false` 或使用 `--no-device-exchange`；不要同时指定镜像或源码。站点文件中的字段优先。无设备代可以不设 `external_origin`。

首装核验镜像身份、非 root 用户与离线导入，再配置 API、RPC 和宿主管理器。管理员在网页「设置 → 多端同步」启用、停用和重启；无需用户另装 SDK 或自行启动侧车。**重跑或恢复已有代**时，未指定 `device_exchange` 就按原受保护回执判断是否带设备，旧无设备代不补装，也不额外要求 HTTPS。其他站点字段（包括原有的镜像选择和销户 profile）仍须一致，不能通过新默认值、切换开关或传入克隆改变已有代的组合。

**如还需要在线销户**，新建时显式选 `"lifecycle_profile": "account-purge-earlink-v1"`，并提供上述设备制品。这不是让原 `account-purge-v1` 在启用了设备后继续声称“从未存过”。两种 profile 的初生、目录及最终开通证明都绑定不同的身份。受管代只通过正在运行且经宿主核验的模块执行单户清理；模块停用或离线不能证明“没有数据”。销户失败时保持撤权，管理员排除故障后按原账号显式重试，不会为完成清理而自动打开网络。普通设备代与原设备无关的销户代行为不变。

已在运行 `account-purge-v1` 的实例不能只改站点文件；受支持的、须停写并绑定原始证明的转换见[已有销户代的 EarLink 迁移](earlink-migration.md)。

**边界与接线。** API/PG 仍 `network=none`。API 在原七个挂载之外只读挂载专用 UDS 目录（第八个挂载）；账号及布局工作者不继承该目录。设备工作容器以 UID/GID 10001、只读根、全能力丢弃、no-new-privileges 运行，专用目录持久保存身份与各账号材料。它只读账号目录与模块配置，可写身份、材料和 RPC 目录，不挂 API 的监听目录、宿主控制目录或 Docker socket。宿主管理器只接受固定 `enabled` 和 `revision`，不接受网页指定命令、路径或镜像；仅在实际启动并通过 API→UDS→SDK 监听验证、或确认已停进程后确认对应修订。

工作容器使用每代独立的、可出站的 rootless bridge，不使用 host 网络，不发布主机端口；隔离的 bridge **不是**目的地出站白名单。启用此联网模块前须批准其出站策略，不改其他业务网络、防火墙、HTTPS 网关或自动开放 LAN/公网入口。网关应安全传递受准入的外部 HTTPS Host/Origin。常规 fresh 安装不启用“已重写入口”例外。未配置可达的直连路径或合适的中继，不等于外网手机可传输；实际诊断与配对按[设备交换](../../docs/modules/device-exchange.md)单独验收。模块接收材料不代表录音已分派或转写完成。

**仅更新此模块。** 在网页停用并等宿主确认，保留受保护的整套身份、材料及发布回执备份。用原代的安装器/站点文件执行下列命令；同一状态卷只有一个写者，不重做 `bootstrap`，不重启 API、PG 或账号服务。

```sh
python3 -IB deploy/fresh-host/install.py update-device-worker --site ~/ear-site.json \
  --worker-image 'registry.example.org/ear/device-worker@sha256:<已审核的64位摘要>'
```

安装器核验目标镜像与原代容器，拒绝身份/挂载/网络漂移；只在旧进程确实退出且启停修订没有变化时选择**未启动**的候选。网页重新启用后做实际配对/合成材料回执验证。旧容器保持停止、旧镜像及绑定回执保留；只要状态格式兼容，也可在模块禁用并已确认后用同一命令选择原镜像 ID。软件回退不回滚已接收的材料，不能自动恢复不兼容的数据格式；不要为恢复而删除状态、覆盖数据库或启动两份工作进程。宿主管理器失联或目标 daemon 身份更换时保留现场，不能把最后一次已观察修订当作当前健康状态。

## 2. 一次性的宿主准入

网络规则是 root 的权限，不从 Web/API 或用户自己的 JSON 自行取得。`bootstrap` 产生一个确定性的 `host/enrollment.tar`，内含该代的保留端口、冻结运行器标识、独立 root 网络守卫、启动单元和仅 owner 可访问的 Web 转发单元，**不含口令和录音**。审核依据与限制见[网络守卫](../clean-install/fresh-network.md)。在空的专用主机完成一次；不要在已有业务占用同一映射 UID 时试运行。

由独立可信的 root 管理会话将包复制至 `/root`，**与独立审核的 SHA-256 比对**，再解包到 `/root` 的全新 0700 子目录（不要在服务用户可改写的 checkout 或临时目录执行 root 脚本）。在该目录运行：

```sh
bash ./enroll.sh
```

安装器在首次写入前检查目标父目录链必须归 root:root 且不允许组或其他用户写入；已有同名系统单元、非预期加载来源或 drop-in 会阻止准入。首次准入不以账号数设固定配额（`unlimited`）；每一组监听者、端口唯一性和保留端口仍由 root 验证。重跑按 root 已持久化的授权复核：旧版数字限额不因更新 checkout 或重跑脚本而放宽，控制器或批准摘要不同也不能覆盖安装。安装器不替换内容不同的既有文件、不清空整张防火墙、不转授任意 sudo。启动时从空授权集开始；冲突的旧防火墙、活跃的不明 worker、意外监听者或动态登记失败都会拒绝。部分失败留下拒绝规则是预期行为；不能靠重新建一份锁或写 `trusted=true` 处理。root 包默认**不开放公网或局域网端口**。Web 的 owner Unix socket 可用 SSH 转发；浏览器端 HTTPS、网关身份和 LAN 回源按站点单独管理。本流程不改已有 Caddy 站点。

**退役旧 Ear 防火墙是另一种首次准入，不是默认行为。** 只有在确认旧服务及 EarLink 例外不再使用、围栏所有其他 nft 写者和旧代恢复入口、独立审核并记录 `LC_ALL=C /usr/sbin/nft -s list table inet ear_c32_clean` 完整输出的 SHA-256 后，才可在上述 root 目录改用 `bash ./enroll.sh --replace-ear-c32-clean "$REVIEWED_SHA256"`。不能先跑默认安装再强制接管。它在一次内核事务内创建空授权新表、删除精确旧表；不删除其他表，不会自动回退或在下次开机重放删除。详见[一次性退役与失败边界](../clean-install/fresh-network.md#一次性退役旧网络表仅独立-root-显式选择)。

## 3. 账号开通与录音分开

新代账号运行器只允许 `fresh --provision-only --once`，只开通/验证每户的数据库、Storage、NATS 与 Gateway。新的后台服务顺序执行这个一次性动作；遇到不确认的结果停止，不盲重试。**它不启动录音、提取、配对或使用 GPU，不借用旧的录音 RPC。** 这不是 `--serve` 常驻派工模式：不要添加 `--account-purge`、`--warm-helper-limit` 或设置 API 的 `EAR_API_ACCOUNT_PURGE=1`。默认库存和历史 v2 没有清理 selector，安装器显式关闭删除入口。管理员仍可停用或仅移除登录，二者均保留数据；切勿将旧的移除记录解释为允许清除该户数据。

准备并审核本站的[离线软件身份](recording-profile.md)。当前账号布局仍保存录音适配器配置，因此需要真实软件制品与镜像身份；这些检查不代表获得 GPU 执行权。不要临时编一个 `adapter_version`。宿主准入完成后才运行：

```sh
python3 -IB deploy/fresh-host/install.py enable-accounts --site ~/ear-site.json \
  --recording-contract /absolute/private/recording-contract.json
```

录音配置不是宿主命令，网页不接受操作系统路径。此动作先验证真实网络准入、API 进程和当代挂载（基础七个，设备代另有只读 RPC）、受保护的数据路径与私有 PG，再执行一次实际 reconcile。一次 reconcile 成功只代表这次处理完成；**要验证个人空间，仍需真实账号从网页提交初始化，等待 ready，读写自己的数据，并用第二个账号证实不能跨户读写。** 未接入独立的、按任务授权的录音执行端前，不可把本模式提升为录音派工。

### 可选：从空目录建立支持销户的专用代

仅在**从未存在的 state** 的站点 JSON 里同时显式设置 `"lifecycle_profile": "account-purge-v1"` 和 `"device_exchange": false`。需要设备交换时应改用[带设备的销户组合](#新代默认包含-earlink)。不设置仍走原账号开通路径；对已有站点添加或移除该字段会因原始安装回执不符而拒绝。此 profile 禁止设备收件、设备 socket、已有 EarLink 数据接管或从备份拼装 genesis；不要为旧站点手工补证明。

- 私有首装创建独立配置和空账号目录的两份只读 genesis 证明后才引导 owner。仍是七个 API 挂载；API 不获得 Docker，任何 layout 助手都不获得 `api-run`，只有固定 `layout purge` 助手可写该代的 `registry`、`resources` 和 `policy`。安装未完成时仍可使用管理员登录，不能确认删除。
- 运行原 `bootstrap`、独立宿主准入和 `enable-accounts`。原 account-only 开户进程保持独立；额外的本代 `ear-…-purge.timer` 只启动对应的 `Type=oneshot` 服务，一次检查至多一个已确认请求。它与开户共享原代的执行锁和单写者约束，不取得录音/GPU 能力。显式忙返回 `75`，定时器稍后再查，首次忙不会当成已启用。
- 必须经过真实一次性服务成功、timer/unit 与挂载核验后，安装器才发布 API 只读配置目录的最终开通标记，并用 owner 读回真实能力。**不改管理员自身权限，不自动授权任何已有删除，不因历史登录移除而清理数据。** 后续关闭定时器不会倒转已发布的批准或恢复已撤权账号；若执行器故障，保留待处理/失败状态，修复本代消费者，不还原旧账户文件。此单户在线删除不清理备份。
- 开通中断且尚未发布时，可用同一站点配置重跑 `enable-accounts` 验证同一 intent、单元和原锁；不能重新 bootstrap/换容器或另写一份标记。最终标记已落盘而目标进程、定时器或认证回读不符时，保留现场；不恢复先前账号版本或撤回已发生的写入。删除前必须核实备份政策并确认具体对象及其修订号。

## 4. 已有 v2 代不是首装或 v1 原地替换

- `installed.json` 固定站点配置、API/PG 容器 ID 和镜像、rootless Docker 目标及本代离线锁。`host/binding.json` 还固定 API 进程、配置摘要与七个挂载的身份和读写方向：API 可写 `directory`、`registry`、`resources`、`policy`、`api-run`；只读 `api-config`、`storage-sockets`。`api-run` 用于 Web Unix socket；拥有该挂载不证明已部署 EarLink 或有权清除设备数据。
- `mapped-release/sealed.json` 校验源码、冻结的宿主脚本和 rootfs 清单；root 网络批准还与本代状态根、lane 目录、rootfs、解释器和控制器身份绑定。更换 API 镜像却不更新绑定，或换一个 rootfs 却沿用旧 root 批准，均不是受支持的升级。已有账号或开户回执时，不要用 `bootstrap`、首装 `--replace-ear-c32-clean`、重新生成锁或只改指纹来绕过。
- 需要原位升级时，应另行准备新旧两代的可信转换与回退：保护当前开户进程和每户服务，核对无在途/未知结果、所有 API 写者已排空；保留账号及撤权状态、物理归属、数据库、队列、端口和本代离线锁，不做历史重放。新代需实证所有入口与绑定一致，再恢复开户。首次新写入前才可按已核验的控制元数据撤回；不能恢复旧账号目录覆盖后来撤权/删除。**一般性的后端升级、数据迁移或重建仍不受支持。** 对已启用 `account-purge-v1` 且仅替换账号管理前端这一份静态资源的情形，可走[单文件原位发布与回退](ui-release.md)；它保留当前代及原封印，不适用于其他制品。
- v1 的常驻清理器不是 v2 的替代启动方式。若要在非上述新空代的既有 v2 开放删除，至少要有可独立验证的本代单户清理执行路径：凭管理员已确认的逻辑/物理绑定撤权并排空请求，锁定**同一代**的 execution lock 和 durable slot，核实本代 rootless daemon、设备/材料数据域或受信无设备证明、实际服务与七个挂载；专用助手不得获得 Web/设备 socket、宿主执行权限或录音派工能力。逐户清理和跨户隔离未在该拓扑验证前，端口/网络或锁验证通过也不等于可开启删除。

## 5. 复验与故障处置

在专用测试机使用另一份指向**从未存在的状态目录**的站点配置，运行[可复用验收](accept_empty.py)。若选源码构建，给验收脚本追加 `--earlink-checkout <有权访问的源码克隆>`，仅首次安装使用。它连续运行两次安装，检查原容器/锁回执、执行文件、配置和数据库集群是否保持一致；默认不执行特权包，也不把测试机指向现有实例。

```sh
python3 -IB deploy/fresh-host/accept_empty.py --site ~/ear-acceptance-site.json
```

安装中断、镜像/配置不符、Docker socket 换 inode、制品更换或锁丢失时会拒绝接管。保留现场，先核对运行进程、容器和私有状态再制定恢复；本命令不带强制覆盖、自动回滚或清库选项。停止账号开通应停止该代的 `ear-…-accounts.service` 并单独排空已启动的每户服务；不要误以为停定时协调器就停止数据库或已有连接。新的执行器和现有录音数据都不是安装器的回滚素材。

已完成独立 root 准入的专用验收机，再按[两户真实读写验收](accept_accounts.md)建立两户、验证初始化和跨户拒绝。不要对自己的生产实例运行这个造测试账号的命令。
