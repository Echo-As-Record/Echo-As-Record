---
audience: human
doc-type: guide
based-on: account-runtime Plan、Storage RelayConfig 与本地双 broker 合成验证
---

# Portable JetStream：独立 broker 的首次准备与受控运行

本组件只供发行/集成开发使用。**生成配置不代表 broker 正在运行，更不代表账号 ready。** 当前两个 portable 发行目标均不调用它，无需为已有安装创建目录、下载二进制或启动 NATS。

[prepare_new_broker](jetstream.py) 接受显式的独立私有资源池路径与已由可信协调器分配的 [Plan](../account-runtime/provision_accounts.py)，不是接收账号请求的接口。每个 subject 在池内排他创建一个目录、一个数据目录与一份 `0600` 配置，返回配置路径而非凭据。每个计划运行一个独立 `nats-server`，只绑定计划的 IPv4 回环端口，仅接受该计划的 token；没有监控/集群监听，也不靠不同 subject 前缀隔离数据。64 MB 文件存储、8 MB 内存存储与现有账户 broker 配置一致；不是整个进程/文件系统的硬配额。

- 协调器必须为不同账号分配不同的随机 token、claim 和固定端口，负责锁、生命周期与容量；这段代码不分配端口、不创建计划。不接受共享 broker、外部 URL 或环境变量回退。
- 明确指定**新部署专用**且已存在的本地 `0700` 资源池，不指向活跃账号目录；父路径由 root 或当前用户控制，不经符号链接。非 root 运行，信任文件系统、挂载及同一 UID 的宿主操作员；不是同 UID 任意进程间的文件隔离。路径不可含换行、双引号、反斜线或 `$`。输入目录权限不符合要求时不代为修复。
- 同名目录存在（包括空、链接或中途失败留下的目录）即拒绝；不覆盖、收养、递归清理、自动重试或发回执。首次创建成功的配置使用绝对 store 路径，不依赖调用者当前目录。迁移、重启时的所有权证明、备份/恢复及未知状态修复不在此函数内。
- 将配置用于单独的可信 NATS 2.11 服务，用 `managed_broker` 启动并持有本次子进程，外层监督器还要提供资源限额并持续检查存活状态。不能仅因规划端口上存在响应就发送 token 或认定就绪：端口可能由其他进程占用。只让对应账号的 Storage/relay 接触 token；浏览器和业务模块继续走 Storage。回环是同网络命名空间中的地址，不是跨容器私网传输方案。

`managed_broker` 另需逐户独占的私有控制目录。它持有文件锁，用独立回执绑定计划认领标识、主体、指纹、数据及上层目录的设备号和 inode。恢复时缺少回执、原目录被替换、配置字节变化均拒绝。它只检查自身子进程在本次私有临时目录报告的监听集合；不会连接占用端口的进程，不对外暴露管理命令。托管进程启动不是消息和消费者验证，也不能代替应用层认证，外层必须在服务异常退出时停止准入。

## 可重现的组件验证

使用现有工作区开发依赖和**显式选定的可信、可执行的** NATS 2.11 二进制；测试不下载二进制，不读宿主 broker 配置，不使用 Docker/socket。仅为合成测试启动非 root 子进程。例：

```sh
EAR_PORTABLE_TEST_NATS_SERVER=/absolute/path/to/nats-server \
  uv run --locked pytest -q tests/test_portable_jetstream.py
```

未指定二进制时会跳过真实服务测试，不能当作隔离验收。真实用例通过 [账户 relay 绑定](../account-runtime/provision_local.py)、[Storage 发布端](../../modules/core/storage/src/ear_storage/relay.py) 与 [拉取消费端](../../modules/core/storage/src/ear_storage/consumer_broker.py) 验证：两个账号使用同名 stream、subject、消息去重 ID 和 durable，仍各自保留独立内容、去重记录与 ACK；匿名及交叉 token 双向均被 broker 拒绝；停止并重启一个 broker 后，原持久消息与 durable 可恢复，另一个 broker 不受影响。另验证占用端口时不会改绑或探测占用者。

这不替换现有 Docker broker 验证器及它的容器回执。[原生发布构建](native/README.md)已包含固定 broker 和许可证，验收直接使用包内二进制。但未接入日常启动、容器网络/存储绑定、账号编排或 PostgreSQL outbox 全链路，尚不能作为个人空间或生产隔离验收。
