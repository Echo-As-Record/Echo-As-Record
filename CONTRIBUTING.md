# Eupho Server 贡献指南

协作、分支和 PR 审核遵循[三端通用开发规范](Eupho-Engineering-Standard.md)。开始前先核对[架构简化原则](Eupho-Engineering-Standard.md#架构简化原则)：能在现有职责边界内完成的操作，不另建一套身份、状态或调用链。以下命令从仓库根执行。

## 文档维护

按[文档与架构决策](Eupho-Engineering-Standard.md#文档与架构决策)在同一 PR 更新原位置、移除失效内容并检查链接，不为每次变更新建说明。[文档检查](tools/check_docs.py)也会检查 `docs/` 下的 Markdown 能否从首页沿站内链接找到；仅有相互链接的孤立文档组不能通过。按读者的问题选择维护位置：

| 问题 | 维护位置 |
|---|---|
| 怎样运行、备份、重建和回退？ | [README](README.md)；包的安装和宿主检查见 [Tenon 指南](docs/development/tenon.md) |
| 客户端可以依赖什么？ | [公开 HTTP 契约](API-Standard.md)；[WebView 评审稿](docs/proposals/webview.md)区分协议目标与端上待验行为，[跨端验收](docs/development/dev0-2.md)说明版本过渡和检查点 |
| 模块作者实现什么？ | [公开指南](docs/developer/README.md)维护可运行教程，用普通 GFM 和相对链接，不依赖站点指令；[标准服务](docs/development/role-services.md)说明发现与准入；[应用](docs/development/apps.md)和[任务](docs/development/live-tasks.md)分别定义模块协议 |
| 概念、职责和历史取舍是什么？ | [术语](docs/glossary.md)、[处理器设计](docs/design/processors.md)、[永久编号决策](docs/DECISIONS.md)。旧流程用固定提交链接，不与当前命令并列 |
| 哪些事项明确推迟？ | [待办](docs/TODO.md)写明处理时机和验收条件；完成后移除。普通开发过程和验收结果留在 PR |

## 目录和交付边界

- 正式运行只有 [Tenon 入口](src/eupho_core/tenon.py)。[HTTP 构造器](src/eupho_core/server.py)可在单元测试中独立导入；无库的 `app` 仅供契约测试，不是部署入口。
- [Core](src/eupho_core/) 的 `raw_data`、`records`、`processing`、`modules`、`gateway`、`http` 是 Python 子包，不是独立服务。Tenon 管理包和进程，Core 通过[标准服务](docs/development/role-services.md)发现处理器与 App、校验业务能力并管理账号授权。不要重新引入安装扫描、业务扩展表或交付证明 CLI。
- [根清单](package.toml)的 `[package].files` 是唯一交付白名单。`src/`（含 [SQL](src/eupho_core/sql/)）和 `vendor/` 递归交付，目录内新增文件不用逐个登记。移动文件时核对[交付范围和指纹](docs/development/tenon.md#源码安装与更新)、入口可执行位、测试和 CI。
- Core 使用 `tenon-module-sdk` 和 [Eupho 适配层](src/tenon_rpc.py)；第三方包按协议接入，不限定 SDK、语言和布局。[空模板](https://github.com/eupho-project/eupho-package-template/tree/f8b65c38f4e530fb156626bc14a00a37c8c62521)、[Eupho Records](https://github.com/eupho-project/eupho-records/tree/4337995c2a36fc5beda624fff8da92ab522969a9) 和[声音处理器](https://github.com/eupho-project/eupho-audio/tree/dev)独立构建、自检与验收。对比服务主版本并记录实际受审修订，不用分支名推定兼容性，也不把外仓实现或模型放回 Core。

## 开发环境

在开发检出执行 `uv sync --locked --python 3.14.8`。按 [README](README.md#本地运行)和[宿主验收](docs/development/tenon.md#复现)准备独立测试根。修改程序后重新检查与安装快照，不在只读程序目录直接改代码。

新增运行依赖用 `uv add 包名`，仅开发或测试需要的依赖用 `uv add --dev 包名`。依赖变更时一并提交 [pyproject.toml](pyproject.toml) 和 [uv.lock](uv.lock)。Tenon 的 Python SDK 从公开 Git 仓库的 `sdk/python` 子目录安装，不依赖 PyPI 同名包。首次同步需 Git 和仓库访问能力。更新时使用已合入的完整提交号，按[宿主与 SDK 联调说明](docs/development/tenon.md)一起复验。

## 查阅 API

三端共用的 HTTP 约定见 [Eupho API 设计规范](API-Standard.md)。查阅具体接口时，可以直接使用联调实例，无需在本机启动服务。以下以本地服务为例，联调时将基础地址替换为团队提供的地址：

- [Swagger UI](http://127.0.0.1:8001/docs)：填写参数并发送实际请求。
- [ReDoc](http://127.0.0.1:8001/redoc)：查阅接口说明、字段和响应示例。
- [OpenAPI JSON](http://127.0.0.1:8001/openapi.json)：供客户端工具读取或导入。

FastAPI 根据路由声明和数据模型生成 OpenAPI 定义。两个文档页面读取同一份定义，修改接口时直接更新源码中的声明和说明。**不将生成的 JSON 提交到服务端仓库。**

如需离线阅读、生成类型或对比接口，可将当前实例的定义下载到仓库外：

```sh
curl -fsS http://127.0.0.1:8001/openapi.json -o "$HOME/eupho-openapi-$(date +%Y%m%d-%H%M%S).json"
```

在线定义随部署更新，不能用 API 版本号代替精确快照。对比前保留各次下载的副本并注明来源版本。开发联调只用合成数据。实际联调请使用已独立初始化的 `normal` 实例。

## 编写接口

- 用 `tags` 分组、`summary` 命名，用 `description` 或函数文档字符串说明接口用途。
- 分组、标题、参数、响应和错误说明用中文；路径、字段名等程序标识符用英文。
- 用 Pydantic 模型声明 JSON 请求体和响应，例如 `HealthResponse` 或 `list[HealthResponse]`。仅写 `dict[str, str]` 无法说明具体字段。
- 通过返回类型或 `response_model` 声明正常响应；额外的 JSON 响应在 `responses` 中指定 `model`。文件、纯文本和无响应体的情况无需声明 JSON 模型。

[契约测试](tests/test_api_contract.py) 检查纳入 OpenAPI 的 FastAPI 路由声明。实际状态码和响应内容由各接口的测试验证，例如[健康检查](tests/test_health.py)和[服务信息](tests/test_info.py)。

## 按一次请求阅读代码

1. [服务入口](src/eupho_core/tenon.py)接收宿主配置和路径，[私有集群](src/eupho_core/cluster.py)负责生命周期。[数据库](src/eupho_core/database.py)按[基础表](src/eupho_core/sql/schema.sql)、[记录](src/eupho_core/sql/records.sql)、[处理任务](src/eupho_core/sql/processing.sql)、[模块授权](src/eupho_core/sql/apps.sql)、[个人设置](src/eupho_core/sql/settings.sql)、[实例动态设置](src/eupho_core/sql/admin_settings.sql)和[部分成功迁移](src/eupho_core/sql/partial_results.sql)初始化独立的 Eupho v3 存储。`eupho_instance` 与原件目录的 `.eupho-instance` 绑定同一实例 ID，内部命名锁使用 `eupho.*`。真实服务通过 `db.writer()` 持有实例会话锁，各业务连接复核身份和写入资格。不得并行启动另一个写者来接管队列。
2. [认证](src/eupho_core/auth.py)先看 `register` 和 `login`，再看 `_authenticate`、`_issue_session`、`current_user`。密码使用 Argon2id；服务端只保存随机令牌的 SHA-256 摘要。退出时按摘要删除，避免撤销同一设备后来签发的新令牌。
3. [请求入口](src/eupho_core/http/limits.py)限制流量，[原始数据路由](src/eupho_core/raw_data/api.py)先鉴权，再解析 multipart 和[采集字段](src/eupho_core/raw_data/models.py)。[持久化](src/eupho_core/raw_data/storage.py)的 `save` 负责校验、同 ID 竞争、落盘和事务提交；[查询](src/eupho_core/raw_data/query.py)限定账号、比较事件区间并校验游标。下载先校验原件，再用同一文件句柄发送。
4. [基础记录](src/eupho_core/records/base.py)只在首次收件时创建。[记录路由](src/eupho_core/records/api.py)接收当前账号，[读写层](src/eupho_core/records/storage.py)锁定指定记录后比较修订、更新或删除。原始数据和记录复用[事件时间查询](src/eupho_core/event_query.py)；游标作用域包含资源名，不能串用。
5. 遇到异常，沿[统一处理器](src/eupho_core/http/errors.py)的 `register_error_handlers` 回看公开响应。`problem_responses` 从同一份定义生成 OpenAPI 示例，`EuphoAPI` 修正 FastAPI 附加模型默认的 JSON 媒体类型。修改框架依赖后须重新核查错误来源、multipart 临时文件释放以及流式下载依赖的关闭时机。

## 记录格式

[记录模型](src/eupho_core/records/models.py)中的 `type` 是开放的业务分类，不运行时注册。`format` 是独立的、带版本的结构化记录格式，不根据原始数据同名字段推断。记录内容的编辑语义见[客户端契约](API-Standard.md#记录)。

结构限制、渲染规则与可提交的结果示例只在[处理器开发指南](docs/developer/processor.md#格式约束)维护。修改[格式校验和渲染](src/eupho_core/records/formats.py)或[准入事务](src/eupho_core/processing/capabilities.py)时，同步核对[格式注册与兼容性](docs/development/role-services.md#处理器描述)。

- [格式测试](tests/test_record_format.py)验证子集边界；[接口测试](tests/test_record_api.py)中的合成处理批次来自数据库夹具，不表示处理器运行时已接入。

## 处理器的调用边界

- **发现到收件**：从[实时目录](src/eupho_core/processing/discovery.py)和[调度器](src/eupho_core/processing/runtime.py)追到[首次收件](src/eupho_core/raw_data/storage.py)与[任务事务](src/eupho_core/processing/live_tasks.py)，核对[本人输入范围](src/eupho_core/processing/grants.py)。
- **领取到发布**：联读[任务上下文](src/eupho_core/processing/live_context.py)、[候选暂存](src/eupho_core/processing/staging.py)、[终态](src/eupho_core/processing/outcomes.py)和[发布事务](src/eupho_core/processing/worker.py)。按[任务契约](docs/development/live-tasks.md)验证迟到结果、撤权和整批回滚。
- **客户端请求**：从[授权](src/eupho_core/processing/consents.py)、[提交和详情](src/eupho_core/processing/live_api.py)、[历史列表](src/eupho_core/processing/history_query.py)对照[请求测试](tests/test_live_requests.py)及[分页测试](tests/test_processing_history.py)。
- **存储与授权**：只用隔离的合成环境。按[存储测试](tests/test_database.py)核对空库和空目录初始化、重启后实例 ID 不变及写者互斥。初始化须拒绝非空目标；仅受管启动可事务升级已绑定的 v1/v2；打开不受支持的旧库或标记不符的实例须失败，不改动原数据。另测[角色冲突与并发准入](tests/test_role_storage.py)、账号隔离、离线撤权和私有分区保留。

## 应用目录与路由

沿 `eupho.app` 3.0 的 [App 描述](src/eupho_core/modules/description.py)、[前端归档](src/eupho_core/modules/bundles.py)、[在线目录](src/eupho_core/modules/catalog.py)和[持久角色](src/eupho_core/role_storage.py)核对准入。再看[账号授权与分区](src/eupho_core/modules/access.py)、[下载及调用路由](src/eupho_core/modules/api.py)、[网关](src/eupho_core/gateway/calls.py)和[二进制交付](src/eupho_core/gateway/transfer.py)。验证无效归档不发布、空导出可启动但拒绝调用、错误或截断的二进制不按成功返回。

按 [D035](docs/DECISIONS.md#d035-应用调用直接交付受保护操作单独准入) 分别验证普通交付和受保护回调：交付前会话失效必须拒绝；交付后撤权不能让已准入的普通返回变成失败，也不能允许新的受保护读取。另测退出、换代、越权和非法输出。对照[路由装配](src/eupho_core/server.py)确认 `dev0-3` 和旧前缀的边界，不在旧前缀挂载模块或管理路由。处理器的授权边界是领取而非逐条输出，详见[直接交接](docs/DECISIONS.md#d036-处理器直接接收任务句柄和必要元数据)。

## 提交前验收

首次开发用 `uv sync --locked`，再在自己的克隆中执行 `uv run --locked pre-commit install`。多个工作树共用 Git 钩子，已有团队钩子时不要覆盖。可用 `uv run --locked pre-commit run --all-files` 独立验收。[钩子](.pre-commit-config.yaml)检查大文件、冲突标记、JSON/TOML/YAML、文件结尾、空白、锁定的 Ruff、[本地文档链接和 JSON 示例](tools/check_docs.py)及暂存区凭据。文档检查以 Git 已跟踪的文件为准，覆盖行内相对链接和 Markdown ATX 标题，不请求外网。首次初始化钩子需要网络及 Go 工具链。

[CI](.github/workflows/ci.yml) 在面向 `dev`、`main` 的 PR 及两个分支的推送上运行，不按路径跳过。`static` 跑钩子、整份检出的 Gitleaks 和静态检查；`database` 跑全套隔离数据库测试；`tenon` 在 x86_64 和 ARM64 上构建固定修订的宿主，验证源码安装与预热，再依次运行 `native`、`tenon`、`processor`、`app`、`capabilities`、`live_processor` [六项联调](docs/development/tenon.md#复现)。声音解码和识别协议由声音仓库验证。任何上游失败、取消或跳过都不能使 `check` 通过。不包含模型权重、真实音频、SSH 或发布步骤。分支规则和人工审核独立生效。

[CODEOWNERS](.github/CODEOWNERS) 是建议的交叉审阅范围，不等同于本人批准；PR 使用目标分支现有的责任人规则。不得用本地测试结论替代远端 `check` 或独立审核。分支合并和服务部署分开审批，合并不授权[重建或切换实例](README.md#备份重建与回退)。

1. 运行以下命令，确认 Ruff 代码检查、格式检查、Pyright 严格类型检查和自动化测试全部通过：

   ```sh
   uv run --locked ruff check .
   uv run --locked ruff format --check .
   uv run --locked pyright
   uv run --locked python -m unittest -v
   ```

   如需自动修复，依次执行 `uv run --locked ruff check --fix .` 和 `uv run --locked ruff format .`，复核改动后重新验收。

2. 涉及存储、会话或上传时，在 Linux 本机运行 `uv run --locked python -m tests.integration.server`。前面的 `unittest` 在没有测试数据库时会跳过集成用例，不算数据库验收。不要把 `EUPHO_TEST_SOCKET` 指向现有实例。[数据库验收](README.md#先跑一次完整验收)和 `capabilities` 复用 [Core 的 PostgreSQL 进程管理](src/eupho_core/cluster.py)，分别创建和清理临时集群。只用 `postgres` 引导和建库，业务连接使用无建库权限的 `eupho` 角色。可选的 `EUPHO_TEST_SEED` 仅指向受信下载缓存根（`postgresql/` 下的发行归档，宿主联调还需 `uv-cache/`），不复用集群或已展开的程序。[账号测试](tests/test_auth.py)、[原件测试](tests/test_raw_api.py)覆盖并发、冲突、故障和隔离。进程重启不等于断电或备份恢复演练。
3. 若涉及 Tenon，另按[宿主验收说明](docs/development/tenon.md#复现)验证源码安装并运行六项联调，复核独立进程、反向 RPC、停用及重启。基础 `tests.integration.server` 不运行这些验收。涉及应用时，区分合成探针、[受审模板联调与归档检查](docs/development/tenon.md#模块作者验收)和[客户端真机验收](docs/development/dev0-2.md#desktop-与-phone-验收门槛)，分别报告覆盖范围。
4. 如果修改了接口，按[跨端接口契约](Eupho-Engineering-Standard.md#跨端接口契约)核对自动生成的文档和实际行为。字段类型无法表达的规则（如超时后能否重试）写在接口说明中。
5. 按[提交与审核](Eupho-Engineering-Standard.md#提交与审核)整理 PR，附上本次验收结果。
