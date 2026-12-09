---
audience: human
doc-type: guide
based-on: Linux x86-64、Docker Compose 独立双进程隔离演练
---

# Compose 内逐户进程隔离：独立验证件

这是[便携发行提案](../../../docs/proposals/portable-distributions.md)的一个运行后端原语，不是账号开通器。根 Compose 不引用此目录。它不提供登录、Web、数据库或真实业务服务，也不能作为个人空间 `ready` 的证据。

在测试用 Linux x86-64、本机 Unix Docker 端点与 Compose 插件上，从仓库根运行：

```sh
EAR_RUN_COMPOSE_ISOLATION=1 uv run --locked pytest -q tests/test_portable_compose_isolation.py
```

该用例构建固定摘要的 Python 3.12 slim 镜像（本地缺失时由构建端拉取），仅使用镜像内的标准库、动态库与 libseccomp。构建步骤不联网；不挂宿主路径，不发布端口。测试创建随机 Compose 项目，在启动前检查容器的实际配置，结束后删除该项目的容器、测试卷和本地镜像标签，再回查；不会清理 Docker 构建缓存。没打开开关只做静态检查。

## 信任边界

- [演练配置](proof.yaml)是单个只读根文件系统、私有 PID/IPC、无网络的容器，只挂独占测试卷。保留 Docker 默认 seccomp 和宿主已启用的 LSM，不要求 `unshare`、特权模式、宿主 Docker socket 或宿主规则变更。平台若不支持所需调用则失败，不能改用宽松配置重试。
- [受信监督器](backend.py)为单线程，固定启动镜像中选定的脚本，不接收用户命令、路径、环境或登录凭据。仅保留 `CHOWN`（移交私有工作目录）、`SYS_CHROOT`（切换到单户文件树）、`SETGID` 和 `SETUID`（清组并永久降权）。在 **rootful 且无 userns-remap** 的 Docker 中，这些能力属于初始用户命名空间，不能称为仅在子用户命名空间有效。监督器、镜像和独占卷必须可信；不能让 Web 或业务模块与监督器共享这些权限。失守的监督器能破坏租户隔离。
- 每次分配在卷内以锁和唯一目录保留一个递增 UID/GID，不按账号数预建固定槽；不回收、不接管残留物。实际受 UID 映射、字节、inode 和进程资源上限约束。演练为每户复制一份最小运行文件树，程序归 root；只有 `/work` 交给该户。无 procfs/devfs、共享工作区或其他租户目录。卷不能由旁路写者修改或跨版本复用。
- 子进程先将标准输入输出接到空设备，仅保留一个专属已连接的 `AF_UNIX/SOCK_SEQPACKET` 端点（fd 3），再关闭其余描述符、切根并重置工作目录、清空附加组并设置所有 UID/GID、设置附加的默认拒绝 seccomp，最后用最小环境 `execve` 全新的 CPython。允许普通文件和现有端点读写；不允许创建/连接套接字、传递描述符、SysV IPC、发信号、创建线程或子进程、切换身份或改变能力。`CapBnd` 仍是监督器的四项上限，**不是**可用能力；`CapEff/Prm/Inh/Amb` 全零，`NoNewPrivs=1` 继承至 exec 之后。
- 父端用 `SO_PASSCRED` 对每条有界消息验证内核附带的 PID、UID、GID。不能用创建 socketpair 时的 `SO_PEERCRED` 代替实际发送者，也不把用户声称的账号作为凭证。拒绝截断、无凭据和身份不匹配的消息。这只认证本地进程，不替代 EAR 登录、Storage 或消息服务授权。

## 已测范围与缺口

[验证程序](prove.py)并发启动两个[真实 Python 工作进程](worker.py)，双向交换预期身份并确认拒绝，再各自写入并读回不同的合成标记、尝试读取对方已存在文件；核对进程身份、能力、过滤器数量、禁止的新套接字、IPC、权限恢复和遗留目录描述符。无需真实数据或密钥。

**限制**：此端点不是通用代理，也不支持原样运行需要监听/连接、线程或外部依赖的 Storage、Gateway、PostgreSQL 或 NATS。仍需实现受信主体到资源的持久映射、限定协议的端点适配和服务级授权、故障恢复与清除、按户停止和资源配额。监督器没有 `CAP_KILL`，不能强制杀死不合作的其他 UID；演练依赖协作退出或整个一次性容器结束。没有证明抵御资源耗尽、内核漏洞或侧信道，也没有证明其他内核、AppArmor 配置或 Rootless 环境兼容。
