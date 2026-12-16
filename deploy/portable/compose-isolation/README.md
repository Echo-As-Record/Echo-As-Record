---
audience: human
doc-type: guide
based-on: Linux x86-64、Docker Compose 独立双进程隔离演练
---

# Compose 内逐户进程隔离与私有服务监督器

这是[便携发行提案](../../../docs/proposals/portable-distributions.md)的一个运行后端组件，不是账号开通器。它不提供登录、Web、数据库或业务服务，也不能单独证明个人空间 `ready`。本目录的镜像和演练配置只用于可丢弃的隔离测试，不是发布入口。

在测试用 Linux x86-64、本机 Unix Docker 端点与 Compose 插件上，从仓库根运行：

```sh
EAR_RUN_COMPOSE_ISOLATION=1 EAR_RUN_COMPOSE_SERVICE_ISOLATION=1 \
  uv run --locked pytest -q tests/test_portable_compose_isolation.py
```

该用例构建固定摘要的 Python 3.12 slim 镜像（本地缺失时由构建端拉取），仅使用镜像内的标准库、动态库与 libseccomp。构建步骤不联网；不挂宿主路径，不发布端口。测试创建随机 Compose 项目，在启动前检查容器的实际配置，结束后删除该项目的容器、测试卷和本地镜像标签，再回查；不会清理 Docker 构建缓存。没打开开关只做静态检查。

## 共用信任边界和严格模式

- [演练配置](proof.yaml)是单个只读根文件系统、私有 PID/IPC、无网络的容器，只挂独占测试卷。保留 Docker 默认 seccomp 和宿主已启用的 LSM，不要求 `unshare`、特权模式、宿主 Docker socket 或宿主规则变更。平台若不支持所需调用则失败，不能改用宽松配置重试。
- [受信监督器](backend.py)为单线程，固定启动镜像中选定的脚本，不接收用户命令、路径、环境或登录凭据。仅保留 `CHOWN`（移交私有工作目录）、`SYS_CHROOT`（切换到单户文件树）、`SETGID` 和 `SETUID`（清组并永久降权）。在 **rootful 且无 userns-remap** 的 Docker 中，这些能力属于初始用户命名空间，不能称为仅在子用户命名空间有效。监督器、镜像和独占卷必须可信；不能让 Web 或业务模块与监督器共享这些权限。失守的监督器能破坏租户隔离。
- 每次分配在卷内以锁和唯一目录保留一个递增 UID/GID，不按账号数预建固定槽；不回收、不接管残留物。实际受 UID 映射、字节、inode 和进程资源上限约束。演练为每户复制一份最小运行文件树，程序归 root；严格模式只把 `/work` 交给该户。无 procfs/devfs、共享工作区或其他租户目录。卷不能由旁路写者修改或跨版本复用。
- 子进程先将标准输入输出接到空设备，仅保留一个专属已连接的 `AF_UNIX/SOCK_SEQPACKET` 端点（fd 3），再关闭其余描述符、切根并重置工作目录、清空附加组并设置所有 UID/GID、设置附加的默认拒绝 seccomp，最后用最小环境 `execve` 全新的 CPython。严格模式允许普通文件和现有端点读写；不允许创建/连接套接字、传递描述符、SysV IPC、发信号、创建线程或子进程、切换身份或改变能力。`CapBnd` 仍是监督器的四项上限，**不是**可用能力；`CapEff/Prm/Inh/Amb` 全零，`NoNewPrivs=1` 继承至 exec 之后。
- 父端用 `SO_PASSCRED` 对每条有界消息验证内核附带的 PID、UID、GID。不能用创建 socketpair 时的 `SO_PEERCRED` 代替实际发送者，也不把用户声称的账号作为凭证。拒绝截断、无凭据和身份不匹配的消息。这只认证本地进程，不替代 EAR 登录、Storage 或消息服务授权。

## 已测范围与缺口

