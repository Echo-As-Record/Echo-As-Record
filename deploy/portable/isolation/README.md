---
audience: human
doc-type: guide
based-on: Linux x86-64 非特权命名空间与进程隔离验收
---

# 原生账号工作进程隔离组件

[受信启动器](jail.py)只接收发布方验证的只读程序树和由可信协调器指定的资源，不读取网页参数。它在独立用户、挂载、PID、IPC、网络等命名空间内运行进程；除私有状态目录和临时空间外，只挂入明确授权的只读文件和 Unix 套接字。进程没有宿主 `/proc`、其他租户的目录或继承的会话凭据。[系统调用策略](policy.py)默认拒绝，只采用本机 Linux x86-64 或小端 AArch64 ABI、线程及本地 Unix 通信，不支持直接使用 IP。禁止在启动失败后改为普通子进程。

开发者运行真实隔离探针需可信、非 setuid、没有文件能力的 Bubblewrap（实测 0.13.1），支持非特权用户命名空间的 Linux、libseccomp 和构造测试根文件树所需的 `ldd`。示例：

```sh
EAR_PORTABLE_BWRAP=/absolute/path/to/bwrap uv run --locked pytest -q tests/test_portable_isolation_native.py
```

测试用普通 CPython 运行线程、读写自己的状态、访问自己的授权文件和 Unix 服务，同时尝试访问未授权的凭据、套接字、进程和继承描述符。两种架构都须在各自的原生内核上验证；跨架构系统调用表检查不能替代真机验收。未提供辅助程序时跳过完整进程测试；策略编译成功不是进程隔离验收。请勿关闭主机的安全限制来运行它。

## 从发布构建输入验证真实 Storage 服务

在可信、无个人资料的 Linux x86-64 或小端 AArch64 glibc 原生构建环境中调用 [build_rootfs](rootfs.py)：`build_rootfs(python, destination)` 的两个参数均为绝对规范 `Path`；前者是已验签或已校验摘要，并已安装锁定、非 editable 依赖的自包含 Python 3.12 树，后者是尚不存在的独立目录。只复制指定解释器、标准库、包和固定的加载器及系统运行库，不挂载宿主目录、`/etc` 或 `/proc`，不读取宿主 Python 的 site-packages。它不鉴定输入包的来源，也不会扫描包中任意嵌入的秘密。发布者应核对构建镜像、库来源、再分发许可及随附版权文件；只在组装、校验全部成功后发布。将可信固定入口放在新树的 `/service.py`，使用原有 `start_worker(helper, lane, ("/python/bin/python3.12", "-IB", "/service.py"))`。CPython 打开脚本所需的 `FIOCLEX` 只设置描述符的 close-on-exec 位，网络策略仍然仅允许 Unix 套接字。

在可信的、使用 [原生构建器](../native/README.md) 制成并解压的含数据库和消息组件的发行目录上，执行：

```sh
TMPDIR=/var/tmp EAR_PORTABLE_BWRAP=/absolute/path/to/bwrap \
  EAR_PORTABLE_SERVICE_RELEASE=/absolute/path/to/ear-portable \
  uv run --locked pytest -q tests/test_portable_isolation_native.py
```

测试在独立临时目录创建 PostgreSQL 集群，按账号建立两个独立数据库和角色。两个工作进程使用同一只读程序树、不同的 `/state`，只挂入该户的 `/grants/lane.json`、数据库套接字 `/grants/.s.PGSQL.5432` 和指定的 `/grants/broker.sock`。测试检查包来源、真实 psycopg 查询、SQLite WAL、Uvicorn 的 Storage 就绪与认证、双向跨账号访问拒绝及通过各自控制套接字正常退出。只有 Storage 服务实际启动；导入 Gateway 不等于其日志和调用已验证，探测 broker 套接字可连不等于 JetStream 已验证。未提供解压归档时跳过此集成测试。Bubblewrap 监督进程收到 SIGTERM 不保证将信号转交服务；优先用独立控制通道协作关闭并核对退出结果，不把监督进程返回视为业务排空。

**集成边界**：调用者负责核验辅助程序及完整只读程序树来源、保证没有隐藏秘密或其他可写副本、逐户独占挂载目录、绑定授权资源和管理进程退出。挂载的流式端点仍须做服务身份核验。[完整原生候选包](../native/README.md)已使用此启动器。账号分配、服务验证和个人空间发布由[开通服务](../runtime.py)与受信协调器负责；单项隔离测试不证明端到端开通或按户配额。Docker 默认安全配置下不能假设允许创建上述命名空间，另见 [Compose 隔离验证](../compose-isolation/README.md)。
