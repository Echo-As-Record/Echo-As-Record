---
audience: ai
doc-type: guide
based-on: 设备交换的私有 RPC、受管 worker 和 fresh-host 实例模块管理契约
---

# 设备交换：可丢弃 fresh-host 的交付验收

此页是分层验收步骤，不会安装、部署或修改任何实例。**完成本地前三层不代表第四层已通过。** 没有独立、可丢弃的测试站点和该次写入的授权时，到第三层停止。

| 层 | 执行入口 | 能证明什么 |
|---|---|---|
| 1. 进程 | `uv run --no-sync pytest -q modules/core/device_exchange/tests/test_worker.py`（先安装 worker extra） | 合成账号；真实独立 worker / UDS / 回环 Iroh；配对、两种材料持久回执、进程启停及异常退出后恢复。SDK 测试跳过不算通过。 |
| 2. 控制面 | `uv run --no-sync pytest -q modules/core/api/tests/test_device_host_lifecycle.py` | 管理员 API 的意图、reconcile、实际本地进程及停用后 API 存活。进程驱动不是生产 rootless Docker。 |
| 3. 镜像 | `python3 modules/core/device_exchange/tests/oci_worker_probe.py sha256:<已审核且本机已存在的镜像ID>` | [真实镜像验收](../tests/oci_worker_probe.py)使用两套全新合成卷，按镜像默认入口起两代无网容器。可追加第二个、不同的本地镜像 ID，首代配对后换到第二个镜像，以原身份重连并检查两种材料回执不变；只传一个 ID 时只测同镜像重建。采用本机 rootful Docker；控制与手机在单独夹具容器内走私有管理 UDS / 隔离回环。不是 HTTPS 站点或整机安装验收。 |
| 4. 可丢弃实例 | 下述操作，使用[全新主机安装器](../../../../deploy/fresh-host/README.md)和该实例预先准入的网络 | 真实 HTTPS、管理员和个人账号、宿主管理器、原生对端及允许的设备链路，不替代正式站点、跨公网或真机后台验证。 |

### 销户组合的镜像验收（本机）

使用本地构建、已核对的两个镜像 ID 运行 `python3 tests/e2e/managed_earlink_purge_oci.py <API镜像ID> <worker镜像ID>`。[跨镜像测试](../../../../tests/e2e/managed_earlink_purge_oci.py)在全新合成卷运行实际 fresh 初始化器，只为此夹具发布销户批准。API 与运行默认入口的工作进程通过真实 UDS 交互：两户都有邀请，确认销户后 A 的原邀请失效、重复清理仍成功、B 的邀请仍可兑换；停机后不得出具“数据不存在”证明。加 `--migrated-fixture` 则先在旧代创建两户并开通，再调用新镜像的离线标记转换函数；用原 owner 和原两户做同一验证，不重建账号。用[真实回环测试](../tests/test_worker.py)另查两类已收材料、跨进程重启与重放。镜像测试不运行 rootless 入网准入、systemd 或 PostgreSQL；整机另按[双用户验收](../../../../deploy/fresh-host/accept_accounts.md)核实。

## 第四层：明确目标，并准备独立夹具

- 由操作者提供**本次批准的可丢弃 HTTPS origin**，不要内置生产默认值，不从二维码推断站点，不跟随 HTTP 重定向，不禁用 TLS 验证。两个测试身份分别是管理员 A 和普通测试用户 B，均应 `active + ready`。只有这个实例可供本次测试改变；没有其他操作员、设备、历史材料或依赖此实例的业务。若清理需要关闭模块，要在开始前确认模块原本关闭。
- 在 `0700` 的一次性本地目录中，由测试账号发行流程写入**各自**的 `0600` 常规凭据文件；不从真实账号复制。测试客户端用 `O_NOFOLLOW` 打开并 `fstat` 核对所有者、权限、单链接、合理长度；只存在内存，绝不把令牌放进 URL、命令行、历史或输出。关闭 HTTP 客户端代理环境继承和调试日志。REST 请求只使用固定相对路径、精确同源 `Origin`；有身份的请求只在预先批准的同一 HTTPS origin 构造 `Authorization: Bearer …`，匿名兑换不发送 bearer。每次请求设有限超时。
- 由宿主操作者核对 API 正在使用预期镜像且无 IP 网络、worker 指向预期摘要、有独立网络和持久卷、Docker 套接字既不在 API 也不在 worker 容器内；记录测试前的 API 容器 ID / 启动时间以及工作进程状态。端到端客户端必须有已批准的真实可达路径（如受控测试中继）；不要为让测试通过改防火墙、启用宿主网络、发布临时端口或切换真实中继。路径未准备好则单独报告未验收。
- 生成全新的合成客户端私钥、唯一的 `capture_id` 及材料 ID。在该测试目录保管临时客户端身份、配对对端地址和首轮回执，权限 `0600`，不输出邀请码、二维码、连接票据或私钥。只发合成 M4A 夹具和很小的 gzip JSONL，不触发真实录音、外部模型或任务重放。

