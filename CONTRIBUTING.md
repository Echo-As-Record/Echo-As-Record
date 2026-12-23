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

1. [服务入口](main.py)从 TOML 选择文档模式或真实实例。[数据库](database.py)在初始化时执行[基础建表 SQL](schema.sql)和[记录建表 SQL](records.sql)，每个业务连接都要核对实例身份。
2. [认证](auth.py)先看 `register` 和 `login`，再看 `_authenticate`、`_issue_session`、`current_user`。密码使用 Argon2id；服务端只保存随机令牌的 SHA-256 摘要。退出时按摘要删除，避免撤销同一设备后来签发的新令牌。
3. [请求入口](request_limits.py)限制流量，[原始数据路由](raw_api.py)先鉴权，再解析 multipart 和[采集字段](raw_models.py)。[持久化](raw_storage.py)的 `save` 负责校验、同 ID 竞争、落盘和事务提交；[查询](raw_query.py)限定账号、比较事件区间并校验游标。下载先校验原件，再用同一文件句柄发送。
4. [基础记录](record_base.py)只由新收件和显式升级创建。[记录路由](record_api.py)接收当前账号，[读写层](record_storage.py)锁定指定记录后比较修订、更新或删除。原始数据和记录复用[事件时间查询](event_query.py)；游标作用域包含资源名，不能串用。
5. 遇到异常，沿[统一处理器](errors.py)的 `register_error_handlers` 回看公开响应。`problem_responses` 从同一份定义生成 OpenAPI 示例，`EarAPI` 修正 FastAPI 附加模型默认的 JSON 媒体类型。修改框架依赖后须重新核查错误来源、multipart 临时文件释放以及流式下载依赖的关闭时机。

## 记录格式

