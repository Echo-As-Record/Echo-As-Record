# Eupho Server

Eupho（Euphonium）用于采集、保存和查看录音等个人原始数据。本仓库提供 Desktop 和 Phone 共用的服务端 API。

**Core 0.17.0 只通过 Tenon 运行。** 默认 HTTP `dev0-3`，独立 Eupho 存储 v3。即使不安装其他功能包也需要 Tenon；不需另装 PostgreSQL、Python 或 uv。先看[本地运行](#本地运行)，已有实例先看[备份、重建与回退](#备份重建与回退)。连接前核对 `/info`，源码版本不代表已部署版本。

**应用切换至 `eupho.app` 3.0。** Core 通过 Tenon Pipe 接收并校验 Web 前端归档，不再接入 2.0 声明式页面。处理器使用 [2.0 和任务回调 4.1](docs/development/live-tasks.md#切换和验证)，可报告部分成功；兼容要求 4.0 的处理器。先在隔离环境验证配套宿主、Core、应用及客户端；Desktop 和 Phone 的 WebView 尚未完成真机验收。此次协议变化本身不要求重建或切换实例。

`[server]` 的 `legacy_data_api` 默认关闭。经批准临时设置为 `true` 并重启后，`dev0-1` 只提供账号与会话、原始数据和记录；`dev0-2` 在此基础上再提供三个处理任务操作。两个旧前缀均无模块目录、授权、个人设置、应用接口或实例管理。见[兼容范围](API-Standard.md#旧客户端临时数据通道)和[过渡与退出条件](docs/development/dev0-2.md#旧客户端过渡)。

Core 提供注册、登录、会话、原始数据上传与下载、列表和详情，以及[记录查询、修改和删除](API-Standard.md#记录)。首次收件创建一条可独立编辑或删除的基础记录。新库不预装功能模块；没有在线处理器时仍可保存原件和基础记录。不含旧 Ear 库迁移、原始数据删除、模型权重或客户端界面。

Tenon 可直接从本仓库根目录或 Git 安装 [Core 源码包](docs/development/tenon.md#源码安装与更新)。启动器自带两种 Linux 架构的 uv，首次启动可能需要联网。安装不会初始化数据库，也不自动更新、启用或授权。

想为 Eupho 增加功能？从[模块作者指南](docs/developer/README.md)开始。用[空白应用](https://github.com/eupho-project/eupho-package-template/tree/f8b65c38f4e530fb156626bc14a00a37c8c62521)验证启动，用 [Eupho Records](https://github.com/eupho-project/eupho-records/tree/4337995c2a36fc5beda624fff8da92ab522969a9)了解如何获准后只读本人记录。入门练习不需要启动本服务。

## 仓库导航

| 需要做什么 | 从这里开始 |
|---|---|
| 启动服务或检查数据 | [本地运行](#本地运行) · [持久化和故障处理](#持久化和故障处理) · [示例配置](deploy/config.example.toml) |
| 对接客户端 | [HTTP 规范](API-Standard.md) · [版本迁移、在线功能与两端验收](docs/development/dev0-2.md) |
| 核对 WebView 接入范围 | [应用协议](docs/development/apps.md) · [跨端评审与待验项目](docs/proposals/webview.md) |
| 接入模块 | [Tenon 操作指南](docs/development/tenon.md) · [标准服务](docs/development/role-services.md) · [处理任务](docs/development/live-tasks.md) · [应用网关](docs/development/apps.md) |
| 开发功能包 | [模块作者指南](docs/developer/README.md) · [入门练习](docs/developer/getting-started.md) · [处理器](docs/developer/processor.md) · [开发应用](docs/developer/app.md) · [检查源码包](docs/developer/testing.md) |
| 贡献代码 | [Core](src/eupho_core/) · [清单](package.toml) · [本地检查和 CI](CONTRIBUTING.md#提交前验收) · [术语](docs/glossary.md) |

## 先跑一次完整验收

使用非 root 的 Linux 账号，在仓库根目录准备 [uv](https://docs.astral.sh/uv/getting-started/installation/) 和 Python 3.14.8。测试复用 Core 的 PostgreSQL 17 下载和校验流程，不需要 Docker 或系统数据库。请确保 `/var/tmp` 可执行程序且有足够空间；没有预备的下载材料时需要联网。

```sh
uv run --locked python -m tests.integration.server
```

[数据库验收](tests/integration/server.py)用合成材料运行全套 `unittest`。它创建临时集群，只监听私有 Unix Socket，不连接已有实例。每个用例独立建库、用完即回收，验收结束后停止集群并清理临时目录。另需运行[原生安装验收](tests/integration/native.py)，使用真实宿主和模块自己的 PostgreSQL，验证首次启动、管理员设置、合成 WAV 上传、记录编辑、异常退出、卸载重装后身份与数据恢复。临时环境会销毁，不用于留存文件。

### 真实 Tenon 验收

按[复现说明](docs/development/tenon.md#复现)准备固定修订的宿主并设置 `TENON`。以下处理器和应用联调均从受信的仓库根直接安装 Core 并[预热](docs/development/tenon.md#首次启动与预热)，首次可能需要联网。在仓库根执行：

```sh
uv run --locked python -m tests.integration.native --tenon "${TENON:?请指定宿主二进制绝对路径}"
uv run --locked python -m tests.integration.tenon --tenon "${TENON:?请指定宿主二进制绝对路径}"
```

HTTP 由宿主中的 Core 提供。[无 SDK 合成处理器](tests/fixtures/sample/main.py)验证动态服务许可、用户确认、反向读取、成功零条、打回、进程中断、迟到提交和重启。源码安装检查和六项宿主联调见[Tenon 操作指南](docs/development/tenon.md)。

### 真实应用网关

```sh
uv run --locked python -m tests.integration.app --tenon "${TENON:?请指定宿主二进制绝对路径}"
```

使用[合成 App](tests/fixtures/app/probe.py)验证在线准入、ZIP 下载、JSON 与二进制[网关调用](docs/development/apps.md)、账号隔离和换绑。普通应用无需反向依赖；读取本人记录的受保护调用另行授权。另可运行[空模板联调](docs/development/tenon.md#模块作者验收)。这些检查不执行客户端 WebView，不能证明页面已就绪。

### 短录音转写与解码验证

[声音处理器](https://github.com/eupho-project/eupho-audio/tree/dev)独立构建、自检、安装和测试。选择符合[现行处理器协议](docs/development/live-tasks.md#处理器协议与回调)的修订，按其说明准备解码环境和识别器，再授予[双向服务许可](docs/development/tenon.md#装配和授权示例)及账号输入权限。Core 不安装 FFmpeg 或下载模型。合成输入和测试替身不验证真人识别质量。

## 本地运行

使用非 root 的 Linux 账号和独立、稳定、可写的短绝对路径 `$ROOT`（例如 `/opt/tenon/runtime`，预先由管理员分配）。用[配套宿主](docs/development/tenon.md#复现)按[源码安装与更新](docs/development/tenon.md#源码安装与更新)完成 `inspect` 与绑定指纹的 `install`，不要在运行根内检出源码。模块程序由 Tenon 管理；首次启动可能联网，网络受限时先[预热](docs/development/tenon.md#首次启动与预热)。

### 启用真实账号和存储

1. 确认首次使用的 `$ROOT/data/eupho.core.main` 为空且挂载正确，复用已有数据时不要初始化。宿主提供绝对路径，不接受 `config_path`、外部 DSN 或原件路径。PostgreSQL 仅在私有的运行目录下提供 Unix Socket，不监听 TCP。运行根应足够短，使套接字完整路径少于 108 字节，不含逗号或双引号。
2. 以运行账号创建权限 `0600` 的 `$ROOT/config/eupho.core.main.toml`，见[示例配置](deploy/config.example.toml)。`[server]` 只绑定 `127.0.0.1`，默认端口 `8001`。首次启动必须在 `[initial_admin]` 填写 `username` 与唯一强密码 `password`，遵守注册字段约束；缺失或非法不会创建集群。不要在命令行传密码，不把配置提交、粘贴到工单或输出到日志。Tenon 同 UID 的模块不是安全沙箱，只安装受信包。
3. 首次启用 `tenon --root "$ROOT" enable eupho.core.main`，再按下文[启动](#启动或重启)。Core 仅对完全空的数据根执行初始化，在同一事务中写入首位管理员的 Argon2id 哈希和完成标志。首次就绪后从静态配置移除整个 `[initial_admin]` 段。已有实例忽略此段，不能借它恢复账号或重置密码。
4. 注册默认关闭。管理员登录后使用 `GET` / `PUT /api/dev0-3/admin/settings` 查看或替换注册开关、会话天数和上传字节上限；修改无需重启，不追溯已签发的会话或在途上传。参阅 [HTTP 契约](API-Standard.md)。监听和旧版通道属于静态配置，修改后重启模块。

### 在线模块与本人授权

Core 只使用获准的[标准服务](docs/development/role-services.md)，安装包和宿主服务许可不能代替[本人授权](docs/development/dev0-2.md#操作与并发)。只为首次收件时在线、声明匹配且本人已确认范围内的处理器建任务；重传、授权、复联和升级不补算。处理本实例已保存的原件需[显式重处理](API-Standard.md#处理任务)。撤权会取消排队项，已领取的任务仍可完成并发布记录。应用则在[交付前和每次受保护调用时](docs/development/apps.md)分别核验权限。

**个人设置独立于授权。** 对在线目录中标记 `has_settings` 的模块，用户可在启用或授权前调整自己的业务偏好。保存不自动启用模块，不修改权限，也不触发重算。处理器在领取、App 在每次业务调用时取得设置快照。个人设置不能保存凭据或代替部署配置。

### 备份、重建与回退

Core 在私有 PostgreSQL 17 集群启动后校验数据库与原件身份，已绑定的独立 Eupho 存储 v2 在受管启动时事务升级到 v3；已有管理员的 v1 先补齐 v2 设置，再在同一事务升至 v3。v1 的新增实例设置从默认值开始，旧外部配置不自动导入。升级要独占并校验任务表，需预留维护时间，先停旧写者并备份。原有成功历史不回填。**这不搬运外部数据库，也不支持旧 Ear v1–v7、跨 PostgreSQL 大版本或原地降级。** 不能直接对旧外部部署替换程序：空模块目录会被当成新实例。存储升级失败应先检查备份和版本；程序回退不等于数据回退。见 [D041](docs/DECISIONS.md#d041-core-作为普通-tenon-模块交付) 和 [D044](docs/DECISIONS.md#d044-部分成功只属于处理历史)。

1. **先核对和备份。** 在获准的维护窗口暂停客户端自动上传与其他写入，核对旧实例 ID、数据库、原件目录、宿主运行根和在途任务。待任务妥善收尾后停止写者并防止自动拉起。同一停写点成套备份数据库、含隐藏标记的原件目录、宿主与模块私有数据、配置、凭据和匹配的程序与运行环境。保留旧环境和独立备份。
2. **隔离试还原。** 用匹配的程序恢复整套副本，核对实例身份、账号、原件数量与摘要、记录、格式、任务、回执、授权和应用私有数据。备份不完整、无法恢复或对账不符时停止。不要让副本接收线上流量。
3. **先演练，再单独批准。** 在隔离测试实例用合成数据完成[两端验收](docs/development/dev0-2.md#desktop-与-phone-验收门槛)，尤其验证同址换实例时会暂停旧请求并保留本地副本。正式重建和切换须另获明确批准；代码合并、软件包更新或演练通过均不代表获准。
4. **另建实例。** 使用新配置、空的模块数据目录和隔离的宿主运行根，按[首次安装](#启用真实账号和存储)初始化。核对新 `instance_id` 与旧值不同，重新建立账号、服务许可和本人授权。两端按[新实例核对步骤](docs/development/dev0-2.md#切换到新实例)确认归属后再开放访问。不得复制旧会话、授权、私有分区或自动重放旧上传。
5. **异常时停写。** 保全新实例及新增写入，按批准的回退方案切回保留的旧环境，必要时用同一备份点成套恢复。重新核对实例、数据和客户端绑定后再恢复访问。不要混用两套库、目录或程序；回退不会自动合并新增数据。切换成功也不清理旧环境或备份。

### 启动或重启

```sh
tenon --root "${ROOT:?}" run
```

在宿主管理终端查看 `status`，等 `eupho.core.main` 为 `Ready`。使用 `stop` 停止宿主。Core 先停止 HTTP，释放写者，再请求 PostgreSQL 快速关闭。数据库异常退出时 Core 失败退出，由 Tenon 按现有策略监管；异常强杀可能需要 WAL 恢复。若旧进程未退出或锁冲突，停下核查，禁止强制解锁、删除 PID 或另起写者。普通卸载 `tenon --root "$ROOT" uninstall eupho.core` 保留模块数据和配置，重新安装兼容版本后重新启用，不会再次创建管理员。

## 验证服务

- [健康检查](http://127.0.0.1:8001/health/live) 应返回 `200 {"status":"ok"}`。它只证明 HTTP 进程存活，不检查数据库、剩余空间或原件完整性。
- [服务信息](http://127.0.0.1:8001/info) 应显示预期的 `instance_id`、`mode` 和 `api_versions`，默认仅列 `dev0-3`；临时兼容通道开启时另列 `dev0-2` 和 `dev0-1`。真实业务仅在 `normal` 模式可用。通过 [Swagger UI](http://127.0.0.1:8001/docs) 或 [OpenAPI](http://127.0.0.1:8001/openapi.json) 查看完整契约。跨端映射见 [API 规范](API-Standard.md#原始数据上传)。
- 跨设备访问必须使用受信 HTTPS 入口；不要在公共明文 HTTP 上传凭据、令牌或个人文件。正式使用前还需评审访问控制、备份、容量和恢复。当前不信任代理转发头。注册和登录只限制密码处理并发，不按来源限制请求频率；公网部署前应另行评估防止持续尝试登录和滥用注册的措施。

## 持久化和故障处理

- `$ROOT/data/eupho.core.main/` 下的 `postgres/` 与 `originals/` 是一个备份单元；必须支持持久化、硬链接和目录 `fsync`。缓存和临时目录不是持久存储。系统管理员在启动前核对所有挂载，特别是空挂载点。完全空的数据根无法与首次安装区分；非空但不完整的目录会拒绝启动，不自动重建。
- PostgreSQL 保存实例身份、用户、会话摘要、采集字段、记录、记录格式、任务、角色、账号授权及个人业务设置。App 私有数据库另由模块持久化。[实例表](src/eupho_core/sql/schema.sql) `eupho_instance` 保存存储版本和实例 ID；原件目录下的 `.eupho-instance` 必须与该 ID 一致。不要在线切换挂载、重置用户编号、单独替换数据库或改动原件。恢复时按[成套备份步骤](#备份重建与回退)核对。
- [上传实现](src/eupho_core/raw_data/storage.py)先独立计算大小和 SHA-256，同步临时文件，再在数据库事务中按账号和 ID 争取唯一记录。首次写入时在同一事务中创建基础记录。以硬链接发布原件且不覆盖，目录同步后才提交事务、返回回执。失败后可能留下未关联文件，但不会因为已有同名文件而直接承认成功。已有记录重试时重新校验原件。持久化不等于独立备份。
- 若首次初始化中断，目录标记可能先于数据库提交落盘。先保全现场、核对目录和数据库是否已绑定；不得仅因启动失败就删除标记、清空目录或强制初始化。
- 文件默认上限 512 MiB；大文件会先暂存到系统临时目录，再复制到原件盘。为并发请求在两处预留空间。数据库不可用、磁盘满或校验失败时，客户端保留本地副本。若原件缺失、损坏或目录错配，应先停写、保全现场并核对备份，不自动覆盖或批量清理。异常中断可能留下 `.incoming-` 前缀临时文件或未提交的原件，当前无自动回收任务。

## 参与开发

参阅[贡献指南](CONTRIBUTING.md)、[设计决策](docs/DECISIONS.md)和[待办事项](docs/TODO.md)。