### 从 HTTPS 入口到材料回执

1. 用 A、B 分别 `GET /v1/me` 核对身份和角色。管理员 A `GET /v1/admin/device-exchange/module`；B 对同一路由应被拒绝。要求初态 `enabled=false`，无在途或不明意图。使用当前 `revision` 作为 CAS，由 A `PUT /v1/admin/device-exchange/module`，JSON 为 `{"revision":当前值,"action":"enable"}`，只提交一次。轮询 GET（例如每秒一次，最多 30 秒），要求 `observed` 的 `revision` 和 `enabled` 均等于当前意图，并核实 worker 实际运行。**收到 PUT 不能代替宿主完成启用**。如 409 或不明写结果，重新读取现态，停止并报告，不盲目重试。
2. A `GET /v1/admin/device-exchange/settings` 检查 `public_origin`、`origin` 均精确匹配批准的 origin，配对已允许，配置与生效的中继符合测试站点。必要时 A `POST /v1/admin/device-exchange/check`（JSON `{}`），成功不能代替对端验收。B `POST /v1/devices/invitations`（空请求体），期望 201 和二维码。只在内存解析返回的 `ear-device-pair:` 链接，核对其 origin，再由合成手机 **匿名** `POST /v1/devices/redeem`，JSON 为 `token`、该合成手机自己的 `endpoint_id` 和非私人 `name`。
3. 使用兑换得出的 SDK 邀请完成实际 Iroh `PAIR_ALPN` 握手，保存邀请中声明的服务端 endpoint ID 与该站点**已批准的**连接地址。B `GET /v1/devices` 应看到自己的新设备，A 的个人列表不应包含它。然后走 `DATA_ALPN`，用同一 `capture_id`、不同材料 ID 分别 `material.prepare` → 在要求上传时发送附件 → `material.submit`。要求音频、Context 各自返回不同的持久 `id`，首收 `duplicate=false`，Context 归档不等于已生成时序或完成转写。受控回环测试中可参考[协议流与回执断言](../tests/oci_worker_probe.py)，但不要照搬其固定回环地址和 fixture bearer，更不能在第四层以私有 UDS 代替 HTTPS 管理和兑换。
4. A 重新读模块修订号，提交一次 `action=restart`，等待新 `observed` 与意图匹配。验证工作进程实例或启动时间已变化、API 容器及启动时间未变化。复用同一客户端私钥、旧 endpoint ID、已保存的路由，**不再取邀请、不再走配对协议**，直接 DATA 握手并重放原两份材料的 prepare/submit：分别返回首轮相同的 receipt ID，`duplicate=true`，prepare 不再要求上传。若访问仅通过本次新取的邀请码才恢复，重连验收失败。
5. A 在最新修订上提交一次 `action=disable` 并等待观察回执一致。确认 worker 已停止、该对端不能建立新数据连接、API `GET /v1/me` 仍可用。停用不删除测试材料、配对或身份；如另需证明按户行数，仅对离线、明确授权的测试卷只读核实 B 中两条合成材料，A 中没有。由该一次性测试环境的所有者按其销毁流程收尾，不操作其他实例或宿主。

### 回执口径

只记录镜像摘要、是否 rootless、各步骤状态/修订号、进程代是否更替、两类材料的回执比较结果和停用/资源回收结果；不记录账号凭据、二维码、邀请码、材料正文或网络私钥。若 ready、配对、附件传输、持久回执、重启复连、关闭中任一项缺少观察，列出最后成功阶段与失败类别。**同镜像进程重启不是跨版本升级**；新平台、升级旧部署、公开中继、手机后台长期运行和实际转写均须另行验收。