[验证程序](prove.py)并发启动两个[真实 Python 工作进程](worker.py)，双向交换预期身份并确认拒绝，再各自写入并读回不同的合成标记、尝试读取对方已存在文件；核对进程身份、能力、过滤器数量、禁止的新套接字、IPC、权限恢复和遗留目录描述符。无需真实数据或密钥。

## 服务模式与接入协议

服务模式要求 Linux x86-64、Landlock ABI ≥ 6（内核开启 Landlock）、pidfd、glibc NPTL、libseccomp 和与[演练配置](proof.yaml)一致的运行权限。每个进程在降权后建立独立的抽象 Unix 套接字和信号作用域，再安装默认拒绝策略。除已经连接的 fd 3 外，只能创建 `AF_UNIX/SOCK_STREAM` 或同类型 socketpair；禁止 IP、其他套接字类型、文件描述符传递、创建新进程、身份切换和任意信号。允许受限线程、事件循环和 SQLite 所需的操作。不支持时直接拒绝，不通过关闭安全策略重试。Landlock 阻止跨作用域连接抽象套接字，不保证抽象名称不会被抢占；正式服务只使用路径端点。

发布镜像由受信构建器将 [backend.py](backend.py)、[ledger.py](ledger.py)、[daemon.py](daemon.py) 放入 `/opt`，以 `0:0` 运行 `/usr/local/bin/python3.12 -IBS /opt/daemon.py`。`/opt/ear-python-root` 是单独准备的只读程序模板，含 `usr/local/bin/python3.12`、所需标准库、已安装依赖及加载器、根目录的 `service.py`；程序文件和目录必须归 root 所有、无组／其他写权限、无符号链接、特殊节点或 set-id 位，租户 UID 可以读取程序并遍历目录。不要在模板中预建 `state` 或 `grants`，也不要放入凭据。工作进程运行 `/usr/local/bin/python3.12 -IB /service.py`，工作目录 `/state`，不接受外部命令、路径或环境。模板摘要变化时，只有已开通账号在旧程序、授权与私有日志均通过校验后才可切换。监督器在 `.claims` 内暂存新旧程序并持久化切换意图；不搬动 `state` 或 `grants`，不自动删除旧程序，中断后须用相同目标镜像续跑。程序树以外的存储格式变更不在此机制内。

Compose 与受限原生模式共用同一绑定流程。监督器串行授权短时受信子进程执行[账号绑定](ledger.py)，包括分配、复制、完整校验、切换及落盘。子进程保留两把卷锁，不持有其他账号的连接；通过私有管道只返回 UID。单线程监督器使用 pidfd 等待并回收子进程，期间继续为已有租约转发连接。相同 claim 在排队、绑定和租约存续期内都不能重复启动。停止时不再发放租约；请求方断开后不启动孤立服务。绑定可能已经落盘，不能以未收到 `ok` 判断未写入。

排障时对照宿主和监督器的 `account` 日志。各段独立计时，可能重叠，不要将耗时相加，也不要凭相邻行认定属于同一账号。

1. **绑定与确认**：监督器的 `bound` 是单次绑定耗时（不含排队），`image-verification-failed` 与 `bind-rejected` 区分镜像校验和其他绑定拒绝。宿主 `lease-ack` 计量等待启动回复的时间；`accepted` 只表示收到确认，`timeout`、`transport`、`invalid-ack` 均不能证明绑定未落盘。
2. **服务就绪**：宿主每次检查结束输出一条 `ready` 或 `readiness-failed`。`attempts` 是进入的轮数，`stage` 是结束阶段，`last_ok` 是最近通过的检查，`last_retry` 是最后一次触发重试的阶段与原因，即使后来成功也保留。`reason=deadline stage=gateway-stats` 表示最后一轮已通过 Storage 健康与身份检查，但网关统计探针未通过；不能据此断言网关恢复卡住。`ready` 不代表后续消息流复核或整个实例启动成功。
3. **监督与退出**：`stage=supervision` 表示监督检查未通过，不能按上次重试推断退出原因。另查监督器的租约存续耗时及固定类别，例如 `database-connect-timeout`、`relay-stopped`、`gateway-start-failed`、`forwarding-stopped`；`lease-closed` 也可能是宿主结束检查后主动收尾。退出分类仅供诊断，不作为授权或自动重试依据。不记录账号、凭据或异常正文，租约流内不插入日志。

