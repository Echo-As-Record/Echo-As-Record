# Ear Server

Ear 用于采集、保存和查看录音等个人原始数据。本仓库提供手机端和桌面端共用的服务端 API。

本仓库已实现 `dev0-1` 的注册、登录、查询当前用户、退出、上传、列表、详情和原件下载，以及[记录的查询、修改和删除](API-Standard.md#记录)。Core 随首次上传创建一条基础记录，记录可独立编辑或删除。**这是开发版，不要连接旧版数据库、旧版原件目录或直接替换旧版服务。** Core 0.8.0 可独立运行，新库不预装任何功能模块。各个处理器分别登记，所有处理器按账号默认停用。处理任务仅由 Tenon Host 下的 Core 调度；本仓库不内置宿主。不含重写前的数据迁移、原始数据删除、模型权重或客户端界面。

新贡献者请先读[本地检查和 CI](CONTRIBUTING.md#提交前验收)。[持续集成](.github/workflows/ci.yml)只使用临时数据库、独立宿主和合成材料，不登录现有实例，不调用推理服务，不负责部署。术语见[新版术语入口](docs/glossary.md)。

## 仓库导航

| 位置 | 职责 |
|---|---|
| [Core](src/ear_core/) · [Tenon 清单](package.toml) | HTTP、账号、原件、记录、任务、模块目录与网关；仍是一个运行模块。 |
| [Package 开发模板](https://github.com/Echo-As-Record/ear-package-template) · [声音处理器](https://github.com/Echo-As-Record/ear-speech/blob/9bace52aa32a17dc729ced6beaedc16cb8495cb2/README.md) | 外部仓库；示范无 SDK 双文件包与独立交付的真实处理器。 |
| [公共契约](contracts/ui/) · [HTTP 规范](API-Standard.md) | 页面与调用 Schema、跨端 API。 |
| [通用处理器设计](docs/design/processors.md) | 已确认的单原件边界、任务执行和结果发布原则，区分设计目标与现有实现。 |
| [标准服务契约 E1](docs/development/role-services.md) | 不含扩展表的处理器描述及隔离验收；尚未切换线上登记或调度。 |
| [部署](deploy/) · [装配工具](tools/tenon_packages.py) | Core 配置样例和开发包装配，不含实例凭据、模型或用户材料。 |
| [测试](tests/) · [集成验收](tests/integration/) | 单元、临时数据库、通用处理器与应用网关验收。 |
| [开发说明](CONTRIBUTING.md#目录和交付边界) · [决策](docs/DECISIONS.md) | 源码入口、交付边界和待处理依赖。 |

## 先跑一次完整验收

在 Linux 仓库根目录准备 [uv](https://docs.astral.sh/uv/getting-started/installation/)、Python 3.14 和本机 Docker，引擎需能提供 `postgres:17-alpine` 镜像。执行：

```sh
uv run --locked python -m tests.integration.server
```

[验收程序](tests/integration/server.py)只使用新建的无网络 PostgreSQL 容器、临时目录、回环地址和合成数据。它先运行全套测试，再在独立的新容器中从空库初始化，启动真实 HTTP 进程，注册、登录、上传一秒合成 WAV 并编辑基础记录。停止 Ear 并重启 PostgreSQL 后，启动新的 Ear 进程，核对原实例、原令牌、列表、详情、逐字节下载、幂等重试、修改保留、旧修订拒绝、删除不复活和退出。**验收结束会销毁临时环境，不用于留存文件。**

### 可选：真实 Tenon 双模块验收

在完成上面的基础验收后，按[Tenon 接入指南](docs/development/tenon.md)准备指定修订的本机 Tenon，执行：

```sh
uv run --locked python -m tests.integration.tenon --tenon /path/to/tenon-host/target/debug/tenon
```

这次 HTTP 由 Tenon 启动的 Core 提供，[合成处理器](tests/fixtures/sample/main.py)是独立进程，只依赖 Python 标准库，不加载任何 SDK。验收包括动态服务授权、用户停用、反向读取、进程崩溃、迟到结果丢弃和宿主重启。独立 HTTP 服务可入队，不会在进程内执行任务。

### 真实应用网关

按[应用联调指南](docs/development/apps.md)使用含部署补充依赖的 Tenon，在仓库根执行：

```sh
uv run --locked python -m tests.integration.app --tenon /path/to/tenon-host/target/debug/tenon
```

使用[合成 App](tests/fixtures/app/probe.py)和临时变体验证页面映射及 HTTP 调用入口。验收还在不重新装配 Core 的情况下增加了随机服务名和同名提供者。只验证合成场景；正式客户端、外部模型与后台任务不在本阶段。独立 `main.py` 仍可管理目录和策略，但没有 Tenon 时不能转发应用业务。见[应用接口](API-Standard.md#功能模块与应用)。

### 短录音转写与解码验证

[转写模块](https://github.com/Echo-As-Record/ear-speech/blob/9bace52aa32a17dc729ced6beaedc16cb8495cb2/README.md)需独立安装、服务授权和用户启用。它从原件受控读取并解码，限 1–60 秒、最多两窗，产生 `inferred` 记录。真实 AAC/WAV 解码和使用测试替身的[宿主联调](https://github.com/Echo-As-Record/ear-speech/blob/9bace52aa32a17dc729ced6beaedc16cb8495cb2/docs/testing.md)由声音仓库维护。Core 本身不安装 FFmpeg，也不下载模块源码。

## 本地运行

先复制[示例配置](deploy/config.example.toml)，只允许当前用户读取。默认监听 `127.0.0.1:8001`。

```sh
umask 077
cp -n deploy/config.example.toml config.toml
```

仅看接口文档时，不配置 `[storage]`，直接运行下方启动命令。此时 `/info` 返回 `mock`、共享占位 ID 和协议版本；保留完整 OpenAPI，业务请求在读取请求体前返回 `503 storage-not-configured`，不模拟成功。

### 启用真实账号和存储

1. 准备**独立、空的 PostgreSQL 数据库**和只用于该库的非超级用户，须能在当前 schema 建表。已用 PostgreSQL 17 验证。使用 UTF-8，启用 `fsync` 和 `full_page_writes`，不要使用临时盘。举例：在新建的开发集群中由数据库管理员执行 `createuser --pwprompt ear`、`createdb --owner=ear ear`，再为运行 Ear 的系统用户配置权限为 `0600` 的 [libpq 密码文件](https://www.postgresql.org/docs/current/libpq-pgpass.html)。
2. 编辑 `config.toml`，取消示例中 `[storage]` 及其字段的注释。`dsn` 必须明确指定数据库名，例如 `dbname=ear user=ear host=127.0.0.1`。`directory` 是独占的空目录或尚不存在的目录，相对**配置文件所在目录**解析。父目录须存在，磁盘须支持普通文件、硬链接和目录 `fsync`。长期运行请使用仓库外的持久化目录，限制为运行用户可访问。不要把配置、数据库密码或原件提交到 Git。
3. 首次安装时，可在交互式终端用一条命令先初始化存储，再创建首位管理员。完成后程序退出，不启动 HTTP 服务。指定 `--init-admin` 时先检查交互终端，非交互运行不会先行初始化。

```sh
uv run --locked --no-dev python main.py --init --init-admin
```

也可以分步执行：只初始化存储用 `--init`，在已初始化的实例上创建首位管理员用 `--init-admin`。两步分别提交。若已显示“实例已初始化”但管理员创建失败，请使用同一份配置，仅重试第二步，不要再加 `--init`：

```sh
uv run --locked --no-dev python main.py --init-admin
```

普通注册不会自动授予管理员权限。公开注册默认关闭。若要验证客户端注册，将现有 `[auth]` 下的 `registration_enabled` 设为 `true`，用完后改回 `false` 并重启。

### 处理器使用与升级注意事项

[P1 登记指南](docs/development/processor-registration.md)给出包清单、离线登记和升级步骤。未声明执行协议的处理器只登记和排队；[通用异步执行](docs/development/task-context.md)需要单独装配、登记和授权，不能复用原静态包的启用许可。升级扩大输入范围时，[新增部分须用户明确确认](API-Standard.md#处理器声明与输入确认)。

处理器可选[1.1 分块暂存与发布](docs/development/task-context.md#分块暂存与发布)。候选只在当前尝试有效，全部成功后才可查询；重启不续算。存储仍为 v4，原 1.0 处理器不需要切换。

`uv run --locked python tenon_packages.py ./packages` 只生成 Core。原开发树联合装配参数 `--speech` 和 `--speech-resident` 已移除，请改用声音仓库的 `build_package.py build` 和可选 `--resident`；既有安装不因分仓重新登记。声音模块 0.3.0 先[独立装配与自检](https://github.com/Echo-As-Record/ear-speech/blob/9bace52aa32a17dc729ced6beaedc16cb8495cb2/README.md#独立装配与审批)，再由管理员按[整包指纹](docs/development/task-context.md#整包证明)登记、授权。0.2.0 的已登记成品不自动切换；0.1.0 和 0.2.0 的升级步骤不同，见[显式切换](docs/development/task-context.md#内置处理器切换)。没有处理器时，原始数据和基础记录仍可正常保存和查询。

从 `GET /api/dev0-1/modules` 发现处理器，按[任务契约](API-Standard.md#处理任务)用安装 ID 设置开关、用模块名提交任务。启用只影响后续首次上传的匹配原件。处理任务需要[真实宿主](docs/development/tenon.md)及相应服务绑定；只启动 HTTP 时任务保持排队。

**对话处理器和个人日报已退役。** 升级前在旧环境停止收件，处理完在途和排队任务、备份相应私有数据并核对宿主启停、许可和补充依赖。新版不再展示、调用、重新登记这两个旧身份，也不自动修改其队列、授权或私有文件。原件和记录仍可查询，历史任务按 `processing_id` 核对。移除产品代码不等于卸载现有实例中的包，也不会让旧模块的数据自动转给声音处理器。见[退役边界](docs/DECISIONS.md#d029-移除内置示例保留通用接入)。

### 已有重写库的显式升级

**只适用于本重写分支的存储版本 1、2 或 3 → 4，不适用于重写前的旧系统。** HTTP 仍为 `dev0-1`。新库 `--init` 直接建成版本 4。普通启动拒绝版本不符的库，不自动写入或回填。

1. 停止所有读写进程，确认目标实例和绑定目录。成套备份数据库与原件目录，先在隔离副本验证可恢复性、磁盘空间与升级用时。此命令需要建表、锁表权限；大库应为单次事务和 WAL 预留空间。
2. 确认已获运维授权后，使用该实例的同一配置，单独运行 `uv run --locked --no-dev python main.py --config /绝对路径/config.toml --upgrade-storage`。不与初始化参数合用。命令核对目录标记，从既有元数据生成基础记录，不读取、修改或验证原件字节。只在首次从版本 1 升级时回填，此后重复执行不会复活已删除的记录。版本 2 升级补任务表；版本 1–3 均新增安装、账号策略和已用交付证明摘要表，不创建示例安装，不覆盖原处理设置或已有任务。所有升级均不自动启用处理器或扫描既有原件进行处理。
3. 核对实例 ID、旧账号、原始数据、基础记录和下载后再恢复访问。锁冲突或操作报错时先停写并核对目标库、目录及实际版本，不要重新初始化。记录、任务和应用建表、必要的回填和版本更新在同一事务；若确认提交前失败可修正后重试，提交结果未知时也可停服后原样重跑。没有就地降级；回退需恢复升级前成套备份和匹配程序，若已有新写入须先保全并单独处理，不能直接覆盖。

### 启动或重启

```sh
uv run --locked --no-dev python main.py
```

上述三个命令均可加 `--config /绝对路径/config.toml`。按 `Ctrl+C` 停止。重启只执行启动命令，不重新初始化。连接失败、实例版本错误、数据库与原件目录的标记不匹配时拒绝启动，不降级为 Mock。直接运行 `uvicorn main:app` 不读取实例配置，只会得到文档模式。

## 验证服务

- [健康检查](http://127.0.0.1:8001/health/live) 应返回 `200 {"status":"ok"}`。它只证明 HTTP 进程存活，不检查数据库、剩余空间或原件完整性。
- [服务信息](http://127.0.0.1:8001/info) 应显示预期的 `instance_id` 和 `mode`。真实业务仅在 `normal` 模式可用。通过 [Swagger UI](http://127.0.0.1:8001/docs) 或 [OpenAPI](http://127.0.0.1:8001/openapi.json) 查看完整契约。跨端映射见 [API 规范](API-Standard.md#原始数据上传)。
- 跨设备访问必须使用受信 HTTPS 入口；不要在公共明文 HTTP 上传凭据、令牌或个人文件。正式使用前还需评审访问控制、备份、容量和恢复。当前不信任代理转发头。注册和登录只限制密码处理并发，不按来源限制请求频率；公网部署前应另行评估防止持续尝试登录和滥用注册的措施。

## 持久化和故障处理

- PostgreSQL 保存实例身份、用户、会话摘要、采集字段、记录、记录格式、任务和应用目录授权。App 私有数据库另由模块持久化，备份还需包括对应 Tenon 状态和私有目录。原件目录下的 `.ear-instance` 将目录绑定到实例。不要在线切换挂载、重置用户编号、单独替换数据库或改动原件。迁移或恢复时应停写并成套备份、恢复两者，先在隔离环境核验，再恢复访问。
- [上传实现](src/ear_core/raw_data/storage.py)先独立计算大小和 SHA-256，同步临时文件，再在数据库事务中按账号和 ID 争取唯一记录。首次写入时在同一事务中创建基础记录。以硬链接发布原件且不覆盖，目录同步后才提交事务、返回回执。失败后可能留下未关联文件，但不会因为已有同名文件而直接承认成功。已有记录重试时重新校验原件。持久化不等于独立备份。
- 若首次初始化中断，目录标记可能先于数据库提交落盘。先保全现场、核对目录和数据库是否已绑定；不得仅因启动失败就删除标记、清空目录或强制初始化。
- 文件默认上限 512 MiB；大文件会先暂存到系统临时目录，再复制到原件盘。为并发请求在两处预留空间。数据库不可用、磁盘满或校验失败时，客户端保留本地副本。若原件缺失、损坏或目录错配，应先停写、保全现场并核对备份，不自动覆盖或批量清理。异常中断可能留下 `.incoming-` 前缀临时文件或未提交的原件，当前无自动回收任务。

## 参与开发

参阅[贡献指南](CONTRIBUTING.md)、[设计决策](docs/DECISIONS.md)和[待办事项](docs/TODO.md)。
