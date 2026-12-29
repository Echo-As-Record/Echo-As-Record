# Core 系统架构

Core 是一个 Tenon 模块，对客户端提供 HTTP，对功能模块使用 Tenon 服务。客户端不需要知道处理器的进程地址；处理器也不需要知道原件路径或数据库凭据。要看清职责边界，可以跟踪一次上传，以及由它触发的处理和查询。

## 目录和交付边界

- 正式运行只有 [Tenon 入口](../../src/eupho_core/tenon.py)。[HTTP 构造器](../../src/eupho_core/server.py)可在单元测试中独立导入；无库的 `app` 仅供契约测试，不是部署入口。
- [Core](../../src/eupho_core/) 的 `raw_data`、`records`、`processing`、`modules`、`gateway`、`http` 是 Python 子包，不是独立服务。Tenon 管理包和进程，Core 通过[标准服务](../protocol/services.md)发现处理器与 App、校验业务能力并管理账号授权。不要重新引入安装扫描、业务扩展表或交付证明 CLI。
- Core 使用 `tenon-module-sdk` 和 [Eupho 适配层](../../src/tenon_rpc.py)；第三方包按协议接入，不限定 SDK、语言和布局。[空模板](https://github.com/eupho-project/eupho-package-template/tree/f8b65c38f4e530fb156626bc14a00a37c8c62521)、[Eupho Records](https://github.com/eupho-project/eupho-records/tree/4337995c2a36fc5beda624fff8da92ab522969a9) 和[声音处理器](https://github.com/eupho-project/eupho-audio/tree/dev)独立构建、自检与验收。对比服务主版本并记录实际受审修订，不用分支名推定兼容性，也不把外仓实现或模型放回 Core。

## 按一次请求阅读代码

1. [Core 入口](../../src/eupho_core/tenon.py)接收配置和宿主分配的目录，启动[私有数据库并取得写入资格](storage.md)，再启动 HTTP、应用网关和任务调度。
2. [认证](../../src/eupho_core/auth.py)先看 `register` 和 `login`，再看 `_authenticate`、`_issue_session`、`current_user`。密码使用 Argon2id；服务端只保存随机令牌的 SHA-256 摘要。退出时按摘要删除，避免撤销同一设备后来签发的新令牌。
3. [请求入口](../../src/eupho_core/http/limits.py)限制流量，[原始数据路由](../../src/eupho_core/raw_data/api.py)先鉴权，再解析 multipart 和[采集字段](../../src/eupho_core/raw_data/models.py)。[持久化](../../src/eupho_core/raw_data/storage.py)的 `save` 负责校验、同 ID 竞争、落盘和事务提交；[查询](../../src/eupho_core/raw_data/query.py)限定账号、比较事件区间并校验游标。下载先校验原件，再用同一文件句柄发送。
4. [基础记录](../../src/eupho_core/records/base.py)只在首次收件时创建。[记录路由](../../src/eupho_core/records/api.py)接收当前账号，[读写层](../../src/eupho_core/records/storage.py)锁定指定记录后比较修订、更新或删除。原始数据和记录复用[事件时间查询](../../src/eupho_core/event_query.py)；游标作用域包含资源名，不能串用。
5. 遇到异常，沿[统一处理器](../../src/eupho_core/http/errors.py)的 `register_error_handlers` 回看公开响应。`problem_responses` 从同一份定义生成 OpenAPI 示例，`EuphoAPI` 修正 FastAPI 附加模型默认的 JSON 媒体类型。修改框架依赖后须重新核查错误来源、multipart 临时文件释放以及流式下载依赖的关闭时机。

## 记录格式

[记录模型](../../src/eupho_core/records/models.py)中的 `type` 是开放的业务分类，不运行时注册。`format` 是独立的、带版本的结构化记录格式，不根据原始数据同名字段推断。记录内容的编辑语义见[客户端契约](../api/records.md#记录)。

结构限制、渲染规则与可提交的结果示例只在[处理器开发指南](../modules/processor.md#格式约束)维护。修改[格式校验和渲染](../../src/eupho_core/records/formats.py)或[准入事务](../../src/eupho_core/processing/capabilities.py)时，同步核对[格式注册与兼容性](../protocol/processor.md#处理器描述)。

- [格式测试](../../tests/test_record_format.py)验证子集边界；[接口测试](../../tests/test_record_api.py)中的合成处理批次来自数据库夹具，不表示处理器运行时已接入。

## 处理器的调用边界

- **发现到收件**：从[实时目录](../../src/eupho_core/processing/discovery.py)和[调度器](../../src/eupho_core/processing/runtime.py)追到[首次收件](../../src/eupho_core/raw_data/storage.py)与[任务事务](../../src/eupho_core/processing/live_tasks.py)，核对[本人输入范围](../../src/eupho_core/processing/grants.py)。
- **领取到发布**：联读[任务上下文](../../src/eupho_core/processing/live_context.py)、[候选暂存](../../src/eupho_core/processing/staging.py)、[终态](../../src/eupho_core/processing/outcomes.py)和[发布事务](../../src/eupho_core/processing/worker.py)。按[任务契约](../protocol/task-context.md)验证迟到结果、撤权和整批回滚。
- **客户端请求**：从[授权](../../src/eupho_core/processing/consents.py)、[提交和详情](../../src/eupho_core/processing/live_api.py)、[历史列表](../../src/eupho_core/processing/history_query.py)对照[请求测试](../../tests/test_live_requests.py)及[分页测试](../../tests/test_processing_history.py)。
- **存储与授权**：只用隔离的合成环境。按[存储测试](../../tests/test_database.py)核对空库和空目录初始化、重启后实例 ID 不变及写者互斥。初始化须拒绝非空目标；仅受管启动可事务升级已绑定的 v1/v2；打开不受支持的旧库或标记不符的实例须失败，不改动原数据。另测[角色冲突与并发准入](../../tests/test_role_storage.py)、账号隔离、离线撤权和私有分区保留。

## 应用目录与路由

沿 `eupho.app` 3.0 的 [App 描述](../../src/eupho_core/modules/description.py)、[前端归档](../../src/eupho_core/modules/bundles.py)、[在线目录](../../src/eupho_core/modules/catalog.py)和[持久角色](../../src/eupho_core/role_storage.py)核对准入。再看[账号授权与分区](../../src/eupho_core/modules/access.py)、[下载及调用路由](../../src/eupho_core/modules/api.py)、[网关](../../src/eupho_core/gateway/calls.py)和[二进制交付](../../src/eupho_core/gateway/transfer.py)。验证无效归档不发布、空导出可启动但拒绝调用、错误或截断的二进制不按成功返回。

按 [D035](../decisions/README.md#d035-应用调用直接交付受保护操作单独准入) 分别验证普通交付和受保护回调：交付前会话失效必须拒绝；交付后撤权不能让已准入的普通返回变成失败，也不能允许新的受保护读取。另测退出、换代、越权和非法输出。对照[路由装配](../../src/eupho_core/server.py)确认 `dev0-3` 和旧前缀的边界，不在旧前缀挂载模块或管理路由。处理器的授权边界是领取而非逐条输出，详见[直接交接](../decisions/README.md#d036-处理器直接接收任务句柄和必要元数据)。

## 相关设计

[处理器的单一来源边界](processors.md)解释哪些工作应交给应用。[架构决策](../decisions/README.md)保留已接受的取舍；[WebView 提案](../proposals/webview.md)记录三端仍在评审的部分，不作为已上线能力。
