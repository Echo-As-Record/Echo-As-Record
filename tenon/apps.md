# 阶段 E · 应用安装与网关联调

本地开发候选，基线 [Ear #121](https://github.com/Echo-As-Record/Echo-As-Record/pull/121)。用于验证授权链和声明式页面，不是生产安装器。请用 Linux、Python 3.14、uv、本机 Docker 和独立的 PostgreSQL 17 测试容器。宿主采用 [Tenon #11 分支的 `6443c1c`](https://github.com/Echo-As-Record/tenon-host/commit/6443c1c8ba81f34c342a54c38241267248acc1f8)，包含 #12 的部署补充依赖。不要把这个版本与只有 M2 的旧宿主混用。

## 一次完整验收

在 Tenon 源码根运行 `CARGO_BUILD_JOBS=1 cargo build --locked`。进入 Ear Server 根目录：

```sh
uv sync --locked
uv run --locked python app_integration.py --tenon /path/to/tenon-host/target/debug/tenon
```

[验收程序](../app_integration.py)使用新运行根、无网络 PostgreSQL 和回环 HTTP，创建两个合成账号。它通过 Tenon CLI 安装、授权和启动 Core、日报及排练曲单，读取客户端页面，根据页面的 `calls` 和字段路径构造请求。检查手动保存、重排、响应丢失重发、旧修订冲突、删除、重新启动后的文档和跨账号隔离。日报演示额外权限的首次拒绝、显式授予、读取记录和撤权。随后停服，在不重装 Core 的前提下增加一个随机服务名的应用和一个同服务不同模块的提供者，重新装配并验证旧安装不会被替代。

这证明两套 `dated_list` 页面和临时变体可由同一无界面客户端处理，不证明生产客户端完成渲染，也不证明任意 UI 形态均可表达。需要同时验证处理器时，另跑[阶段 D 验收](README.md)。

## 应用作者与部署者

1. [日报清单](../apps/daily_report/package.toml)和[曲单清单](../examples/rehearsal/package.toml)各声明一个普通 Tenon 模块。`modules.extensions.ear` 的 `version` 为整数 1，`role` 为 `app`，`permissions` 列出可能申请的能力而非默认授予。`ear.context` 1.0 是本阶段 App 必要的反向依赖。App 提供自己的业务服务，没有强制 `ear.app` 或通用业务 `invoke` 服务。
2. `app.ui` 给出必选 `default` 和可选 `desktop`、`phone` 的 JSON 文件名；可选 `app.icon` 为静态 PNG。文件必须在包根、非链接，页面与图标各最多 128 KiB；图标只接受有限的 PNG 块、CRC 及不超过 512×512 的尺寸，客户端仍须安全解码。限制和能力见[页面 Schema](../app_schemas/page.schema.json)和[校验实现](../app_ui.py)。禁止外部 Schema、执行脚本和跨变体改变动作语义。
3. `app.exports` 的 `service`、`version` 必须由本模块实际声明提供，`methods` 与 `slots` 的键相同，所用路由必须与页面一一对应。`needs.<方法>` 是本次操作的权限及外发范围子集，省略表示不要求额外授权。方法输入仍由业务所有者校验。外发范围由管理员审阅的 `egress_scopes` 提供，每项含 `id`、`target`、`purpose` 和 `categories`；本轮不执行任何模型或外发请求。
4. [发布工具](../app_deploy.py)在稳定、受信任的专用目录工作。`stage` 复制完整包，拒绝链接和特殊文件，计算文件指纹并生成本次交付的随机证明。只交付经过检查的源目录，不能含开发机配置、凭据、个人资料或其他无关文件。输出目录必须不存在。**暂存成品含交付证明，不能公开或提交**。Tenon 和 Ear 必须使用同一份未改动的暂存成品；Core 运行时不扫描程序目录。

### 离线装配顺序

以下是便于复核的人工步骤，不是自动部署脚本。仅在自行建立的隔离环境执行；先停止宿主，使用已初始化的版本 4 存储和已装配好的 Core。不要让其他写者、旧实例和自动更新器同时操作。首次安装由管理员核对提供者身份、入口、权限、文件和版本。对源码包先执行 `uv run --locked python app_deploy.py stage ./source ./staged`。若使用 `uv run --locked python tenon_packages.py ./packages --examples`，输出的 `report` 和 `rehearsal` 已经暂存，**不要重复 stage**。

```sh
# 示例：以已暂存的日报为例，假定 Core 已安装并配置好独立存储。
tenon --root ./runtime inspect ./packages/report
tenon --root ./runtime install ./packages/report --approve
uv run --locked python app_deploy.py publish ./packages/report --config ./test.toml --approve
uv run --locked python app_deploy.py requirements --config ./test.toml > ./requires-candidate.toml
# 只在上述导出成功并核对完整文件后才整份替换；若另有部署依赖，先人工合并复核。
tenon --root ./runtime set-requires ear.core.main ./requires-candidate.toml
tenon --root ./runtime grant ear.core.main provide ear.context
tenon --root ./runtime grant ear.daily_report.main consume ear.context
tenon --root ./runtime grant ear.daily_report.main provide ear.reports
tenon --root ./runtime grant ear.core.main consume ear.reports
tenon --root ./runtime enable ear.core.main
tenon --root ./runtime enable ear.daily_report.main
tenon --root ./runtime status
```

- `publish` 输出安装 ID 与交付修订。首次发布不传 `--previous`，连续升级必须在确认新旧数据兼容后使用新暂存成品并给出 `--previous <上一交付修订>`，不能复用旧证明。先依据 Tenon 的升级约定完成程序切换，再发布对应快照；新旧身份不匹配时不能发放业务输入。保持安装身份、原账号分区和未扩大的授予，改变目标、用途或类别会去掉受影响的外发许可。新权限不能由升级自动授予。
- 服务需求按服务 ID 归并，同主版本选择最低的需求以保留所有可能匹配者，转发前再按每个导出的精确要求过滤。不同主版本冲突会回滚本次目录事务。`requirements` 输出只含 Ear 已发布应用所需的补充列表，不含 Core 的固有处理器依赖。`set-requires` 不会自动授权。
- **三层事务不等于一个全局原子事务**。Tenon 安装、Ear 目录发布和 Tenon 补充依赖各自提交。任一步失败立即停下，保留暂存成品、旧状态和成套备份；离线核对各自身份及修订后修复，不把旧程序和新目录混用，不盲目重放未知结果。不能确认一致时不启用、不对外恢复。
- 账号移除与全局撤下不同。管理员用 `app_deploy.py withdraw <安装ID> <交付修订> --config ./test.toml --confirm-all-users` 将清除**所有账号**对此安装的可见目录和策略，必须事先告知影响并确认。之后另行核对 Tenon 授权、补充列表和包卸载。此操作不清空 App 私有存储、Core 记录或原件。新安装换 ID、新分区和新授权；旧私有数据的导出、清除或迁移仍待单独设计。

## 请求时序和安全边界

```text
客户端 ── Bearer + app_id/installation_id/app_revision + 导出方法 ──► Core
Core ── 实例绑定 + 真实业务方法 + 临时 user_context ──► App
App  ── ear.context.resolve(user_context, proof)，parent_id ──► Core
Core ── 该账号在本次安装内的 subject、installation_id 与业务 input ──► App
App  ── 可选 ear.context.read_records(user_context, filter) ──► Core
App  ── {status, body} ──► Core ── 对应 HTTP 状态及直接业务对象 ──► 客户端
```

[网关](../app_gateway.py)只通过 Tenon 当前绑定发送随机句柄，不先发送业务输入。每次请求只有一个短期句柄，限 10 秒、最多 32 个在途；解析核对当前安装证明、实际调用模块、未过期会话、启用和策略修订，再锁定实际运行实例。`resolve` 只成功一次，不授予跨 App 委托。内部受保护读取仅支持 `records.read`，同时检查方法确实申请此能力及用户已授予。记录读取按当前账号重新查询，每页最多 20 条，结果过大需减小查询范围。请求结束、会话失效或策略/绑定变化后拒绝继续使用句柄。已经准入的操作可能完成，网络失败不代表事务回滚。

[示例 App](../examples/dated_app.py)按 `subject` 将文档和 24 小时请求回执保存在自己的 SQLite 中；同一服务的不同模块没有共享该数据库。[独立日报](../apps/daily_report/README.md)现采用用户发起的异步任务和短期受限资格，按时区取自然日、回读任务结果，无模型、外发或定时任务。已安装包均须可信；同一 OS 用户进程并非文件系统沙箱，交付证明用于检查错配，不保证能隔离恶意程序。真实部署审签、外发代理、后台权限执行、账号私有数据清除和在线安装协调仍未实现。
