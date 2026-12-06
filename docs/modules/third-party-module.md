---
audience: human
doc-type: guide
based-on: 已确认决定 C29、模块 SDK、API 安装目录和隔离集成测试
---

# 开发第三方 Ear 模块

**一个清单说明模块是谁，一套 SDK 让独立进程使用获准的能力。** 开发者可以在自己的仓库构建模块；部署方安装审核过的包、批准数据权限，再运行模块。无需改 Ear 源码。

## 1. 写一份清单

例如，做一个读取活动并生成简报的应用。把以下清单放在 `weekly_digest/manifest.json`，由自己的进程执行 `worker.py`；有页面时，一并交付 `digest.js`。

```json
{
  "api_version": 1,
  "metadata": {
    "id": "weekly_digest",
    "name": "每周活动简报",
    "description": "按授权读取活动并生成简报。",
    "category": "application",
    "version": "0.1.0"
  },
  "frontend": {
    "label": "每周简报",
    "view_id": "weekly-digest",
    "assets": ["digest.js"]
  }
}
```

- 目录名、清单 ID、存储身份和运行目录的末级名称使用同一 ID。ID 由小写英文字母开头，可用数字和下划线分隔，总长至多 55。类别用 `collection`、`preprocessing` 或 `application`。后台模块可省略 `frontend`。
- 清单可声明配置字段。预处理和应用可提供设置视图；实际配置值由部署注入，接入 Ear 的配置编辑须使用授权接口。权限、凭据和进程命令由部署方管理。
- 业务视图 JS 用 `window.EarWebModules.register('weekly-digest', {mount})` 注册，`mount` 接收宿主的界面容器。它和 Ear 同源，安装前按 Ear Web 代码的标准审核。宿主只提供已声明的 JS/CSS；业务 API 照常检查用户权限，新增记录类型不会自动进入内置浏览页或活动提取。第三方视图在宿主中挂载，自定义 HTTP 路由须另行提供。

## 2. 从同一 SDK 使用能力

从兼容的 Ear 构建中安装 `ear-module-sdk` 和依赖。由部署方通过受保护的配置提供 URL 和凭据。

```python
from ear_module_sdk import ModuleContext
from ear_storage_client import Query

with ModuleContext.connect(
    "weekly_digest",
    storage_url=storage_url,
    storage_token=module_token,
    runtime_directory=runtime_directory,
) as ctx:
    page = ctx.storage.query(Query("activity"))
    ctx.report_ready()
```

| 模块需要 | 使用的能力 |
|---|---|
| 读、写、订阅或接收重判 | `ctx.storage`。读取和订阅按数据类型授权；写入自己的已登记类型，如 `weekly_digest_item`。事件业务写入与消费标记同批提交。 |
| 交源材料或接分派 | `ctx.material_sender` / `ctx.material_consumer`。部署方配置来源、目标、材料类型与版本；使用受信的同机收件目录。 |
| 调模型 | `ctx.models`。需配置 `gateway_url`，调用按模块身份审计。 |
| 报告就绪 | `ctx.report_ready()`。进程实际可用后上报，建议在正常工作循环中至少每 30 秒更新。 |

参数和重试约定见 [SDK 使用说明](../../libs/ear_module_sdk/README.md)。

## 3. 装包、授权、运行

1. **安装**：在 API 的私有 JSON 配置指定 `external_modules_directory`（例如 `/opt/ear/extra-modules`）。安装目录按模块 ID 分子目录，API 只读访问，启动时加载目录快照。增删模块后重启 API；容器部署填写容器内的绝对路径。
2. **授权**：需要访问 Storage 的模块由管理员在 `/plugins/`（或管理 API）按同一 ID 登记数据类型、批准读和订阅权限、领取模块凭据并启用。从管理结果核对已生效。仅通过现有用户 API 的页面、或者只往受信本地收件箱交材料的采集器，可不申请模块存储凭据。
3. **运行**：用服务管理器启动独立进程。需要报告状态时，设置 `external_modules_runtime_directory`（如 `/run/ear/module-health`，与安装目录分开），每个模块只获准写自己的子目录，API 只读。近 60 秒内有有效心跳显示「运行中」，过期或无心跳显示「未知」。停止进程和停用数据权限是两个操作。
4. **查看**：在设置的模块管理分类中看同一条安装记录；普通鉴权实例使用管理员 API 令牌。模块可显示「已安装／数据已启用／运行状态未知／未提供页面」，四项分别反映实际状态。

