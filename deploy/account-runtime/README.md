---
audience: human
doc-type: guide
---

# 为既有模块配置独立账号运行空间

Ear 把同一份程序按账号绑定到不同的网络、文件卷、配置、凭据和事件服务。**已有 CLI 或 SDK 接口的模块继续按单用户运行，模块代码不用收 `user_id`。** 模块配置中相同的容器内目录名（如 `/state` 或 `/archive`）在不同账号挂到不同的卷。公共模型权重可以只读挂载；个人词表、声纹、缓存及输出使用私有卷。

本目录交付受信部署方使用的 Compose 配置生成器和模板。生成器检查配置和已存在的资源，不创建数据库、签发凭据、启停服务或迁移数据。配置模板中重复的十六进制镜像 ID 是占位值，必须替换。生产配置留在仓库之外。

## 网页自助初始化（C32，可选）

[受管账号初始化](provision_handoff.md)提供独立的受信宿主服务，读取已认证用户的初始化请求，自动准备新账号的资源和手动录音提取路径，不由网页执行部署命令。这是可选的新运行方式；下文的 Compose 生成器和既有部署保持原样。

完整的 `managed_accounts_only` 运行时可显式不批准任何模型提供方：API 配置及宿主 inventory 都写 `"account_models_disabled": true, "approved_model_base_urls": []`。这不取消账号的 Storage、Gateway 或 Relay。新账号的个人模型设置显示未配置；任何模型地址都不可保存。Gateway 即使发现旧的个人配置也不读取它，模型调用返回 `503 account_model_unavailable`。不写此开关时仍须提供非空批准列表；只省略地址不能选择此模式。

受信的新模块可选择[逐账号被动 worker 绑定](managed-module-extensions.md)：不向宿主提交命令、不复用普通用户凭据，已有 mapped 调度器向固定包身份发一次性领单许可。

### Octopus mapped 实现与发布边界

[Mapped runtime 与切换清单](mapped_uid_handoff.md)说明已实现的 `octopus_mapped_{runtime,backend,launcher,recording,worker,services,offline}.py`、`mapped_extraction.py` 和[布局发布](mapped_lane_layout_handoff.md)。它们已提供新动态户初始化／恢复、真实 API 视图核验、固定 mapped 启动器、分离 Storage/relay 与 Gateway、录音单槽和逐阶段提取准入，以及[固定 offline wrappers](../../ai-docs/octopus-mapped-offline.md)，不再是仅有接口的候选。

