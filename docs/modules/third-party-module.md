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

## 多用户的个人设置与任务

清单可以额外声明 `interaction.settings`（个人字段）和 `interaction.job_fields`（结构化任务输入），配合可选的 `job_label`。Web 的「设置 → 模块设置与任务」按声明生成界面。字段支持字符串、整数、数字和布尔值；运行配置和凭据由部署方单独管理。查看[简报清单](../../deploy/multiuser-preview/catalog/daily_digest/manifest.json)和[示例 worker](../../deploy/multiuser-preview/catalog/daily_digest/worker.py)。

部署方为每个启用的账号和模块提供独立任务凭据。业务程序调用 [SDK](../../libs/ear_module_sdk/README.md) 的 `ctx.tasks.run_once(handler)`，只接收任务编号、输入和领取时的设置。同份代码适用于各账号；框架按运行身份隔离设置、队列和结果。任务结果会对该账号可见；实际文件、数据和模型访问由各自的受控能力提供。
