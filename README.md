# Eupho Server

Eupho（Euphonium）用于采集、保存和查看录音等个人原始数据。本仓库提供 Desktop 和 Phone 共用的服务端 API。

**当前源码：Core 0.12.0，HTTP `dev0-2`，PostgreSQL 存储 v7。** [处理器](docs/development/live-tasks.md#切换和验证)改为直接交接、固定执行期限和逐条提交候选。账号撤权只阻止新尝试，已领取的任务仍可产生记录。支持[模块个人设置](API-Standard.md#模块个人设置)和[只读日期列表](docs/development/apps.md#只读日期列表)。旧模块须[配套切换服务名](docs/development/role-services.md#从-ear-切换到-eupho)，已有 v6 库也须显式升级。源码版本不代表已部署版本，连接前先核对 `/info`。

默认不提供旧接口。仅为过渡期旧客户端，可在 `[server]` 临时设置 `legacy_data_api = true` 并重启，限[账号、原始数据和记录](API-Standard.md#旧客户端临时数据通道)，不恢复旧应用、授权或任务接口。两端完成适配后移除开关并重启。旧库先读[升级和回退手册](#已有重写库的显式升级)。

Core 提供注册、登录、会话、原始数据上传与下载、列表和详情，以及[记录查询、修改和删除](API-Standard.md#记录)。首次收件创建一条可独立编辑或删除的基础记录。新库不预装功能模块；没有在线处理器时仍可保存原件和基础记录。不含重写前的数据迁移、原始数据删除、模型权重或客户端界面。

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
3. 首次安装在交互式终端执行以下命令。它先初始化 v7 存储，再创建首位管理员，完成后退出。指定 `--init-admin` 时先检查交互终端，非交互运行不会先行初始化。

```sh
uv run --locked --no-dev python main.py --init --init-admin
```

也可分步执行 `--init` 和 `--init-admin`，两步分别提交。若已显示“实例已初始化”但管理员创建失败，核对账号后，用同一配置**只重试第二步**：

```sh
uv run --locked --no-dev python main.py --init-admin
```

普通注册不会自动授予管理员权限。公开注册默认关闭。若要验证客户端注册，将 `[auth]` 下的 `registration_enabled` 设为 `true`，用完改回 `false` 并重启。

### 处理器使用与升级注意事项

[独立 HTTP](#启动或重启)与 [Tenon 下的 Core](docs/development/tenon.md)是同一实例的两种**互斥**运行方式。独立运行时在线目录为空，可读本人历史、查询并撤销保留授权；不执行应用调用，也不为离线处理器排队。需要功能模块时停止独立进程，改由 Tenon 启动 Core。

Core 只使用获准的[标准服务](docs/development/role-services.md)，安装包和宿主服务许可不能代替[本人授权](docs/development/dev0-2.md#操作与并发)。只为首次收件时在线、声明匹配且本人已确认范围内的处理器建任务；重传、授权、复联和升级不补算。旧原件需[显式重处理](API-Standard.md#处理任务)。

**个人设置独立于授权。** 对在线目录中标记 `has_settings` 的模块，用户可在启用或授权前调整自己的业务偏好。保存不自动启用模块，不修改权限，也不触发重算。处理器在领取、App 在每次业务调用时取得设置快照。个人设置不能保存凭据或代替部署配置。

**从 Ear 切换**：先在隔离副本验证新 Core 和配套模块。保留原数据库连接和原件目录，不要照抄新安装示例创建空库。按下节停服升级；[旧身份停用、设置和历史保留](docs/development/dev0-2.md#旧状态迁入)。旧客户端临时数据通道不转换模块协议。

**对话处理器和个人日报已退役。** 保留历史，禁止重新准入或跨角色接管，不向其他模块转移其数据。代码切换不会替管理员卸载包或清理私有文件。见[退役边界](docs/DECISIONS.md#d029-移除内置示例保留通用接入)。

### 已有重写库的显式升级

**只支持重写库 v1–v6 → v7。普通启动不升级，升级命令不启动服务。** 以下步骤先在独立副本演练。正式切换还须完成[两端验收](docs/development/dev0-2.md#desktop-与-phone-验收门槛)并另获授权。**备份不完整或未验证可恢复时，禁止切换。**

1. **冻结写入。** 暂停客户端自动上传和新请求，核对 `/info` 的实例 ID、数据库版本、原件目录 `.ear-instance` 和模块私有目录。v3–v6 在旧环境查清排队及运行任务；让它们正常结束，或经授权使用旧版停用流程明确取消并复查。无法处置的退役队列也必须先停下核查，不删行、不改状态绕过检查。随后停止所有 Core、模块、宿主及其他读写进程，禁止自动拉起。
2. **成套备份并试还原。** 同一停写点保存整个数据库、含隐藏标记的原件目录、Tenon 运行根与模块私有数据、配置和凭据、匹配的程序包、版本及解释器环境。记录实例 ID、账号、原件、记录、格式、任务、回执和授权基线，逐项核对隔离还原结果。确认有足够磁盘及 WAL 空间，升级账号可锁表、改表、建 schema 和移动旧表。
3. **单次执行。** `EUPHO_CONFIG` 指向已核实的目标配置绝对路径。不要和初始化参数合用。下方只读查询适用于有任务表的 v3–v6，须在已核实的目标库中执行，结果应为空。

```sql
SELECT status, count(*) FROM processing_tasks
WHERE status IN ('queued', 'running') GROUP BY status;
```

```sh
uv run --locked --no-dev python main.py --config "${EUPHO_CONFIG:?请指定已核实的绝对配置路径}" --upgrade-storage
```

4. **复核再开放。** [升级事务](src/eupho_core/database.py)核对写者锁、目录标记和版本，相关表用 `ACCESS EXCLUSIVE NOWAIT`；冲突、在途任务或不一致会中止。按[旧状态迁入](docs/development/dev0-2.md#旧状态迁入)核对原实例、会话、原件下载和摘要、历史记录与格式、批次与回执、授权及 App 私有分区。升级命令**不校验原件字节**。用匹配的新包和隔离运行根验证服务许可、目录与撤权后，再按批准的计划恢复访问。
5. **失败与回退。** 保持停写，核对目标、实际版本和提交结果，禁止重新初始化。确认事务已回滚后可修正原因重试；已是 v7 时重复升级不重放迁移。没有原地降级。需要回退时先保全切换后的状态和新增写入，停止新写者，按同一备份点恢复数据库、原件、私有数据、配置、宿主和匹配程序，核对身份及数据后再开放。[v4 源码基线](https://github.com/eupho-project/eupho-server/tree/02e46ff4c708526bbb09ddd37877677ff6400f40)和[旧 App 协议基线](https://github.com/eupho-project/eupho-server/tree/549363f1e9417bdc82574e81098bfef4cb159bf1)只供定位。不能只换代码、只切表或让旧版程序连接 v7。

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

- PostgreSQL 保存实例身份、用户、会话摘要、采集字段、记录、记录格式、任务、角色、账号授权及个人业务设置。App 私有数据库另由模块持久化。原件目录下的 `.ear-instance` 将目录绑定到实例。不要在线切换挂载、重置用户编号、单独替换数据库或改动原件。迁移和恢复按[成套备份步骤](#已有重写库的显式升级)执行。
- [上传实现](src/eupho_core/raw_data/storage.py)先独立计算大小和 SHA-256，同步临时文件，再在数据库事务中按账号和 ID 争取唯一记录。首次写入时在同一事务中创建基础记录。以硬链接发布原件且不覆盖，目录同步后才提交事务、返回回执。失败后可能留下未关联文件，但不会因为已有同名文件而直接承认成功。已有记录重试时重新校验原件。持久化不等于独立备份。
- 若首次初始化中断，目录标记可能先于数据库提交落盘。先保全现场、核对目录和数据库是否已绑定；不得仅因启动失败就删除标记、清空目录或强制初始化。
- 文件默认上限 512 MiB；大文件会先暂存到系统临时目录，再复制到原件盘。为并发请求在两处预留空间。数据库不可用、磁盘满或校验失败时，客户端保留本地副本。若原件缺失、损坏或目录错配，应先停写、保全现场并核对备份，不自动覆盖或批量清理。异常中断可能留下 `.incoming-` 前缀临时文件或未提交的原件，当前无自动回收任务。

## 参与开发

参阅[贡献指南](CONTRIBUTING.md)、[设计决策](docs/DECISIONS.md)和[待办事项](docs/TODO.md)。