[记录模型](record_models.py)中的 `type` 是开放的业务分类，不运行时注册。`format` 是独立的、带版本的结构化记录格式，不根据原始数据同名字段推断。记录内容的编辑语义见[客户端契约](API-Standard.md#记录)。

受信任安装事务可调用 `register_format`：同名同定义可重试，不同定义须换新名称。格式由 Core 永久保存，模块卸载不得删除它。没有面向客户端的注册、修改、删除或生产记录接口。以下是格式 `example.reading.v1` 的合成定义与数据：

```json
{
  "schema": {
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

[格式校验和渲染](record_format.py)使用 JSON Schema 2020-12 的受限子集，不执行代码或访问外部资源：

- 根为 `object`，可声明对应的 `$schema`。每个节点必须有单个 `type`，允许 `title` 和 `description`；对象允许 `properties`、由已声明字段构成的 `required`、布尔 `additionalProperties`（默认 `true`）。数组必须声明 `items`，可用 `minItems` 和 `maxItems`。
- 标量支持 `string`、`boolean`、`integer`、`number` 和同类型非空 `enum`；字符串可限制 `minLength`、`maxLength`，数字可限制 `minimum`、`maximum`。拒绝未知关键字、引用、组合、正则和递归定义。
- 模板以 `{字段名}` 引用顶层必填标量，不能使用属性、下标、格式表达式或括号转义。替换文本不二次解析；输出必须有非空白字符。定义的紧凑 UTF-8 JSON 与模板文本合计最多 64 KiB。定义和数据最多 16 层容器。限额按非 ASCII 字符不转义的紧凑编码计算，不受请求中缩进影响。
- [格式测试](test_record_format.py)验证子集边界；[接口测试](test_record_api.py)中的合成处理批次来自数据库夹具，不表示处理器运行时已接入。[升级测试](test_record_upgrade.py)验证旧重写库的显式回填、冲突和回滚。

## 处理器的调用边界

1. [收件](raw_storage.py)在同一数据库事务依次写原始数据、基础记录和匹配的任务。[策略与排队](processing.py)只枚举静态受信适配器，账号、来源和策略来自 Core。无权限或不匹配时只保存原始数据和基础记录。
2. [执行器](processing_worker.py)分为领取、校验读取、事务外计算、整批落库。`FOR UPDATE SKIP LOCKED` 避免竞争领取；领取租期 60 秒，长任务以当前授权、领取身份与有限进度为条件续租。确认写入前检查策略修订、账号、来源、版本和此次领取标识。所有记录和成功状态同事务；若提交结果未知，先核对状态，不能直接重跑。
3. [对话处理器](conversation_processor.py)的输入仅为一份经摘要核对的字节串。参考实现是受信任的进程内函数，不是沙箱。[Tenon 模式](tenon/README.md)改为通过实际服务绑定调用独立处理器；两种模式都不能把函数入口或领取凭据公开为 HTTP。
4. [处理入口](processing_api.py)、[任务表](processing.sql)、[并发和失败测试](test_processing.py)与[联调契约](API-Standard.md#处理任务)一起审阅。`--process-once` 不需要联网或调用模型。开发者只用独立合成实例。

5. [G1 长任务](tenon/streams.md)先读 [Core 分槽](tenon_core.py) 与 [会话和窗口](processing_stream.py)，再看 [独立处理器](tenon_audio.py)。用 [回归用例](test_streams.py) 核对拒绝条件，并运行完整 [真实宿主故障验收](stream_integration.py)，不能用 `--quick` 代替跨租期验证。

6. [G2 解码与分段](tenon/segments.md) 将真实解码器放在 [独立处理模块](tenon_segments.py) 内，Core 只检查 [结构化布局与采样时钟](audio_layout.py)。必须同时运行 [边界测试](test_segments.py) 及 [含完整合成录音的实进程验收](segments_integration.py)；前者不能代替 FFmpeg/FFprobe 验证。

7. [G3 识别链路](tenon/speech/README.md) 先读 [短录音适配](tenon_speech.py)、[标准流协议](speech_peer.py) 和 [候选核验](speech_contract.py)。[聚焦测试](test_speech.py) 与 [独立子进程联调](speech_integration.py) 不依赖模型，不能代替硬件推理报告。

## 应用目录与路由

从 [App 声明校验](app_deploy.py)和[目录及授权投影](app_catalog.py)进入，随后看 [HTTP 路由](app_api.py)、[实际实例与短期上下文](app_gateway.py)及[独立示例](examples/dated_app.py)。[接口、升级和权限反例](test_apps.py)随完整数据库套件运行，另按[应用联调](tenon/apps.md)启动真实子进程，不用 Mock 账号头。

## 日报应用

[独立日报入口](apps/daily_report/service.py)负责接受请求和异步执行，[私有任务表](apps/daily_report/store.py)与[共用文档操作](dated_documents.py)共同保证修订保护；[选择策略](apps/daily_report/selection.py)不访问外部服务。先运行 [单元和权限回归](test_daily_report.py)，然后按[完整演示](apps/daily_report/README.md)运行 [report_integration.py](report_integration.py)。HTML 是独立的[演示排版](report_demo.py)，不替代客户端验收。

## 提交前验收

首次开发用 `uv sync --locked`，再在自己的克隆中执行 `uv run --locked pre-commit install`。多个工作树共用 Git 钩子，已有团队钩子时不要覆盖。可用 `uv run --locked pre-commit run --all-files` 独立验收。[钩子](.pre-commit-config.yaml)检查大文件、冲突标记、JSON/TOML/YAML、文件结尾、空白、锁定的 Ruff、[本地文档链接和 JSON 示例](tools/check_docs.py)及暂存区凭据。文档检查以 Git 已跟踪的文件为准，覆盖行内相对链接和 Markdown ATX 标题，不请求外网。首次初始化钩子需要网络及 Go 工具链。

[CI](.github/workflows/ci.yml) 在面向 `dev`、`main`、重写审阅分支的 PR 及 `dev`、`main` 的推送上运行，不按路径跳过。`static` 跑钩子、整份检出的 Gitleaks、静态检查；`database` 跑全套隔离数据库测试和独立重启；`tenon` 构建固定修订的公开宿主、受限解码器，并执行完整 D–G3 回归（含跨租期和 30 分钟解码，转写使用明确标注的协议替身）。任何上游失败、取消或跳过都不能使 `check` 通过。不包含模型权重、真实音频、SSH 或发布步骤。分支规则和人工审核独立生效。

独立的 Developer Preview 源码随 `dev` 合入，使用各自的 [Ruff](developer-preview/ruff.toml) 和 [Pyright](developer-preview/pyrightconfig.json) 配置，不能用 Server 的 Python 3.14 语法取代它的 Python 3.11 兼容要求。仅在重写审阅分支确实没有预览入口时暂不运行预览；对 `dev`、`main` 的合并候选必须同时具备两套源码。预览位于工作树时还要执行：

```sh
uv run --locked pyright --project developer-preview
# TENON 为已构建的 Tenon M9 可执行文件的绝对路径
(cd developer-preview && uv run --no-project --python 3.11 python preview.py check)
(cd developer-preview && uv run --no-project --python 3.11 python tenon/check.py "$TENON")
```

[CODEOWNERS](.github/CODEOWNERS) 是建议的交叉审阅范围，不等同于本人批准；PR 使用目标分支现有的责任人规则。不得用本地测试结论替代远端 `check` 或独立审核。分支合并和服务部署分开审批，合并不等于升级实例或迁移存储。

1. 运行以下命令，确认 Ruff 代码检查、格式检查、Pyright 严格类型检查和自动化测试全部通过：

   ```sh
   uv run --locked ruff check .
   uv run --locked ruff format --check .
   uv run --locked pyright
   uv run --locked python -m unittest -v
   ```

   如需自动修复，依次执行 `uv run --locked ruff check --fix .` 和 `uv run --locked ruff format .`，复核改动后重新验收。

2. 涉及存储、会话或上传时，在 Linux 本机运行 `uv run --locked python integration.py`。前面的 `unittest` 在没有测试数据库时会跳过集成用例，不算数据库验收。不要把 `EAR_TEST_SOCKET` 指向现有实例。[完整验收](integration.py)自行创建和清理无网络 PostgreSQL 容器和临时原件目录；[账号测试](test_auth.py)、[原件测试](test_raw_api.py)覆盖并发、冲突、故障和隔离。进程重启不等于断电或备份恢复演练。
3. 若涉及 Tenon，另按[双模块验收说明](tenon/README.md)复核独立进程、反向 RPC、停用及重启。基础 `integration.py` 不运行这个验收。
4. 如果修改了接口，按[跨端接口契约](EAR-Engineering-Standard.md#跨端接口契约)核对自动生成的文档和实际行为。字段类型无法表达的规则（如超时后能否重试）写在接口说明中。
5. 按[提交与审核](EAR-Engineering-Standard.md#提交与审核)整理 PR，附上本次验收结果。
