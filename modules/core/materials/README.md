---
audience: human
doc-type: reference
---

# 源材料收件与分派

服务端基础模块，负责对可信传输层交来的来源、材料元数据和原始字节做持久收件和分派，并提供幂等回执。采集、识别与业务记录写入由各自的所属模块负责。

[`ingest`](../ingest/README.md) 管手机传输和旧协议；服务端采集器也可将材料交给本模块，复用持久收件与分派。

- 职责边界：[渠道扩展设计](../../../docs/design/channel-extensions.md#采集与收件的边界)。
- 手机直连与中继：[手机协议](../../../docs/modules/phone-client-protocol.md#11-独立源材料上传服务端可选)。
- 元数据：[JSON Schema](../../../contracts/source-material/source-material-v1.schema.json)。
- 部署者的隔离验证和回退边界：[收件配置与验收](ai-docs/operation.md)。

配对手机可分别上传 `recording_audio` 和 `gps_points`；两条路线都可独立收件、分派和重试。`dispatched` 表示下游已持久接手；识别、归属和提取各有自己的处理状态。网页和旧手机上传走原有协议。

## 桌面对话归档处理

部署方可在普通便携式 EAR 的 Linux 主机上运行 [desktop_dialogues](../../../tools/desktop_dialogues.py)。
默认不启动。它复用已配对设备的账号收件箱，校验账号、设备归属、归档大小和 SHA-256。
只读取目标为 `recording_context_archive`、编号为 `ai-<压缩文件 SHA-256>` 的已归档材料。
保留原件，跳过其他类型行。只接受 Codex 和 Claude 的 v1 对话，用户消息为 text，助手消息为 context。
同一包的任一对话格式错误都会隔离整包，其他包继续处理。工具不提供远程下载原件的接口。

### 启用条件

- 在与设备服务相同的受信环境中运行，安装项目的 API、设备交换和材料依赖。数据根目录包含
  `identity/accounts.json` 和 `devices/`。仅支持已激活且初始化完成的普通账号，拒绝清除隔离布局。
- 使用该账号独立的 [Storage](../storage/README.md)，调用 `bootstrap_source_evidence` 注册
  `desktop_dialogue`，为该模块签发专用非管理员凭据。将 `desktop_dialogue:<principal UUID>`
  加入存储的 `EAR_SOURCE_EVIDENCE_PRINCIPALS`。API 身份需能提交 feedback 并读取 feedback、
  extraction_run 和 artifact。不要将此配置传给桌面端。
- 由部署方确认该账号允许模型处理所选时段内的证据。启用通用 extraction worker 的
  `source_evidence=true` 和来源读取权，配置有效笔记规则与模型网关，启用活动提取和笔记视图。
  通用提取可能同时读取该时段的其他授权来源。仅录音模式、自动时间线和限定单一手工时间窗
  的配置不适用。工具遵循原有提取时长门槛，不延长短对话，不自动替换已有笔记。
- 为每个账号分别准备私有配置和进度目录，目录权限 0700，文件权限 0600。配置按
  [Settings](../api/src/ear_api/config.py) 校验。仅配置一个绑定，subject 必须和设备账号、
  Storage 所属账号及用户令牌的 `/v1/me` 一致。两个服务均用 HTTPS 或本机回环地址。

```json
{
  "public_origin": "https://ear.example.invalid",
  "storage_url": "http://127.0.0.1:8100",
  "bindings": [{
    "subject": "example", "role": "user",
    "token": "<user API token>", "storage_token": "<api Storage token>"
  }],
  "dialogue_upload_owner": "example",
  "dialogue_upload_storage_token": "<desktop_dialogue Storage token>"
}
```

### 历史回填与持续处理

在仓库根目录用项目 Python 环境执行。先只读核对归档数量。第二条命令会写入证据并可能触发模型调用。

```sh
python -m tools.desktop_dialogues --data /state/data --subject example
python -m tools.desktop_dialogues --data /state/data --subject example \
  --apply /state/private/example/config/settings.json \
  --checkpoint /state/private/example/progress/dialogues.json
```

用服务管理器每分钟运行第二条命令，复用同一进度文件。首次扫描历史，以后按收件顺序增量处理。
工具按原始时间分组，默认 `--timezone Asia/Shanghai`，跨日或相邻消息相隔超过 30 分钟时分组。
距最后一条消息至少 10 分钟才提交，只有助手回复的组不触发提取。只对已授权账号运行。
进度文件记录收件序号、证据 ID、待处理时间和反馈请求状态，不保存正文。请持久保留该文件，
丢失时存储仍会去重消息，但可能重复发起提取。停用定时任务即可停止后续提交。

工具复用 `POST /v1/source-evidence`、`POST /v1/feedback` 和反馈状态接口。
同一反馈在断线重试时复用请求 ID。只有 `GET /v1/records/artifact` 返回同一反馈、引用本组
用户证据的有效非空笔记时才计入 `visible_notes`。pending 表示尚未完成，等待下次轮询。
退出码 1 表示有隔离包、失败、阻塞或提取完成但无可见笔记，需核对进度和规则。
退出码 2 表示权限、服务或配置错误。不要通过删除进度文件触发全量重试。

### 便携版的离线摘记

未配置推理模型时，可以选择[离线提取器](../../../tools/desktop_dialogue_local.py)
和[便携版入口](../../../tools/desktop_dialogue_portable.py)。每个账号只运行一种回填方式。
当前入口适用于受限 Linux 实例，需该实例服务用户执行，要求账号侧活动笔记已启用，
并且有独立的私有进度目录。先备份该账号数据库。首次处理会通过 Storage 添加来源类型、
签发专用渠道身份、增加一条摘记规则。每批执行期间仅为该账号的提取身份增加来源读取权，
结束时恢复并校验。若主机在执行中异常停止，重新运行前应核验该权限是否已恢复。

以受信补丁目录作为工作目录，沿用已安装实例的依赖。以下为示例路径。

```sh
PYTHONPATH="$PWD/modules/core/materials/src:$PWD" /opt/ear-next/python/bin/python3.12 -B \
  -m tools.desktop_dialogue_portable --bundle /opt/ear-next --root /var/lib/ear-next \
  --subject example --checkpoint-dir /var/lib/ear-dialogue-example --apply --watch
```

此入口在服务端进程内调用和 HTTP 接口相同的 Storage 证据提交方法，再通过账号 API
身份提交反馈，等待实际队列投递并使用官方提取模块。它只摘录用户文本，按相关性和
重复度选取最多六条并按时间排序。摘要过滤常见凭据格式和代码块，原始证据保留在账号内。
桌面 AI 摘记按用户文本筛选，排除纯确认、凭据和工具输出。单条有效请求也可生成笔记，10 分钟静默仅用于等候消息到齐。录音沿用原时长规则。传入 --replay-short 可一次性重建历史未覆盖的窗口，已引用的组会跳过。没有外部模型调用。

去掉 `--watch` 即单次运行。监控模式每分钟检查一次，进度目录下的 `monitor.json`
记录最近一次检查时间、进程号和结果。创建空文件 `pause` 可在下一次检查时退出。
进度目录还包含来源凭据和处理状态，需按私有数据保护。该命令本身不安装开机自启动。

## 原件管理

`Inbox` 的原件能力只依赖通用材料契约，不做识别。服务端用 `OriginalScope(prefix=..., kinds=(...,))` 选择保留的来源前缀和类型，创建、重新打开及分派时须注入相同的 `original_scope`。这是可信保留配置，不能来自客户端，也不能替代账号来源校验。

没有处理器时，可信接收方在核验来源和格式版本后可调用 `store_original(source, material, stream, size=..., sha256=..., max_bytes=...)`。限额来自服务端。此操作复用收件校验、去重和原子保存，`dispatched` 表示原件库已持久接手，不会生成处理任务。该入口不替代现有队列的路由授权；未匹配路由的旧上传不会自动转入原件库。

默认设备策略下，仅 `phone:` 和 `desktop:` 来源的 `recording_audio` 在本地或远端确认分派后继续保留收件原件。明确拒绝仍清空载荷；其他材料和入口沿用原有生命周期。旧回执已清空的原件不补建，收件表结构与重传规则不变。

- `Inbox.open_existing(root)` 只打开已有的非绑定收件箱，不创建、不迁移。绑定库仍须 `Inbox.open_bound(root, binding)`。访问前由服务验证账号并提供其允许的来源集合；仅在 portable 账号适配器已在同一事务中校验全库来源时允许传 `sources=None`。
- `Inbox.originals(request, sources=...)` 使用 [OriginalRequest](src/ear_materials/originals.py)。列表只显示仍有原件的 `accepted` 和 `dispatched` 材料，按采集时间、回执 ID 从新到旧排列。可按来源、类型精确筛选，下一页沿用相同筛选和 `next_before`；删除上一页末项不影响翻页。详情和分块读取均使用回执 ID；分块按零基字节偏移与精确长度读取，返回 Base64，越界拒绝。
- portable 完整版对设备录音使用本地引用交接：`deliver_once` 的处理函数确认使用引用后返回 `hold`。与 `dispatched` 同事务标记保留；处理器读取须匹配目标、来源、回执、长度和摘要。没有已启用的接收方时仍需先通过设备路由授权，随后仅归档，不把未授权格式当作兜底输入。
- `delete` 仅清空已分派且不再被占用的材料的收件载荷，重复删除成功；待投递或投递中的 `accepted` 返回冲突。回执与去重信息保留，同一输入重传不会恢复原件。此操作不删除设备、副本、下游录音或业务记录，也不代表安全擦除。

### 桌面 AI 对话的账号模型分析

首次在对应账号执行 desktop_dialogue_portable 时传入 `--analyze --limit 1` 可先处理最新活动。
成功后同一私有进度目录的轮询会继续处理剩余活动和新增数据。仅经账号 gateway.sock 调用已配置模型。
通过 apply_rule 为原活动追加分析，按活动和分析规则去重，保留原摘记。上下文仅含归档内的用户和助手文本，
过滤疑似凭据和代码块，单条最多 4000 字符，总文本预算 32000 字符。助手回复只作背景。
若结果未知，先核查 extraction_run 和网关记录，禁止删除进度文件重发。
