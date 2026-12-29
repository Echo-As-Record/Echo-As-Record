# Eupho Server 贡献指南

协作、分支和 PR 审核遵循[三端通用开发规范](engineering.md)。开始前先核对[架构简化原则](engineering.md#架构简化原则)：能在现有职责边界内完成的操作，不另建一套身份、状态或调用链。以下命令从仓库根执行。

## 文档维护

除根 README 外，所有 Markdown 都放在 `docs/` 下，使用普通 GFM、相对链接和首行一级标题。根 README 简述用途和启动方式，[认识 Eupho Core](guide/README.md)是文档首页。按读者的问题选择唯一维护位置：

| 谁在读 | 维护位置 |
|---|---|
| 部署者与用户 | [开始使用](guide/README.md)：概念、部署、管理、备份和排错 |
| 模块作者 | [模块开发](modules/README.md)：从示例动手、测试和交付 |
| 实现业务服务的人 | [模块协议](protocol/services.md)：服务、参数、权限和错误边界 |
| 客户端作者 | [HTTP API](api/README.md)：通用约定、资源语义和[版本兼容](api/compatibility.md) |
| Core 维护者 | [系统架构](architecture/overview.md)、[存储](architecture/storage.md)、[集成验证](verification.md)与本指南 |

[架构决策](decisions/README.md)保留永久编号。尚未确定的设计（如 [WebView 评审稿](proposals/webview.md)）标明状态；[开发计划](roadmap.md)只记明确推迟的事项和验收条件。日常变更留在 PR，不另建进度文档。

[文档检查](../tools/check_docs.py)会检查每篇文档能否从根 README 沿相对链接到达。增删或移动页面时同时核对跨仓库引用、[文档站收录清单](https://github.com/eupho-project/docs/blob/main/sources.toml)和导航顺序。站点按版本读取本仓库正文，不另写一套。

## 开发环境

在开发检出执行 `uv sync --locked --python 3.14.8`。按[安装指南](guide/install.md)和[宿主验收](verification.md#复现)准备独立测试根。修改程序后重新检查与安装快照，不在只读程序目录直接改代码。

新增运行依赖用 `uv add 包名`，仅开发或测试需要的依赖用 `uv add --dev 包名`。依赖变更时一并提交 [pyproject.toml](../pyproject.toml) 和 [uv.lock](../uv.lock)。Tenon 的 Python SDK 从公开 Git 仓库的 `sdk/python` 子目录安装，不依赖 PyPI 同名包。首次同步需 Git 和仓库访问能力。更新时使用已合入的完整提交号，按[宿主与 SDK 联调说明](verification.md#复现)一起复验。

## 软件包与依赖

[根清单](../package.toml)的 `[package].files` 是唯一交付白名单。`src/`（含 [SQL](../src/eupho_core/sql/)）和 `vendor/` 递归交付，目录内新增文件不用逐个登记。移动文件时核对[交付范围和指纹](guide/install.md#源码安装与更新)、入口可执行位、测试和 CI。

### 随包交付的 uv 0.13.6

随包分发 [Astral uv 0.13.6 官方发行物](https://github.com/astral-sh/uv/releases/tag/0.13.6) 的 Linux x86_64 与 aarch64 musl 归档，原样保留，不在安装或启动时下载 uv。仅提取对应架构的 `uv`，不执行 `uvx`。上游采用 [Apache-2.0](../vendor/LICENSE-APACHE) 或 [MIT](../vendor/LICENSE-MIT) 许可。许可证来自[对应源码](https://github.com/astral-sh/uv/tree/329bf9448afd9f9088d14a4d57fbc61eb454f117)。

更新时逐一从上游 Release 复核资产名称和 SHA-256（`*.archive.sha256`），再核对解压后程序（`*.binary.sha256`）。两组校验值与启动入口一并审阅，不能把本地重新计算的摘要当成上游证明。包内校验不能替代对软件包来源与 Tenon 整包指纹的独立审批。

## 查阅 API

三端共用的 HTTP 约定见 [HTTP API 接入与通用约定](api/README.md)。查阅具体接口时，可以直接使用联调实例，无需在本机启动服务。以下以本地服务为例，联调时将基础地址替换为团队提供的地址：

- [Swagger UI](http://127.0.0.1:8001/docs)：填写参数并发送实际请求。
- [ReDoc](http://127.0.0.1:8001/redoc)：查阅接口说明、字段和响应示例。
- [OpenAPI JSON](http://127.0.0.1:8001/openapi.json)：供客户端工具读取或导入。

FastAPI 根据路由声明和数据模型生成 OpenAPI 定义。两个文档页面读取同一份定义，修改接口时直接更新源码中的声明和说明。**不将生成的 JSON 提交到服务端仓库。**

文档站的「客户端功能对照」只读取同版 [HTTP 操作索引](api/operations.toml)，不连接运行实例。新增、删除、弃用操作或更改分组、标题后，运行 `uv run --locked python -m tools.api_inventory`，随变更一起提交精简索引。新分组要在 [生成器](../tools/api_inventory.py) 中指定对应的 HTTP 指南。CI 用 `--check` 对照默认 OpenAPI，另有测试检查文章存在和操作集合一致。默认索引包含 `/info`、`/health/live`，业务路径省略当前 API 前缀，不收录可选的旧版本通道。各端入口和支持状态跟随各端代码维护，不能用这个索引推断。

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

[契约测试](../tests/test_api_contract.py) 检查纳入 OpenAPI 的 FastAPI 路由声明。实际状态码和响应内容由各接口的测试验证，例如[健康检查](../tests/test_health.py)和[服务信息](../tests/test_info.py)。

## 提交前验收

首次开发用 `uv sync --locked`，再在自己的克隆中执行 `uv run --locked pre-commit install`。多个工作树共用 Git 钩子，已有团队钩子时不要覆盖。可用 `uv run --locked pre-commit run --all-files` 独立验收。[钩子](../.pre-commit-config.yaml)检查大文件、冲突标记、JSON/TOML/YAML、文件结尾、空白、锁定的 Ruff、[本地文档链接和 JSON 示例](../tools/check_docs.py)及暂存区凭据。文档检查以 Git 已跟踪的文件为准，覆盖行内相对链接和 Markdown ATX 标题，不请求外网。首次初始化钩子需要网络及 Go 工具链。

[CI](../.github/workflows/ci.yml) 在面向 `dev`、`main` 的 PR 及两个分支的推送上运行，不按路径跳过。`static` 跑钩子、整份检出的 Gitleaks 和静态检查；`database` 跑全套隔离数据库测试；`tenon` 在 x86_64 和 ARM64 上构建固定修订的宿主，验证源码安装与预热，再依次运行 `native`、`tenon`、`processor`、`app`、`capabilities`、`live_processor` [六项联调](verification.md#复现)。声音解码和识别协议由声音仓库验证。任何上游失败、取消或跳过都不能使 `check` 通过。不包含模型权重、真实音频、SSH 或发布步骤。分支规则和人工审核独立生效。

[CODEOWNERS](../.github/CODEOWNERS) 是建议的交叉审阅范围，不等同于本人批准；PR 使用目标分支现有的责任人规则。不得用本地测试结论替代远端 `check` 或独立审核。分支合并和服务部署分开审批，合并不授权[重建或切换实例](guide/backup.md)。

1. 运行以下命令，确认 Ruff 代码检查、格式检查、Pyright 严格类型检查和自动化测试全部通过：

   ```sh
   uv run --locked ruff check .
   uv run --locked ruff format --check .
   uv run --locked pyright
   uv run --locked python -m unittest -v
   ```

   如需自动修复，依次执行 `uv run --locked ruff check --fix .` 和 `uv run --locked ruff format .`，复核改动后重新验收。

2. 涉及存储、会话或上传时，在 Linux 本机运行 `uv run --locked python -m tests.integration.server`。前面的 `unittest` 在没有测试数据库时会跳过集成用例，不算数据库验收。不要把 `EUPHO_TEST_SOCKET` 指向现有实例。[数据库验收](verification.md#先跑一次完整验收)和 `capabilities` 复用 [Core 的 PostgreSQL 进程管理](../src/eupho_core/cluster.py)，分别创建和清理临时集群。只用 `postgres` 引导和建库，业务连接使用无建库权限的 `eupho` 角色。可选的 `EUPHO_TEST_SEED` 仅指向受信下载缓存根（`postgresql/` 下的发行归档，宿主联调还需 `uv-cache/`），不复用集群或已展开的程序。[账号测试](../tests/test_auth.py)、[原件测试](../tests/test_raw_api.py)覆盖并发、冲突、故障和隔离。进程重启不等于断电或备份恢复演练。
3. 若涉及 Tenon，另按[宿主验收说明](verification.md#复现)验证源码安装并运行六项联调，复核独立进程、反向 RPC、停用及重启。基础 `tests.integration.server` 不运行这些验收。涉及应用时，区分合成探针、[受审模板联调与归档检查](verification.md#模块作者验收)和[客户端真机验收](api/compatibility.md#desktop-与-phone-验收门槛)，分别报告覆盖范围。
4. 如果修改了接口，按[跨端接口契约](engineering.md#跨端接口契约)核对自动生成的文档和实际行为。字段类型无法表达的规则（如超时后能否重试）写在接口说明中。
5. 按[提交与审核](engineering.md#提交与审核)整理 PR，附上本次验收结果。