服务模式的持久卷和控制协议：

- `/pool`：监督器独占的 `root:root 0700` 持久卷；受信单写者在 `.claims` 下排他登记 claim 和 UID、授权内容摘要、程序树摘要。`/pool/<uid>/grants` 为 `root:<uid> 0710`，`lane.json` 为 `root:<uid> 0440`，无法由工作进程修改。`/state` 为 `<uid>:<uid> 0711`，只允许监督器经受保护的 `/pool` 穿过并访问指定套接字，不授予通用读写权限。
- `/link`：只在受信侧车和开通监督器之间共享的专用本地卷，开通监督器可只读挂载；`root:10001 0710`，首次允许初始化空的 `root:root 0755/0700` 目录。`control.sock` 为 `root:10001 0620`。跨 PID 命名空间只验证 `SO_PEERCRED` 的 UID/GID 同为 10001，不信任请求里的身份，也不能让不受信的同 UID 进程访问这个卷。客户端也必须核验服务端身份。两端均不使用宿主路径或 Docker socket。
- 控制端点接受单个不超过 4096 字节、以 LF 结束的 ASCII JSON 对象，拒绝重复键、多余字段及非预期来源。`{"op":"ping"}` 在监督器启动检查通过后回复 `ok` 加 LF。`start` 精确字段是 `op, claim, grant, resume`：claim 为 24 位小写十六进制，resume 为布尔值，grant 为 `database, password, broker, writer, port`；库名必须是 `ear_c32_` 加 claim，三个凭据是各自不同的 43 位 URL 安全标记，port 是受信计划的消息端口。授权仅放入上述私有文件，不传参数、环境或日志。
- `start` 回复 `ok` 加 LF 只代表租约受理。保持连接，不得再发请求。工作进程连接 `/grants/.s.PGSQL.5432` 或 `/grants/broker.sock` 时，监督器核对实际已启动的 PID、UID 和 GID，逐个以 `p` 或 `b` 加一个 `SCM_RIGHTS` 描述符交付已连接的流。开通监督器负责对接该户经验证的数据库或消息端点，不得提供任意转发。仍须执行数据库、消息和应用层认证。
- 单独连接发送 `op` 为 `storage` 或 `gateway` 加 `claim`。工作进程绑定 `/state/storage.sock`、`/state/gateway.sock`、`/state/control.sock`，均为 `<uid>:<uid> 0606`（只允许在上述受保护的双层目录里使用）。侧车以 `O_PATH | O_NOFOLLOW` 固定实际套接字，验证所有权和对端凭据，再交付 `s` 加一个 `SCM_RIGHTS` 连接。收到 `no` 加 LF、EOF、意外标记或描述符数量不符时拒绝，不能自动转到别的账号。
- 租约 EOF 后通过该户控制连接发 `stop` 加 LF，等待协作退出；超时只用已持有的 pidfd，由降权到对应 UID 的短时受信助手停止确切的子进程，无法证明退出时关闭整个侧车，不扩大容器权限。恢复要求完全匹配的回执、授权、程序树和私有 `0700` 日志目录内非空的 `0600`、单链接普通文件 `/state/journal/journal.sqlite3`。这只是文件身份检查，业务服务另须验证日志内容及恢复结果。无回执时 `resume=true` 一律拒绝；`resume=false` 不会覆盖已有回执。部分初始化、归属不确定、缺少日志时不重新发放身份，不清除数据。

