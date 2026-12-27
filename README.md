# Eupho Server

Eupho（Euphonium）用于采集、保存和查看录音等个人原始数据。本仓库提供 Desktop 和 Phone 共用的服务端 API。

**当前源码：Core 0.13.0，HTTP `dev0-2`，独立的 Eupho PostgreSQL 存储 v1。** 连接前先核对 `/info`，源码版本不代表已部署版本。**旧库一律拒绝，即使版本号也是 v1。** 已有环境请先读[备份、重建与回退](#备份重建与回退)，不要对原库或原件目录执行初始化。

[标准服务](docs/development/role-services.md)、应用角色和账号授权规则不变。默认只提供 `dev0-2`。过渡期可在 `[server]` 临时设置 `legacy_data_api = true` 并重启，为旧客户端开放 `dev0-1` 的[账号、原始数据和记录](API-Standard.md#旧客户端临时数据通道)。它不兼容旧存储，也不恢复旧应用、授权或任务接口。两端完成适配后移除开关并重启。

Core 提供注册、登录、会话、原始数据上传与下载、列表和详情，以及[记录查询、修改和删除](API-Standard.md#记录)。首次收件创建一条可独立编辑或删除的基础记录。新库不预装功能模块；没有在线处理器时仍可保存原件和基础记录。不含旧库迁移、原始数据删除、模型权重或客户端界面。

需要在线模块时，Tenon 可直接从本仓库根目录或 Git 安装 [Core 源码包](docs/development/tenon.md#源码安装与更新)。启动器自带两种 Linux 架构的 uv，首次启动可能需要联网。安装不会初始化数据库，也不自动更新、启用或授权。

想为 Eupho 增加功能？从[三模块模板](docs/developer/README.md)开始。处理器根据获准的原件生成记录，应用负责页面和自己的业务数据。入门练习不需要启动本服务。

## 仓库导航

| 需要做什么 | 从这里开始 |
|---|---|
| 启动服务或检查数据 | [本地运行](#本地运行) · [持久化和故障处理](#持久化和故障处理) · [示例配置](deploy/config.example.toml) |
| 对接客户端 | [HTTP 规范](API-Standard.md) · [在线功能、我的授权与跨端验收](docs/development/dev0-2.md) · [UI 契约](contracts/ui/) |
| 接入模块 | [Tenon 操作指南](docs/development/tenon.md) · [标准服务](docs/development/role-services.md) · [处理任务](docs/development/live-tasks.md) · [应用网关](docs/development/apps.md) |
| 开发功能包 | [模块作者指南](docs/developer/README.md) · [修改第一个处理器](docs/developer/getting-started.md) · [开发应用](docs/developer/app.md) · [检查源码包](docs/developer/testing.md) |
| 贡献代码 | [Core](src/eupho_core/) · [清单](package.toml) · [本地检查和 CI](CONTRIBUTING.md#提交前验收) · [术语](docs/glossary.md) |

## 先跑一次完整验收

在 Linux 仓库根目录准备 [uv](https://docs.astral.sh/uv/getting-started/installation/)、Python 3.14 和本机 Docker，引擎需能提供 `postgres:17-alpine`。只使用合成材料，不连接现有实例。

```sh
uv run --locked python -m tests.integration.server
```

[验收程序](tests/integration/server.py)先在无网络 PostgreSQL 容器中运行全套测试，再用独立新容器和回环 HTTP 进程验证注册、登录、合成 WAV 上传和基础记录编辑。重启后核对实例、原令牌、列表、详情、逐字节下载、幂等重试、修改保留、旧修订拒绝、删除不复活和退出。**临时环境会销毁，不用于留存文件。** 这项检查不运行 Tenon。

### 可选：真实 Tenon 双模块验收

按[复现说明](docs/development/tenon.md#复现)准备固定修订的宿主并设置 `TENON`。以下处理器和应用联调均从受信的仓库根直接安装 Core 并[预热](docs/development/tenon.md#首次启动与预热)，首次可能需要联网。在仓库根执行：

```sh
uv run --locked python -m tests.integration.tenon --tenon "${TENON:?请指定宿主二进制绝对路径}"
```

HTTP 由宿主中的 Core 提供。[无 SDK 合成处理器](tests/fixtures/sample/main.py)验证动态服务许可、用户确认、反向读取、成功零条、打回、进程中断、迟到提交和重启。源码安装检查和五项宿主联调见[Tenon 操作指南](docs/development/tenon.md)。

### 真实应用网关

```sh
uv run --locked python -m tests.integration.app --tenon "${TENON:?请指定宿主二进制绝对路径}"
```

使用[合成 App](tests/fixtures/app/probe.py)验证在线描述、页面资源和[网关调用](docs/development/apps.md)。普通应用无需反向依赖；读取本人记录的受保护调用另行授权。这不代表客户端或外部模型已经验收。

### 短录音转写与解码验证

[声音处理器](https://github.com/eupho-project/eupho-audio/tree/dev)独立构建、自检、安装和测试。选择符合[现行处理器协议](docs/development/live-tasks.md#处理器协议与回调)的修订，按其说明准备解码环境和识别器，再授予[双向服务许可](docs/development/tenon.md#装配和授权示例)及账号输入权限。Core 不安装 FFmpeg 或下载模型。合成输入和测试替身不验证真人识别质量。

## 本地运行

用未占用的开发目录和配置，默认监听 `127.0.0.1:8001`。已有配置时不要覆盖或误用。

```sh
umask 077
cp -n deploy/config.example.toml config.toml
```

仅查文档时不配置 `[storage]`，直接[启动](#启动或重启)。`/info` 返回 `mock`、共享占位 ID 和协议版本；保留完整 OpenAPI，业务请求在读取请求体前返回 `503 storage-not-configured`，不模拟成功。

### 启用真实账号和存储

1. 在开发集群准备**独立空库**和只用于该库的非超级用户，须能在当前 schema 建表。已用 PostgreSQL 17 验证。使用 UTF-8，启用 `fsync` 和 `full_page_writes`，不要使用临时盘。例如由管理员执行 `createuser --pwprompt eupho`、`createdb --owner=eupho eupho`，再为运行用户配置权限为 `0600` 的 [libpq 密码文件](https://www.postgresql.org/docs/current/libpq-pgpass.html)。
2. 编辑 `config.toml`，取消 `[storage]` 及其字段的注释。`dsn` 必须明确指定数据库名，例如 `dbname=eupho user=eupho host=127.0.0.1`。`directory` 是独占空目录或尚不存在的目录，相对**配置文件所在目录**解析。父目录须存在，磁盘须支持普通文件、硬链接和目录 `fsync`。长期运行使用仓库外的持久化目录，仅允许运行用户访问。不要提交配置、凭据或原件。
3. 首次安装在交互式终端执行以下命令。它先初始化 Eupho v1 存储并生成新实例 ID，再创建首位管理员，完成后退出。指定 `--init-admin` 时先检查交互终端，非交互运行不会先行初始化。

```sh
uv run --locked --no-dev python main.py --init --init-admin
```

也可分步执行 `--init` 和 `--init-admin`，两步分别提交。若已显示“实例已初始化”但管理员创建失败，核对账号后，用同一配置**只重试第二步**：

```sh
uv run --locked --no-dev python main.py --init-admin
```

普通注册不会自动授予管理员权限。公开注册默认关闭。若要验证客户端注册，将 `[auth]` 下的 `registration_enabled` 设为 `true`，用完改回 `false` 并重启。

### 在线模块与本人授权

[独立 HTTP](#启动或重启)与 [Tenon 下的 Core](docs/development/tenon.md)是同一实例的两种**互斥**运行方式。独立运行时在线目录为空，可读本人历史、查询并撤销保留授权；不执行应用调用，也不为离线处理器排队。需要功能模块时停止独立进程，改由 Tenon 启动 Core。

Core 只使用获准的[标准服务](docs/development/role-services.md)，安装包和宿主服务许可不能代替[本人授权](docs/development/dev0-2.md#操作与并发)。只为首次收件时在线、声明匹配且本人已确认范围内的处理器建任务；重传、授权、复联和升级不补算。处理本实例已保存的原件需[显式重处理](API-Standard.md#处理任务)。撤权会取消排队项，已领取的任务仍可完成并发布记录。应用则在[交付前和每次受保护调用时](docs/development/apps.md#一次业务调用)分别核验权限。

**个人设置独立于授权。** 对在线目录中标记 `has_settings` 的模块，用户可在启用或授权前调整自己的业务偏好。保存不自动启用模块，不修改权限，也不触发重算。处理器在领取、App 在每次业务调用时取得设置快照。个人设置不能保存凭据或代替部署配置。

### 备份、重建与回退

**Core 0.13.0 不提供原地升级、迁移或降级。** 旧库及其备份只能用匹配的旧程序打开。不要改表名、版本号或目录标记来绕过检查，不在运行库转换或删除数据。重建得到的是空白新实例，不是原实例恢复。设计依据见 [D040](docs/DECISIONS.md#d040-eupho-存储从独立的-v1-开始)。

1. **先核对和备份。** 在获准的维护窗口暂停客户端自动上传与其他写入，核对旧实例 ID、数据库、原件目录、宿主运行根和在途任务。待任务妥善收尾后停止写者并防止自动拉起。同一停写点成套备份数据库、含隐藏标记的原件目录、宿主与模块私有数据、配置、凭据和匹配的程序与运行环境。保留旧环境和独立备份。
2. **隔离试还原。** 用匹配的程序恢复整套副本，核对实例身份、账号、原件数量与摘要、记录、格式、任务、回执、授权和应用私有数据。备份不完整、无法恢复或对账不符时停止。不要让副本接收线上流量。
3. **先演练，再单独批准。** 在隔离测试实例用合成数据完成[两端验收](docs/development/dev0-2.md#desktop-与-phone-验收门槛)，尤其验证同址换实例时会暂停旧请求并保留本地副本。正式重建和切换须另获明确批准；代码合并、软件包更新或演练通过均不代表获准。
4. **另建实例。** 使用新配置、独立的新空库、新空原件目录和隔离的宿主运行根，按[首次安装](#启用真实账号和存储)初始化。核对新 `instance_id` 与旧值不同，重新建立账号、服务许可和本人授权。两端按[新实例核对步骤](docs/development/dev0-2.md#切换到新实例)确认归属后再开放访问。不得复制旧会话、授权、私有分区或自动重放旧上传。
5. **异常时停写。** 保全新实例及新增写入，按批准的回退方案切回保留的旧环境，必要时用同一备份点成套恢复。重新核对实例、数据和客户端绑定后再恢复访问。不要混用两套库、目录或程序；回退不会自动合并新增数据。切换成功也不清理旧环境或备份。

### 启动或重启

```sh
uv run --locked --no-dev python main.py
```

初始化和启动命令均可加 `--config /绝对路径/config.toml`。按 `Ctrl+C` 停止。重启不重新初始化。真实模式下独立 Core 和 Tenon Core 均通过 `db.writer()` 持有 PostgreSQL 会话锁，业务连接复核实例和写入资格。更换端口或运行根不能绕过单写者限制；锁冲突或连接中断应先核查原进程，不强制解锁。存储配置错误不会降级为 Mock。直接运行 `uvicorn main:app` 不读取实例配置，只提供文档模式。

## 验证服务

- [健康检查](http://127.0.0.1:8001/health/live) 应返回 `200 {"status":"ok"}`。它只证明 HTTP 进程存活，不检查数据库、剩余空间或原件完整性。
- [服务信息](http://127.0.0.1:8001/info) 应显示预期的 `instance_id`、`mode` 和 `api_versions`，默认仅列 `dev0-2`；临时基础通道开启时另列 `dev0-1`。真实业务仅在 `normal` 模式可用。通过 [Swagger UI](http://127.0.0.1:8001/docs) 或 [OpenAPI](http://127.0.0.1:8001/openapi.json) 查看完整契约。跨端映射见 [API 规范](API-Standard.md#原始数据上传)。
- 跨设备访问必须使用受信 HTTPS 入口；不要在公共明文 HTTP 上传凭据、令牌或个人文件。正式使用前还需评审访问控制、备份、容量和恢复。当前不信任代理转发头。注册和登录只限制密码处理并发，不按来源限制请求频率；公网部署前应另行评估防止持续尝试登录和滥用注册的措施。

## 持久化和故障处理

- PostgreSQL 保存实例身份、用户、会话摘要、采集字段、记录、记录格式、任务、角色、账号授权及个人业务设置。App 私有数据库另由模块持久化。[实例表](src/eupho_core/sql/schema.sql) `eupho_instance` 保存存储版本和实例 ID；原件目录下的 `.eupho-instance` 必须与该 ID 一致。不要在线切换挂载、重置用户编号、单独替换数据库或改动原件。恢复时按[成套备份步骤](#备份重建与回退)核对。
- [上传实现](src/eupho_core/raw_data/storage.py)先独立计算大小和 SHA-256，同步临时文件，再在数据库事务中按账号和 ID 争取唯一记录。首次写入时在同一事务中创建基础记录。以硬链接发布原件且不覆盖，目录同步后才提交事务、返回回执。失败后可能留下未关联文件，但不会因为已有同名文件而直接承认成功。已有记录重试时重新校验原件。持久化不等于独立备份。
- 若首次初始化中断，目录标记可能先于数据库提交落盘。先保全现场、核对目录和数据库是否已绑定；不得仅因启动失败就删除标记、清空目录或强制初始化。
- 文件默认上限 512 MiB；大文件会先暂存到系统临时目录，再复制到原件盘。为并发请求在两处预留空间。数据库不可用、磁盘满或校验失败时，客户端保留本地副本。若原件缺失、损坏或目录错配，应先停写、保全现场并核对备份，不自动覆盖或批量清理。异常中断可能留下 `.incoming-` 前缀临时文件或未提交的原件，当前无自动回收任务。

## 参与开发

参阅[贡献指南](CONTRIBUTING.md)、[设计决策](docs/DECISIONS.md)和[待办事项](docs/TODO.md)。
