# Ear Server

Ear 用于采集、保存和查看录音等个人原始数据。本仓库提供手机端和桌面端共用的服务端 API。

重写分支已实现 `dev0-1` 的注册、登录、查询当前用户、退出、上传、列表、详情和原件下载。**这是开发版，不要连接旧版数据库、旧版原件目录或直接替换旧版服务。** 不含旧数据迁移、删除接口、音频处理、AI 或客户端界面。

## 先跑一次完整验收

在 Linux 仓库根目录准备 [uv](https://docs.astral.sh/uv/getting-started/installation/)、Python 3.14 和本机 Docker，引擎需能提供 `postgres:17-alpine` 镜像。执行：

```sh
uv run --locked python integration.py
```

[验收程序](integration.py)只使用新建的无网络 PostgreSQL 容器、临时目录、回环地址和合成数据。它先运行全套测试，再从空库初始化，启动真实 HTTP 进程，注册、登录、上传一秒合成 WAV。停止 Ear 并重启 PostgreSQL 后，启动新的 Ear 进程，核对原实例、原令牌、列表、详情、逐字节下载、幂等重试和退出。**验收结束会销毁临时环境，不用于留存文件。**

## 本地运行

先复制[示例配置](config.example.toml)，只允许当前用户读取。默认监听 `127.0.0.1:8001`。

```sh
umask 077
cp -n config.example.toml config.toml
```

仅看接口文档时，不配置 `[storage]`，直接运行下方启动命令。此时 `/info` 返回 `mock`、共享占位 ID 和协议版本；保留完整 OpenAPI，业务请求在读取请求体前返回 `503 storage-not-configured`，不模拟成功。

### 启用真实账号和存储

1. 准备**独立、空的 PostgreSQL 数据库**和只用于该库的非超级用户，须能在当前 schema 建表。已用 PostgreSQL 17 验证。使用 UTF-8，启用 `fsync` 和 `full_page_writes`，不要使用临时盘。举例：在新建的开发集群中由数据库管理员执行 `createuser --pwprompt ear`、`createdb --owner=ear ear`，再为运行 Ear 的系统用户配置权限为 `0600` 的 [libpq 密码文件](https://www.postgresql.org/docs/current/libpq-pgpass.html)。
2. 编辑 `config.toml`，取消示例中 `[storage]` 及其字段的注释。`dsn` 必须明确指定数据库名，例如 `dbname=ear user=ear host=127.0.0.1`。`directory` 是独占的空目录或尚不存在的目录，相对**配置文件所在目录**解析。父目录须存在，磁盘须支持普通文件、硬链接和目录 `fsync`。长期运行请使用仓库外的持久化目录，限制为运行用户可访问。不要把配置、数据库密码或原件提交到 Git。
3. 初始化一次。首位管理员通过交互式命令创建，普通注册不会自动授予管理员权限。公开注册默认关闭。若要验证客户端注册，将现有 `[auth]` 下的 `registration_enabled` 设为 `true`，用完后改回 `false` 并重启。

```sh
uv run --locked --no-dev python main.py --init
uv run --locked --no-dev python main.py --init-admin
```

### 启动或重启

```sh
uv run --locked --no-dev python main.py
```

上述三个命令均可加 `--config /绝对路径/config.toml`。按 `Ctrl+C` 停止。重启只执行启动命令，不重新初始化。连接失败、实例版本错误、数据库与原件目录的标记不匹配时拒绝启动，不降级为 Mock。直接运行 `uvicorn main:app` 不读取实例配置，只会得到文档模式。

## 验证服务

- [健康检查](http://127.0.0.1:8001/health/live) 应返回 `200 {"status":"ok"}`。它只证明 HTTP 进程存活，不检查数据库、剩余空间或原件完整性。
- [服务信息](http://127.0.0.1:8001/info) 应显示预期的 `instance_id` 和 `mode`。真实业务仅在 `normal` 模式可用。通过 [Swagger UI](http://127.0.0.1:8001/docs) 或 [OpenAPI](http://127.0.0.1:8001/openapi.json) 查看完整契约。跨端映射见 [API 规范](API-Standard.md#原始数据上传)。
- 跨设备访问必须使用受信 HTTPS 入口；不要在公共明文 HTTP 上传凭据、令牌或个人文件。正式使用前还需评审访问控制、备份、容量和恢复。当前不信任代理转发头；使用反向代理时，其后的客户端会共享来源限额。

## 持久化和故障处理

- PostgreSQL 保存实例身份、用户、会话摘要和采集字段。原件目录下的 `.ear-instance` 将目录绑定到实例。不要在线切换挂载、重置用户编号、单独替换数据库或改动原件。迁移或恢复时应停写并成套备份、恢复两者，先在隔离环境核验，再恢复访问。
- [上传实现](raw_storage.py)先独立计算大小和 SHA-256，同步临时文件，再在数据库事务中按账号和 ID 争取唯一记录。以硬链接发布原件且不覆盖，目录同步后才提交事务、返回回执。失败后可能留下未关联文件，但不会因为已有同名文件而直接承认成功。已有记录重试时重新校验原件。持久化不等于独立备份。
- 文件默认上限 512 MiB；大文件会先暂存到系统临时目录，再复制到原件盘。为并发请求在两处预留空间。数据库不可用、磁盘满或校验失败时，客户端保留本地副本。若原件缺失、损坏或目录错配，应先停写、保全现场并核对备份，不自动覆盖或批量清理。异常中断可能留下 `.incoming-` 前缀临时文件或未提交的原件，当前无自动回收任务。

## 参与开发

参阅[贡献指南](CONTRIBUTING.md)、[设计决策](DECISIONS.md)和[待办事项](TODO.md)。
