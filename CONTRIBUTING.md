# Ear Server 贡献指南

协作、分支、文档维护和 PR 审核遵循本仓库维护的[三端通用开发规范](EAR-Engineering-Standard.md)。

服务端在[架构决策记录](docs/DECISIONS.md)中按永久编号集中记录重要取舍，暂不拆分独立 ADR。改变既有决策时，按[文档与架构决策](EAR-Engineering-Standard.md#文档与架构决策)追加新条目、关联旧条目，并同步更新现行规范。

已明确但推迟处理的事项记入[服务端待办](docs/TODO.md)，写清处理时机和验收条件。

运行环境要求和健康检查见 [README](README.md)。以下命令均在仓库根目录执行。

## 目录和交付边界

`dev` 的默认入口为 Core 0.9.0 / `dev0-2` / 存储 v5。**此切换不更新 `main` 或现有部署。** 对接方先按[版本和授权说明](docs/development/dev0-2.md)验证两端。旧库只能走[显式停服升级](README.md#已有重写库的显式升级)，不得用新程序直接接管。

- 从仓库根运行 `python -m src.ear_core` 或 [main.py](main.py)，均进入[独立 HTTP 服务](src/ear_core/server.py)。[Tenon 入口](src/ear_core/tenon.py)使用同一套 HTTP 路由并接入在线功能。两者使用同一个实例时互斥，无需设置 `PYTHONPATH`。
- [Core](src/ear_core/) 的 `raw_data`、`records`、`processing`、`modules`、`gateway`、`http` 是 Python 子包，不是独立服务。Tenon 管理包和进程，Core 通过[标准服务](docs/development/role-services.md)发现处理器与 App、校验业务能力并管理账号授权。不要重新引入安装扫描、业务扩展表或交付证明 CLI。
- [装配器](tools/tenon_packages.py)按白名单复制 [SQL](src/ear_core/sql/)、[UI 契约](contracts/ui/)和运行代码；**源码树不是交付清单**。`uv run --locked python tenon_packages.py /新目录` 只生成 Core，不带功能包、实例配置或虚拟环境。入口依赖装配时的本机解释器，不依赖原仓库源文件。移动程序时同步检查白名单、运行资源、故障注入、测试发现、CI 和文档。
- [Core 清单](package.toml)只声明标准服务及依赖。Core 使用 `tenon-module-sdk` 和 [Ear 适配层](src/tenon_rpc.py)；第三方包按协议接入，不限定 SDK、语言和布局。两个外仓仅更新 `dev`：[模板](https://github.com/Echo-As-Record/ear-package-template/tree/7b1865b51bfc4e3b7d42a57ce4740ebb4da62e46)演示无 SDK 双文件包；[声音处理器](https://github.com/Echo-As-Record/ear-speech/tree/4a765fff3da4c65c60f75840288cc847f0ddb7d8)独立构建、自检和验收。不要将其实现或模型放回 Core。

## 开发环境

按 [README](README.md#本地运行) 准备实例配置，使用 uv 安装项目和开发依赖，再启动开发服务：

```sh
uv sync --locked
uv run --locked python main.py
```

Ear 默认读取并校验当前工作目录下的 `config.toml`，也可用 `--config 路径` 指定其他文件。Ear 将监听地址和端口传给 Uvicorn。直接运行 `uvicorn main:app` 会绕过配置加载，业务路由只返回 503。真实模式须先按 [README](README.md#启用真实账号和存储) 初始化。修改源码或配置后，按 `Ctrl+C` 停止并重新启动。

新增运行依赖用 `uv add 包名`，仅开发或测试需要的依赖用 `uv add --dev 包名`。依赖变更时一并提交 [pyproject.toml](pyproject.toml) 和 [uv.lock](uv.lock)。Tenon 的 Python SDK 从公开 Git 仓库的 `sdk/python` 子目录安装，不依赖 PyPI 同名包。首次同步需 Git 和仓库访问能力。更新时使用已合入的完整提交号，按[宿主与 SDK 联调说明](docs/development/tenon.md)一起复验。

## 查阅 API

三端共用的 HTTP 约定见 [Ear API 设计规范](API-Standard.md)。查阅具体接口时，可以直接使用联调实例，无需在本机启动服务。以下以本地服务为例，联调时将基础地址替换为团队提供的地址：

- [Swagger UI](http://127.0.0.1:8001/docs)：填写参数并发送实际请求。
- [ReDoc](http://127.0.0.1:8001/redoc)：查阅接口说明、字段和响应示例。
- [OpenAPI JSON](http://127.0.0.1:8001/openapi.json)：供客户端工具读取或导入。

FastAPI 根据路由声明和数据模型生成 OpenAPI 定义。两个文档页面读取同一份定义，修改接口时直接更新源码中的声明和说明。**不将生成的 JSON 提交到服务端仓库。**

如需离线阅读、生成类型或对比接口，可将当前实例的定义下载到仓库外：

```sh
curl -fsS http://127.0.0.1:8001/openapi.json -o "$HOME/ear-openapi-$(date +%Y%m%d-%H%M%S).json"
```

在线定义随部署更新，不能用 API 版本号代替精确快照。对比前保留各次下载的副本并注明来源版本。开发联调只用合成数据。`mock` 展示接口的完整声明，但不接收业务数据。实际联调请使用已独立初始化的 `normal` 实例。

## 编写接口

- 用 `tags` 分组、`summary` 命名，用 `description` 或函数文档字符串说明接口用途。
- 分组、标题、参数、响应和错误说明用中文；路径、字段名等程序标识符用英文。
- 用 Pydantic 模型声明 JSON 请求体和响应，例如 `HealthResponse` 或 `list[HealthResponse]`。仅写 `dict[str, str]` 无法说明具体字段。
- 通过返回类型或 `response_model` 声明正常响应；额外的 JSON 响应在 `responses` 中指定 `model`。文件、纯文本和无响应体的情况无需声明 JSON 模型。

[契约测试](tests/test_api_contract.py) 检查纳入 OpenAPI 的 FastAPI 路由声明。实际状态码和响应内容由各接口的测试验证，例如[健康检查](tests/test_health.py)和[服务信息](tests/test_info.py)。

## 按一次请求阅读代码

1. [服务入口](src/ear_core/server.py)从 TOML 选择文档模式或真实实例。[数据库](src/ear_core/database.py)按[基础表](src/ear_core/sql/schema.sql)、[记录](src/ear_core/sql/records.sql)、[处理任务](src/ear_core/sql/processing.sql)和[模块授权](src/ear_core/sql/apps.sql)初始化 v5。真实服务通过 `db.writer()` 持有实例会话锁，各业务连接复核身份和写入资格。不得并行启动另一个写者来接管队列。
2. [认证](src/ear_core/auth.py)先看 `register` 和 `login`，再看 `_authenticate`、`_issue_session`、`current_user`。密码使用 Argon2id；服务端只保存随机令牌的 SHA-256 摘要。退出时按摘要删除，避免撤销同一设备后来签发的新令牌。
3. [请求入口](src/ear_core/http/limits.py)限制流量，[原始数据路由](src/ear_core/raw_data/api.py)先鉴权，再解析 multipart 和[采集字段](src/ear_core/raw_data/models.py)。[持久化](src/ear_core/raw_data/storage.py)的 `save` 负责校验、同 ID 竞争、落盘和事务提交；[查询](src/ear_core/raw_data/query.py)限定账号、比较事件区间并校验游标。下载先校验原件，再用同一文件句柄发送。
4. [基础记录](src/ear_core/records/base.py)只由新收件和显式升级创建。[记录路由](src/ear_core/records/api.py)接收当前账号，[读写层](src/ear_core/records/storage.py)锁定指定记录后比较修订、更新或删除。原始数据和记录复用[事件时间查询](src/ear_core/event_query.py)；游标作用域包含资源名，不能串用。
5. 遇到异常，沿[统一处理器](src/ear_core/http/errors.py)的 `register_error_handlers` 回看公开响应。`problem_responses` 从同一份定义生成 OpenAPI 示例，`EarAPI` 修正 FastAPI 附加模型默认的 JSON 媒体类型。修改框架依赖后须重新核查错误来源、multipart 临时文件释放以及流式下载依赖的关闭时机。

## 记录格式

[记录模型](src/ear_core/records/models.py)中的 `type` 是开放的业务分类，不运行时注册。`format` 是独立的、带版本的结构化记录格式，不根据原始数据同名字段推断。记录内容的编辑语义见[客户端契约](API-Standard.md#记录)。

处理器的[准入事务](src/ear_core/processing/capabilities.py)核对 `describe` 中的完整格式定义，通过 `register_format` 登记。同名同定义可重试，不同定义须换新名称。格式由 Core 永久保存，模块卸载不得删除它。客户端不能直接登记格式或创建处理结果。以下是格式 `example.reading.v1` 的合成定义与数据（描述中的字段名为 `definition`）：

```json
{
  "definition": {
    "type": "object",
    "properties": {"count": {"type": "integer", "minimum": 0}},
    "required": ["count"],
    "additionalProperties": false
  },
  "template": "共 {count} 次。",
  "data": {"count": 2},
  "content": "共 2 次。"
}
```

[格式校验和渲染](src/ear_core/records/formats.py)使用 JSON Schema 2020-12 的受限子集，不执行代码或访问外部资源：

- 根为 `object`，可声明对应的 `$schema`。每个节点必须有单个 `type`，允许 `title` 和 `description`；对象允许 `properties`、由已声明字段构成的 `required`、布尔 `additionalProperties`（默认 `true`）。数组必须声明 `items`，可用 `minItems` 和 `maxItems`。
- 标量支持 `string`、`boolean`、`integer`、`number` 和同类型非空 `enum`；字符串可限制 `minLength`、`maxLength`，数字可限制 `minimum`、`maximum`。拒绝未知关键字、引用、组合、正则和递归定义。
- 模板以 `{字段名}` 引用顶层必填标量，不能使用属性、下标、格式表达式或括号转义。替换文本不二次解析；输出必须有非空白字符。定义的紧凑 UTF-8 JSON 与模板文本合计最多 64 KiB。定义和数据最多 16 层容器。限额按非 ASCII 字符不转义的紧凑编码计算，不受请求中缩进影响。
- [格式测试](tests/test_record_format.py)验证子集边界；[接口测试](tests/test_record_api.py)中的合成处理批次来自数据库夹具，不表示处理器运行时已接入。[升级测试](tests/test_record_upgrade.py)验证旧重写库的显式回填、冲突和回滚。

## 处理器的调用边界

1. [运行时](src/ear_core/processing/runtime.py)从[实时目录](src/ear_core/processing/discovery.py)取得通过准入的绑定。首次[收件](src/ear_core/raw_data/storage.py)在同一事务写原件元数据、基础记录和[匹配任务](src/ear_core/processing/live_tasks.py)。只有在线、满足声明并位于[本人确认范围](src/ear_core/processing/grants.py)内的原件才派单。独立 HTTP 不排队，授权和复联不补扫。
2. [任务上下文](src/ear_core/processing/live_context.py)按单次票据和实际绑定交接，领取租期 60 秒；读取、心跳与提交复核领取、策略和租约。[候选暂存](src/ear_core/processing/staging.py)只属于当次尝试。[终态](src/ear_core/processing/outcomes.py)区分业务打回、执行失败与成功零条；[发布事务](src/ear_core/processing/worker.py)逐条核验声明组合，整批写入并更新成功状态。
3. 联读[授权路由](src/ear_core/processing/consents.py)、[手动派单和历史](src/ear_core/processing/live_api.py)、[请求测试](tests/test_live_requests.py)、[终态测试](tests/test_live_outcomes.py)和[任务契约](docs/development/live-tasks.md)。未知结果先按[处理任务 API](API-Standard.md#处理任务)核对，不换请求 ID 自动重跑。
4. 新库和升级库分开测。[冻结夹具](tests/v4_fixture.py)只为隔离测试重建旧库；[授权迁移](tests/test_consent_migration.py)、[角色和分区](tests/test_role_storage.py)、[版本升级](tests/test_record_upgrade.py)须验证不扩权、不丢历史、失败回滚，不能对新库重放旧步骤。修改服务协议时同步复验模板与声音模块；协议替身不能证明实际识别质量。

## 应用目录与路由

从 [App 描述](src/ear_core/modules/description.py)、[在线目录](src/ear_core/modules/catalog.py)和[持久角色](src/ear_core/role_storage.py)进入，再看[账号授权与分区](src/ear_core/modules/access.py)、[资源及调用路由](src/ear_core/modules/api.py)和[网关上下文](src/ear_core/gateway/calls.py)。授权修订与应用绑定修订不可混用；外发范围要按完整定义匹配，撤权不得删除私有分区。按[应用联调](docs/development/apps.md)用[合成 App](tests/fixtures/app/probe.py)验证真实进程和账号隔离。

## 提交前验收

首次开发用 `uv sync --locked`，再在自己的克隆中执行 `uv run --locked pre-commit install`。多个工作树共用 Git 钩子，已有团队钩子时不要覆盖。可用 `uv run --locked pre-commit run --all-files` 独立验收。[钩子](.pre-commit-config.yaml)检查大文件、冲突标记、JSON/TOML/YAML、文件结尾、空白、锁定的 Ruff、[本地文档链接和 JSON 示例](tools/check_docs.py)及暂存区凭据。文档检查以 Git 已跟踪的文件为准，覆盖行内相对链接和 Markdown ATX 标题，不请求外网。首次初始化钩子需要网络及 Go 工具链。

[CI](.github/workflows/ci.yml) 在面向 `dev`、`main` 的 PR 及两个分支的推送上运行，不按路径跳过。`static` 跑钩子、整份检出的 Gitleaks 和静态检查；`database` 跑全套隔离数据库测试和独立重启；`tenon` 构建固定修订的宿主，依次运行 `tenon`、`processor`、`app`、`capabilities`、`live_processor` [五项联调](docs/development/tenon.md#复现)。声音解码和识别协议由声音仓库验证。任何上游失败、取消或跳过都不能使 `check` 通过。不包含模型权重、真实音频、SSH 或发布步骤。分支规则和人工审核独立生效。

[CODEOWNERS](.github/CODEOWNERS) 是建议的交叉审阅范围，不等同于本人批准；PR 使用目标分支现有的责任人规则。不得用本地测试结论替代远端 `check` 或独立审核。分支合并和服务部署分开审批，合并不等于升级实例或迁移存储。

1. 运行以下命令，确认 Ruff 代码检查、格式检查、Pyright 严格类型检查和自动化测试全部通过：

   ```sh
   uv run --locked ruff check .
   uv run --locked ruff format --check .
   uv run --locked pyright
   uv run --locked python -m unittest -v
   ```

   如需自动修复，依次执行 `uv run --locked ruff check --fix .` 和 `uv run --locked ruff format .`，复核改动后重新验收。

2. 涉及存储、会话或上传时，在 Linux 本机运行 `uv run --locked python -m tests.integration.server`。前面的 `unittest` 在没有测试数据库时会跳过集成用例，不算数据库验收。不要把 `EAR_TEST_SOCKET` 指向现有实例。[完整验收](tests/integration/server.py)自行创建和清理无网络 PostgreSQL 容器和临时原件目录；[账号测试](tests/test_auth.py)、[原件测试](tests/test_raw_api.py)覆盖并发、冲突、故障和隔离。进程重启不等于断电或备份恢复演练。
3. 若涉及 Tenon，另按[宿主验收说明](docs/development/tenon.md#复现)运行五项联调，复核独立进程、反向 RPC、停用及重启。基础 `tests.integration.server` 不运行这些验收。
4. 如果修改了接口，按[跨端接口契约](EAR-Engineering-Standard.md#跨端接口契约)核对自动生成的文档和实际行为。字段类型无法表达的规则（如超时后能否重试）写在接口说明中。
5. 按[提交与审核](EAR-Engineering-Standard.md#提交与审核)整理 PR，附上本次验收结果。