- **启动入口**：受信宿主运行 `octopus_mapped_runtime.py --config HOST_CONFIG --assembly ASSEMBLY --binding BINDING --slot-directory SLOT --mapped --once`（常驻改用 `--serve`）。参数指向受保护的固定绝对路径；须先准备不可变 release、真实 API 绑定及既有 slot/GPU 锁，不会自动迁移、初始化锁或回退。
- **新宿主 fresh v2 只准备账号服务**：显式传 `--installation-mode fresh --mapped --provision-only --once`。受保护的 v2 binding 固定本代的离线锁、rootless Docker 客户端与 socket；锁丢失、替换或被占用时不重建、不接管。每户 assembly 只有 Gateway 的初始化/恢复入口，没有录音或提取 selector，也不检查或挂载旧 RPC socket。受审软件的 adapter/profile 仍保存在 inventory 和配置中，不等于执行许可。`service_prepare` 成功或可以选择 Gateway 不能证明账号 ready；仍须真实 Storage/Gateway、数据库和消息服务核验及账号目录发布回读。账号 ready 也不表示 GPU/录音可用；v2 拒绝常驻调度和普通 `--once`。未来启用需要另行授权的服务端逐请求能力和新 assembly/启动收据；不会隐式提升。
- **新建 v2 的可选单户清除**：仅当安装时选择 `account-purge-v1`、绑定同代 `device_never_generation` 且配齐[专用安装与验收](../fresh-host/README.md)时可用。普通账号开通调用不变。独立 systemd 主进程使用同一组 `--mapped --installation-mode fresh --provision-only --once` 参数再加 `--account-purge`，只消费一张已确认票据，不开通账号、不派工、不接 GPU。它持有原代执行锁、唯一宿主 owner 和无 pending 的 fair slot；只使用绑定的 Docker 目标，核对当前 API、设备起源、PG 容器及实际 SQL 集群和本户 Gateway/Storage 单元。排空结果不明不强杀；清除后须验明只撤回本户网络权限并确认其余资源均已回收才回写完成。进程争锁返回 75，无业务效果；旧代不会因重跑安装或设置一个 API 开关获得此能力。
- **历史兼容**：已有固定 release 不会被升级。当前代码的 v1 `existing` 仍走旧选择器；v1 `fresh` 仅兼容历史 `/home/aytony/ear-c32-clean` 的受保护命令路径、host/inventory 拓扑及原有锁、Docker 绑定。其他 fresh 位置不得借用这一路径或用 v1 替代缺少的新代证据。
- **已实现的停止与未知保护**：Gateway 恢复遍历全部批次后才监听；私有 stop 帧关闭准入、排空请求和 writer/journal 后返回 ACK，宿主同时 join launcher 才确认停止。提取每阶段重验同一 live Gateway 与 journal；mapped 录音把 `claimed` 视作 `unknown`，保留 durable slot 与共享 GPU 锁，等待核对后显式恢复。
- **不是两户升级完成**：已加入 [existing binding／准入闭环](mapped_uid_handoff.md#existing-binding--admission-slice-synthetic-verification-only)，assembly 在配置完整七个 existing selectors 时安装 resolver；缺证的 active 静态户仍以 UNKNOWN 阻塞，不会伪造 ready 或转成 fresh。manifest 支持模块资源逐步补齐；catalog v2 只传完整指纹、资源／身份摘要和 endpoint，loader 与传输端共用 8192-byte（含换行）预算，超长候选拒绝且不推进旧快照，不能靠丢户缩减回复。先验证候选，再由授权发布流程替换 manifest；直接覆盖成无效文件仍会 fail closed，不会自动用旧证据执行。真实 stock 非空录音只在 local 合成夹具验证；target 全 RO selectors 尚缺原路径 RW spool/scratch/worker-policy、offline 挂载及旧队列执行权交接。原提取仍拒绝 enabled，enabled 链路未验；两户完整原位升级与正式部署未完成。
- **验证与发布**：当前命令、结果和未验项见[验证记录](../../ai-docs/verification.md#c32-隔离验收证据)；历史全量／定向通过不是当前工作树全量通过。local 非空执行与 offline kernel 证据不等于目标 rootfs、API 视图或整栈验收。尚需确切 release 打包、目标形状双旧户加新户验收和回退证明；不据此部署、绕过审阅或调用真实模型。

Gateway 不向 namespace PID 1／在途 worker 转发停止信号，而使用私有管道请求排空；EOF 或坏 ACK 不是停止成功。保留非强杀停止策略，未知结果不自动解锁，Storage 不得先于在途 Gateway writer 停止。`build_mapped_bundle.py` 将 `existing_accounts.py` 与 `octopus_existing_runtime.py` 纳入 source hash、复制计划及输出清单；字节／文件预算不变，目标 bundle 仍须独立验证。完整切换门槛见 mapped runtime handoff。

## 定义一次，按账号绑定

- `profiles` 定义共享的本地镜像 ID、原入口命令、内存/CPU、容器路径和所需配置名。`{"secret":"worker-config.json"}` 展开成容器内路径；`{"mount":"state"}` 展开成已声明的挂载点。镜像中的固定程序路径用 `{"image_path":"/app/worker.py"}`。
- `resources` 定义宿主上的已存在网络和卷。私有资源有一个账号所有者；同一账号的生产者和消费者可显式共用一个卷槽。同一资源不能同时声明成私有与共享。`assets` 只用于经审核的公共文件，一律只读。
- `accounts` 为各账号选择 profile，绑定账号独有的卷、网络和变量引用。变量名为 `EAR_ACCOUNT_<账号的部署别名>__<名称>`，其中别名的大写形式用 `_` 替换 `-`。它只存在于宿主配置，不是应用登录 ID 或业务字段。用户编辑的个人设置继续走「设置 → 模块设置与任务」；运营配置和凭据由部署方绑定。
- CLI 继续读取原来的 env 或 JSON 格式。`secrets` 的环境变量**指向文件**，Compose 只读挂载它。`environment` 对仅支持 env 的旧 CLI 保留兼容：这些值会进入容器环境，受信 Docker 运维可以读到。优先使用模块已有的私有文件入口。

[现有模块样例](existing-modules.example.json)为两个账号使用同一份 LibreChat 文件导入、旧 Ear 导入、录音、逆地理编码和按领域分别配置的 worker。按当前部署裁剪，只保留已配置和验收的服务；此文件不是可直接启动所有模块的发布配置。

## 验证后再启动

1. 单独为各账号提供 Storage 入口、独立数据库以及最小权限的模块身份。需要订阅时，另配该账号的 Outbox/Relay/JetStream；当前隔离验收使用两个独立 JetStream 实例与各自的凭据。网络名、不同 URL 或前缀不能代替互拒验证。共用 PostgreSQL 管理员及 Docker 运维仍处于信任边界内。
2. 在选定的本地 Docker 上预配账号私有 internal bridge，关 IPv6，IPv4 gateway mode 为 `isolated`；网络与本地普通私有卷打 `ear.account=<部署别名>` 标签。经审核的本地公共卷使用 `ear.asset=shared-readonly`。将账号私有配置文件分别放在操作员私有根下的 `<别名>/`，宿主文件 `0600`，容器内所有者应符合原模块的检查；rootless 部署须核对容器 UID 映射。不要把单用户正式服务的卷、源凭据或入口用于预览。
3. 在部署机运行 `python3 deploy/account-runtime/render.py "$inventory" --check-secrets "$private_root" --check-docker > "$private_compose"`。对输出用本地 Compose `--env-file /dev/null` 和独立项目名做 `config --quiet` 验证。不要打印带凭据的解析结果。实际部署还要用各自凭据验证 Storage、源端和事件互拒；外部提供者和文件内容不能从 Compose 名称推断。
4. 以模块自己的就绪和端到端验收为准。相同材料 ID、记录 ID、请求 ID 和持久订阅名在两边应独立。若共享计算服务，它应由运维在私有边界之外独立部署，只有经过验证的调用入口和每任务上下文可用；本生成器不启动 GPU 或创建共享推理服务。

## 接入口径

- **活动与笔记、时序记录**：复用同一 Web/API 和已认证 Storage 绑定；读取 LibreChat 资料需配置本账号的可见范围。
- **LibreChat、旧 Ear**：原采集器和转换器保持单账号接线。账号来源、凭据、归档、游标和写入身份由宿主注入。旧 Ear 导入仍按指定录音显式执行；LibreChat 合成文件验证不代表真实账号出口已授权。
- **录音、位置**：原手机收件、材料分派和 worker 可按账号实例化。录音的专用发布权、持久水位与离线模型约束继续生效。首批验证使用合成识别和地图响应；手机配对路由、现有浏览器收件入口及正式共享推理分别验收。
- **人物归属、地点归属、活动提取、依赖分析**：复用 `mvp_worker.py --config` 启动命令。每个账号的两种归属写者各用自己的凭据、消费者、进度和状态目录；活动提取的模型网关需要该账号的 Storage 权限。通用事件隔离测试不代表这些业务已端到端上线。
- **人物记忆**：保留原服务和消费者接口；还没有受管常驻入口。由宿主接线运行，而不是让计算逻辑判断当前用户。

## 录音：宿主单槽调度（未接入正式服务）

`recording_slot.py` 是 Linux 宿主的单次调度入口，不改变 Compose 生成器、HTTP 收件就绪状态或录音 worker 的原有 `--once` / `--watch` 行为。它只启动同一受信 Python 环境中安装的 `ear-native-worker --scheduled-once`，不接受账号输入、任意命令、用户选定路径或 shell。只在已建立隔离的环境使用，先用合成数据验收；不要与处理同一 spool 或共享执行资源的旧 worker 同时运行。

- 在受信宿主的同一本地挂载内预置私有 `0700` 根目录、持久 `slot/` 和每户目录。根下 `recording-slot.json`（`0600`）只写 `{"lanes":["account-a","account-b"]}`；名称须与 `runtime.json` 的普通账号 `subject` 一致。每户有 `runtime.json`、`recording.json`（`0600`），以及 `spool/`、`scratch/`、`worker-policy/`（`0700`）。本入口拒绝根目录下的嵌套挂载、路径串用和重复 Storage Origin 或凭据；不支持把此布局自动转成已有容器卷。权威模块设置根在调度根之外，仅供宿主访问。
- `runtime.json` 沿用 `python -m ear_api.runtime_projection` 的账号绑定格式（无需采集命令）。`recording.json` 沿用[专用录音发布配置](../../modules/preprocessing/recording/ai-docs/recording-preprocess.md)，三个目录必须分别绑定本户 `spool/`、`scratch/`、`worker-policy/`。由运维独立确认每户 Storage 确实对应不同数据空间（不同 URL/凭据不能证明）、spool 已经过**独立、显式**的录音切换。调度器不代为切换。运行期间不得更换目录、挂载、可执行文件、固定启动器、模型资源或账号绑定。
- 在已安装本仓库 Python 包及升级后 worker 的受信环境中，运行 `python deploy/account-runtime/recording_slot.py --root "$private_root" --init` 仅初始化新槽一次，然后由运维按需调用同命令的 `--once`。各次调用共用同一 `slot/`，不要删除或替换其锁及状态；状态丢失需核对，不能当作新槽初始化。每次最多一个 worker、最多领取一个任务。投影失败不领单；worker 完成身份和可选离线 socket 检查后，宿主再次刷新并明确放行，旧文件即使还显示开启也不能放行。放行是单次决定，不和策略写入构成跨进程原子事务。已放行作业使用固定的录音配置，不因后续停用而取消；入口收到 SIGTERM/SIGINT 后不再放行新作业，等待已放行的 worker 退出。
- `idle` 表示没有领到作业；`claimed` 只表示处理过一个领取，不表示转录完成；`published` 表示已获可信发布回执且 worker 正常退出，不表示一定重新执行了识别。`commit_unknown` 或放行后的不确定结果持久阻塞所有账号。用 `--pending` 查询；**只有**确认旧 worker 及其离线执行已停止、且已核对进程、队列和权威提交结果后，才能手动 `--resolve <token>`。解槽不会修改或重放被阻塞的作业。

这里的约束是一次只放行一个作业，不是进程/容器沙箱，也不从宿主强杀或定时取消在途作业。实际运行仍须配齐各户独立的 Storage 权限、可信离线 launchers、OS 强制无网络出口、私有临时目录及硬资源/作业清理限制。常驻共享 GPU、正式 split-UID socket 接线与目标整栈、`--watch` 就绪租约、真实录音与正式切换均未在此入口验收；上文 mapped 实现与本地验证不改变这一发布边界。停止时只向调度器发信号；不能把它交给会自动强杀整组在途进程的停止策略。

[正式切换与验收](production-cutover.md) · [多用户设计](../../docs/design/multiuser.md) · [模块开发指南](../../docs/modules/third-party-module.md) · [隔离验证](../../ai-docs/verification.md)
