---
audience: ai
doc-type: guide
based-on: 正式账号模块清单与逐户准入、现有源材料收件契约、受管调度及用户确认的独立增删验收标准
---

# 受管扩展的材料、结果与执行接线

[模块开发指南](../docs/modules/third-party-module.md)定义管理者与用户的职责；这里仅说明此实现。下例名称只是部署数据，不是核心保留名。默认不开新端点，不影响已有录音、笔记或单用户部署。

## 部署与授权

- 正式 `MultiuserSettings` 使用已有 `account_module_settings_directory`，另设 `managed_modules_directory`、`managed_module_grants`、`managed_materials_directory`、`managed_module_workers`。所有目录分开；测试/业务资料、安装包和控制面凭据不共享目录。安装目录仅放审核过的包，目录/视图脚本不可由普通账号或 worker 写入。清单的 `requires` 用 ID 描述依赖，安装清单不能替代授权。
- 材料根只给 API 所属用户。预先为本次开通的每个主体建立 `<root>/<subject>/inbox`，根、账号目录和 inbox 均为 `0700`，账号不共享挂载。用 API 身份在业务请求进入前执行一次 `python -m ear_api.managed_material_http init-inbox --root /absolute/material-root --subject cedar`（替换为该主体）。该命令只初始化全新库；已存在、遗失、身份不符或存疑时不要以此重建或重置。**不要把 inbox/SQLite 暴露给 worker 或浏览器**。API 在有已认证的账号、已发布可用 lane 和有效本户控件时才进入该数据面；缺少私有目录不会替部署方临时创建另一套账号环境。
- 在该根以 API UID、`0600` 写 `bindings.json`，使用下例形状；不要将其放在 worker 可写目录。来源和目标由受信配置按材料种类选定，客户端不声明账号/路由。这是账号认证的用户提交，并不证明材料来自某个真实设备；要证明设备身份仍使用原配对通道。每个 kind 只允许一个账号上传渠道；同一渠道/类型按该户源内稳定 ID 去重。

```json
{
  "version": 1,
  "routes": [{"source":"survey_capture","kind":"survey_fix","versions":[1],"target":"survey_decoder","max_bytes":4096}],
  "results": {"survey_view":{"producer":"survey_decoder","type":"survey_decoder_result"}}
}
```

- 应用清单 `requires` 应列出 `survey_decoder`，部署者分别批准三类模块 ID 并为处理器在每户 Storage 注册自有语义类型；给同户的展示模块单独签发与应用 ID 一致、仅获准读取此类型的 Storage 身份，不授写入、管理和订阅权；**不要修改既有 `api_user` 的授权**。每户 `<root>/<subject>/result-readers.json` 由 API UID 持有，模式 `0600`，形状为 `{"version":1,"readers":{"survey_view":"<本户应用专用只读凭据>"}}`。服务端先验证普通账号的原身份，再用相同的 Storage 位置/UDS 和专用凭据验证应用身份，查限定类型、核对写入者后返回 ID 和 payload。**不**把新类型注册为全站可浏览数据，不用管理员凭据代普通账号读业务数据。
- 账号与 worker 的凭据相互独立：每个实际执行的 `(subject,module_id)` 配一份仅许可检查用的 token（`permit_only: true`），另配 worker 专属 token（`permit_only: false`）。部署文件注入，不放进清单、浏览器或日志。宿主配置、专用 UID、socket 权限及原调度锁见[受管账号运行时](../deploy/account-runtime/README.md)。处理程序和宿主使用不同身份。不要将用户提供的命令/路径加载到宿主进程。

### 用配置授予一户写入与展示权限

对已有受管数据库，使用[离线授权工具](../deploy/account-runtime/extension_grants.py)将可审核的部署 JSON 转换为存储权限，不手写 SQL 或修改模块源码。`grant.json` 声明 `version: 1`、`subject`、该户原 `claim`、绝对 `lane_directory`、陌生的 `producer`/`application` ID 及生产者名下唯一语义 `result_type`。mapped 部署另给既有 `mapped_resource_root`，使工具可以验证原 owner 和 slot 对应的真实布局；没有原计划/回执的旧绑定不自动接管。在停机维护窗口使用受信宿主身份，指向原私有 host 配置和原账号计划；不要把凭据放在参数里。

```sh
python deploy/account-runtime/extension_grants.py --host-config /private/host.json --grant /private/grant.json --apply
python deploy/account-runtime/extension_grants.py --host-config /private/host.json --grant /private/grant.json --verify
```

工具只追加独立身份和语义类型，不复用已有同名身份、不迁移历史、不撤销或重发旧凭据。将该户私有 `extension-grants/result-readers.json` 安装为上文的 API 只读映射；目标存在非此工具管理的键时先核对并合并，不得盲目覆盖，将生产者凭据仅安装到对应 worker 的私有范围；不把整份宿主目录共享或输出。重复配置可核验；权限漂移、记账不完整或不确定结果一律 HOLD，由运维核对，不通过删文件再试来修复。卸载业务包与撤销 Storage 身份是不同的操作。

## 一份材料的可观察路径

1. 普通用户沿用 `POST /api/v1/source-materials` URL 与 `X-Ear-Material-*` 元数据头（类型、版本、源内材料 ID、采集时间等；`Content-Type` 为实际媒体类型），在正式 API 入口发送本人 bearer 和匹配的 Origin。此次受管实现走有界小材料通道：受 API 的 `max_body_bytes`、路由 `max_bytes` 和 64 KiB 单条上限的最小值约束。**不是大录音上传替代品，也不是预处理器专属 URL。** 回执 `accepted` 只表示持久收件；同一身份不同内容返回冲突。
2. 原 mapped 调度器只在现有 owner 锁和对应账号就绪条件下，通过已绑定 UDS 向隔离 worker 发单次唤醒。短时 ticket 绑定账号、模块与唯一操作。API 收到 `POST /v1/module-worker/claim` 时重新检查 worker 身份和部署/个人策略；目标由凭据决定，不接受请求传 `subject` 或 `target`。每次最多领取一条，有效 ticket 在收件库中只用一次，即使没有待办也不能复用。单靠一个长期 worker token 不足以另起调度循环。
3. 用 `ear_module_sdk.managed_materials.ManagedMaterialConsumer` 的 `run_configured_once(handle, ticket=ticket)` 处理一条；回调接收 `Delivery`、二进制流、领取时的 **本模块** `settings.admin`/`settings.user` 快照（各有 `revision` 与 `values`）。按需使用已声明、非秘密参数；处理器写完自己获准的 Storage 结果后返回。无需设置的模块可用 `run_once(handle, ticket=ticket)`。SDK 在回调成功后向 `complete` 确认；若回包丢失或处理失败不自动重领，不将不确定任务当成功。
4. 本户应用用 `GET /v1/module-results/<application_id>` 获取本户显式批准的语义结果集合。有依赖缺失或未启用时作出明确拒绝；通过业务 API 的结果与处理器的 durable ACK 是两个证据，不能拿 HTTP 200 的收件回执当作业务成功。

## 撤包与恢复边界

停止新准入、排空可确认工作，保留数据和凭据历史，撤销运行绑定与不再使用的权限，移去模块包并受控重启。不要删除账号的队列、结果表、锁或 pending 记录。关闭模块或卸载包不等于自动抹掉历史结果。重装同 ID 和相同绑定不会自动重做已完成的材料；重新准入后仍可能处理原已收件的积压。未确认的领取或 socket 执行留在 HOLD，需要运维查明实际提交结果，不自动补发。真实 GPU、外部模型及 `vm-octopus` 在线切换不属于本项隔离验证。