[并发服务验证](prove_service.py)运行两个真实 [asyncio 进程](service.py)，检查线程、SQLite WAL、协作停止和重启，并在双方都存在抽象套接字的情况下验证自己能连、另一户不能连。[跨容器验证](client.py)在独立 PID 和网络空间向真实侧车申请两户，检查身份、描述符转交、中断、强制退出和重启恢复，使用[合成服务](roundtrip.py)而非业务程序。没有证明真实 PostgreSQL、NATS、Uvicorn、Storage、Gateway 或其全部依赖已在此环境中集成，没有证明其他内核、AppArmor、Rootless、按户配额、迁移或数据清除。严格模式独立验收；未启用第二个测试开关时，不可宣称验证了服务模式。

## 显式受限容器模式（原生发行）

仅当受信启动器传入 `python3.12 -IBS /可信路径/daemon.py --restricted BASE BUNDLE` 时启用。无参数的 Compose 仍需原有只读根、x86-64、Landlock ABI ≥ 6，任何检查失败都不切换模式。本模式面向 Linux 小端 ARM64 / x86-64、glibc、pidfd、libseccomp；容器须独占、启用 seccomp、无 Docker socket。以下身份值为默认实例；[命名实例](../native/README.md#同一容器中的命名实例)由受信发行包指定独立的账号区间、监督身份与 BASE，RPC 不能指定实例。启动器负责确保 UID/GID 组合 10001:10001 仅给受信宿主，设备进程使用 10001:10002，200000–399999 专供账号，不能与其他进程、持久文件身份重叠。daemon 仍是单线程、`0:0`、四项能力上限及有效能力、`NoNewPrivs=1`，允许根文件系统可写；不把这些权限交给业务进程。

`BASE` 和 `BUNDLE` 是受信的绝对规范路径。`BASE` 为 `root:root 0755`，内有分别空置的 `pool`、`link`（初始 `root:root 0700`，重启沿用原目录）。控制端点 `BASE/link/control.sock`、租约协议、回执和退出语义同上。`BUNDLE/rootfs` 为 root 所有、不可由其他用户修改、无符号链接的原生服务树；内有 `/python/bin/python3.12`、`/service.py`、`/lane-connect.so` 和空的 `state`、`grants`、`tmp`。程序目录需可遍历，文件可读、程序可执行。构建时在仓库根执行（`BUNDLE` 指向可信的构建暂存目录）：

```sh
gcc -std=c11 -O2 -fPIC -shared -pthread -Wl,-z,relro,-z,now \
  -o "$BUNDLE/rootfs/lane-connect.so" deploy/portable/compose-isolation/lane-connect.c
chmod 0555 "$BUNDLE/rootfs/lane-connect.so"
```

- 切根、永久降权、绑定父进程死亡信号后，受信入口按顺序预绑定 `/state/{control,storage,gateway}.sock` 至 fd 4、5、6。只在对应服务启动时监听。安装 seccomp 后禁止工作进程调用 `bind`、`connect`、向指定地址 `sendto`、`sendmsg`、发送信号或创建子进程，不依赖抽象套接字的 Landlock 作用域。
- [连接适配器](lane-connect.c) 仅用于兼容 libpq 和 Python，并非安全边界。独占的 fd 3 使用 `SOCK_SEQPACKET`；工作进程只能经 `recvmsg(3, …)` 接收描述符。监督器按每条消息实际 `SCM_CREDENTIALS` 校验 PID/UID/GID，只接受单字节 `p`、`b`、获准时的 `m`，或 `s`；前三者在两端分别交付同一对流描述符，后者只连经 inode、权限和对端身份复核的本户 Storage。未传递任何工作进程提供的路径或网络地址。不另启代理进程。工作进程发起协议错误、异常退出或监督连接断开时结束该租约。
- `uv run --locked pytest -q tests/test_restricted_lanes.py` 在无特权子进程内编译适配器、安装过滤器并验证合成连接和实际 libpq 启动报文。不代替特权启动器、真实账号切根、数据库、消息、模型或整包验收。
