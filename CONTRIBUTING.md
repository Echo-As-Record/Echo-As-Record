# Ear Server 贡献指南

协作、分支、文档维护和 PR 审核遵循本仓库维护的[三端通用开发规范](EAR-Engineering-Standard.md)。

服务端在[架构决策记录](DECISIONS.md)中按永久编号集中记录重要取舍，暂不拆分独立 ADR。改变既有决策时，按[文档与架构决策](EAR-Engineering-Standard.md#文档与架构决策)追加新条目、关联旧条目，并同步更新现行规范。

已明确但推迟处理的事项记入[服务端待办](TODO.md)，写清处理时机和验收条件。

运行环境要求和健康检查见 [README](README.md)。以下命令均在仓库根目录执行。

## 开发环境

按 [README](README.md#本地运行) 准备实例配置，使用 uv 安装项目和开发依赖，再启动开发服务：

```sh
uv sync --locked
uv run --locked python main.py
```

Ear 默认读取并校验当前工作目录下的 `config.toml`，也可用 `--config 路径` 指定其他文件。Ear 将监听地址和端口传给 Uvicorn。直接运行 `uvicorn main:app` 会绕过配置加载，业务路由只返回 503。真实模式须先按 [README](README.md#启用真实账号和存储) 初始化。修改源码或配置后，按 `Ctrl+C` 停止并重新启动。

新增运行依赖用 `uv add 包名`，仅开发或测试需要的依赖用 `uv add --dev 包名`。依赖变更时一并提交 [pyproject.toml](pyproject.toml) 和 [uv.lock](uv.lock)。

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

[契约测试](test_api_contract.py) 检查纳入 OpenAPI 的 FastAPI 路由声明。实际状态码和响应内容由各接口的测试验证，例如[健康检查](test_health.py)和[服务信息](test_info.py)。

## 按一次请求阅读代码

1. [服务入口](main.py)从 TOML 选择文档模式或真实实例。[数据库](database.py)在初始化时执行[建表 SQL](schema.sql)，每个业务连接都要核对实例身份。
2. [认证](auth.py)先看 `register` 和 `login`，再看 `_authenticate`、`_issue_session`、`current_user`。密码使用 Argon2id；服务端只保存随机令牌的 SHA-256 摘要。退出时按摘要删除，避免撤销同一设备后来签发的新令牌。
3. [请求入口](request_limits.py)限制流量，[原始数据路由](raw_api.py)先鉴权，再解析 multipart 和[采集字段](raw_models.py)。[持久化](raw_storage.py)的 `save` 负责校验、同 ID 竞争、落盘和事务提交；[查询](raw_query.py)限定账号、比较事件区间并校验游标。下载先校验原件，再用同一文件句柄发送。
4. 遇到异常，沿[统一处理器](errors.py)的 `register_error_handlers` 回看公开响应。`problem_responses` 从同一份定义生成 OpenAPI 示例，`EarAPI` 修正 FastAPI 附加模型默认的 JSON 媒体类型。修改框架依赖后须重新核查错误来源、multipart 临时文件释放以及流式下载依赖的关闭时机。

## 提交前验收

1. 运行以下命令，确认 Ruff 代码检查、格式检查、Pyright 严格类型检查和自动化测试全部通过：

   ```sh
   uv run --locked ruff check .
   uv run --locked ruff format --check .
   uv run --locked pyright
   uv run --locked python -m unittest -v
   ```

   如需自动修复，依次执行 `uv run --locked ruff check --fix .` 和 `uv run --locked ruff format .`，复核改动后重新验收。

2. 涉及存储、会话或上传时，在 Linux 本机运行 `uv run --locked python integration.py`。前面的 `unittest` 在没有测试数据库时会跳过集成用例，不算数据库验收。不要把 `EAR_TEST_SOCKET` 指向现有实例。[完整验收](integration.py)自行创建和清理无网络 PostgreSQL 容器和临时原件目录；[账号测试](test_auth.py)、[原件测试](test_raw_api.py)覆盖并发、冲突、故障和隔离。进程重启不等于断电或备份恢复演练。
3. 如果修改了接口，按[跨端接口契约](EAR-Engineering-Standard.md#跨端接口契约)核对自动生成的文档和实际行为。字段类型无法表达的规则（如超时后能否重试）写在接口说明中。
4. 按[提交与审核](EAR-Engineering-Standard.md#提交与审核)整理 PR，附上本次验收结果。