当前交付覆盖受信的服务端模块。客户端插件安装、外部进程自动启停和动态挂载后端路由留作后续能力。

## 正式多用户：新增模块不改框架源码

正式受管部署与单用户的 `external_modules_directory`、下文的预览任务目录是三条不同路径。部署者可以新增/移除模块包、修改安装与授权配置并受控重启；**安装不等于授予 Storage 权限，不等于替用户启用，也不等于允许宿主执行任意命令**。配置字段只在模块处理程序实际读取并采用后生效。

1. 在正式配置中提供受信的 `managed_modules_directory` 与明确允许的 `managed_module_grants`。每个包使用前述稳定 ID 和版本化清单。清单可用 `requires` 声明所需模块；例如应用依赖处理器，而不是将处理器代码复制到应用。重启后宿主按清单发现入口；现有普通账号开关属于该账号，不能借另一个账号的授权。
2. 提供隔离的材料存储、受管 worker 绑定和**单独的数据授权**。处理器通过自己账号的最小权限 Storage 身份写自有类型；展示应用仅从当前账号获准的投影读回，不能任意选表或填写他人的账号。配置、回执和故障边界见[受管材料接线](../../ai-docs/managed-module-materials.md)。
3. 用户在个人模块设置中启用获准的渠道、处理器、应用。卸载前停止新准入、让已准入的工作收尾，再撤包、路由和 worker 绑定；保留原账号的队列、结果、配置与尚未确认的任务。缺少依赖时应用不可用，不应为了恢复菜单而给其他账号开权限。

本路径支持受信安装包、受控重启及明确绑定的独立 worker，不是热加载、不受信代码沙箱或自动安装服务。配对设备的既有上传路径及大录音处理路径不因安装新包而迁移。

### 普通配置只声明一次

在清单里写 `settings`，或者用 `"settings_file": "settings.json"` 指向同目录一个受信的普通 JSON 文件（不可同时使用）。文件内容例如：

```json
{"version":1,"fields":{"language":{"scope":"account","type":"string","label":"转写语言","description":"新任务使用的语言","default":"auto","choices":["auto","zh","en"],"apply":"live"}}}
```

`system` 字段由管理员维护，`account` 字段由当前账号维护；不要声明凭据或账号选择器。同一键不可同时跨两个作用域。普通参数只接受上述版本化声明；仍使用顶层 `admin_fields` / `user_fields` 的模块包会被拒绝。迁移时保留字段名并分别标记 `system` / `account`；已有设置值和修订的存储格式不变。安装时框架冻结声明，生成设置页并校验写入。受管材料预处理任务领取时拿到 `job.settings`，其中 `admin`、`user` 分别携带修订号和已填默认值的参数；不需要给工作进程挂载配置根目录。保存不是应用回执，后续修改不改变已领取任务的数据。材料任务直接使用 `TaskSettings.from_claim(job["settings"])`，不要在领取后重新读取。其他获准的受管工作进程可以在任务开始时调用 `RemoteModuleWorker.task_settings()`；服务端从 worker 凭据确定模块和账号，不接受账号选择器，调度器的 permit 凭据不能用来读取参数。业务代码从 `snapshot.values` 读值；仅支持文件的同步子进程用 `with snapshot.as_json_file(directory=私有任务目录) as path:` 取得独立的只读 JSON 路径，退出时清理。

## 多用户的个人设置与任务

以下是预览交互任务路径，不是正式受管材料运行时。清单可以额外声明 `interaction.settings`（个人字段）和 `interaction.job_fields`（结构化任务输入），配合可选的 `job_label`。Web 的「设置 → 模块设置与任务」按声明生成界面。字段支持字符串、整数、数字和布尔值；运行配置和凭据由部署方单独管理。查看[简报清单](../../deploy/multiuser-preview/catalog/daily_digest/manifest.json)和[示例 worker](../../deploy/multiuser-preview/catalog/daily_digest/worker.py)。

部署方为每个启用的账号和模块提供独立任务凭据。业务程序调用 [SDK](../../libs/ear_module_sdk/README.md) 的 `ctx.tasks.run_once(handler)`，只接收任务编号、输入和领取时的设置。同份代码适用于各账号；框架按运行身份隔离设置、队列和结果。任务结果会对该账号可见；实际文件、数据和模型访问由各自的受控能力提供。
