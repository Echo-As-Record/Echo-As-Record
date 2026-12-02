---
audience: human
doc-type: guide
---

# 为既有模块配置独立账号运行空间

Ear 把同一份程序按账号绑定到不同的网络、文件卷、配置、凭据和事件服务。**已有 CLI 或 SDK 接口的模块继续按单用户运行，模块代码不用收 `user_id`。** 模块配置中相同的容器内目录名（如 `/state` 或 `/archive`）在不同账号挂到不同的卷。公共模型权重可以只读挂载；个人词表、声纹、缓存及输出使用私有卷。

本目录交付受信部署方使用的 Compose 配置生成器和模板。生成器检查配置和已存在的资源，不创建数据库、签发凭据、启停服务或迁移数据。配置模板中重复的十六进制镜像 ID 是占位值，必须替换。生产配置留在仓库之外。

## 网页自助初始化（C32，可选）

[受管账号初始化](provision_handoff.md)提供独立的受信宿主服务，读取已认证用户的初始化请求，自动准备新账号的资源和手动录音提取路径，不由网页执行部署命令。这是可选的新运行方式；下文的 Compose 生成器和既有部署保持原样。

## 定义一次，按账号绑定

- `profiles` 定义共享的本地镜像 ID、原入口命令、内存/CPU、容器路径和所需配置名。`{"secret":"worker-config.json"}` 展开成容器内路径；`{"mount":"state"}` 展开成已声明的挂载点。镜像中的固定程序路径用 `{"image_path":"/app/worker.py"}`。
- `resources` 定义宿主上的已存在网络和卷。私有资源有一个账号所有者；同一账号的生产者和消费者可显式共用一个卷槽。同一资源不能同时声明成私有与共享。`assets` 只用于经审核的公共文件，一律只读。
- `accounts` 为各账号选择 profile，绑定账号独有的卷、网络和变量引用。变量名为 `EAR_ACCOUNT_<账号的部署别名>__<名称>`，其中别名的大写形式用 `_` 替换 `-`。它只存在于宿主配置，不是应用登录 ID 或业务字段。用户编辑的个人设置继续走「设置 → 模块设置与任务」；运营配置和凭据由部署方绑定。
- CLI 继续读取原来的 env 或 JSON 格式。`secrets` 的环境变量**指向文件**，Compose 只读挂载它。`environment` 对仅支持 env 的旧 CLI 保留兼容：这些值会进入容器环境，受信 Docker 运维可以读到。优先使用模块已有的私有文件入口。

[现有模块样例](existing-modules.example.json)为两个账号使用同一份 LibreChat 文件导入、旧 Ear 导入、录音、逆地理编码和三个现有 worker 配置。按当前部署裁剪，只保留已配置和验收的服务；此文件不是可直接启动所有模块的发布配置。

## 验证后再启动

1. 单独为各账号提供 Storage 入口、独立数据库以及最小权限的模块身份。需要订阅时，另配该账号的 Outbox/Relay/JetStream；当前隔离验收使用两个独立 JetStream 实例与各自的凭据。网络名、不同 URL 或前缀不能代替互拒验证。共用 PostgreSQL 管理员及 Docker 运维仍处于信任边界内。
2. 在选定的本地 Docker 上预配账号私有 internal bridge，关 IPv6，IPv4 gateway mode 为 `isolated`；网络与本地普通私有卷打 `ear.account=<部署别名>` 标签。经审核的本地公共卷使用 `ear.asset=shared-readonly`。将账号私有配置文件分别放在操作员私有根下的 `<别名>/`，宿主文件 `0600`，容器内所有者应符合原模块的检查；rootless 部署须核对容器 UID 映射。不要把单用户正式服务的卷、源凭据或入口用于预览。
3. 在部署机运行 `python3 deploy/account-runtime/render.py "$inventory" --check-secrets "$private_root" --check-docker > "$private_compose"`。对输出用本地 Compose `--env-file /dev/null` 和独立项目名做 `config --quiet` 验证。不要打印带凭据的解析结果。实际部署还要用各自凭据验证 Storage、源端和事件互拒；外部提供者和文件内容不能从 Compose 名称推断。
4. 以模块自己的就绪和端到端验收为准。相同材料 ID、记录 ID、请求 ID 和持久订阅名在两边应独立。若共享计算服务，它应由运维在私有边界之外独立部署，只有经过验证的调用入口和每任务上下文可用；本生成器不启动 GPU 或创建共享推理服务。

## 接入口径

- **活动与笔记、时序记录**：复用同一 Web/API 和已认证 Storage 绑定；读取 LibreChat 资料需配置本账号的可见范围。
- **LibreChat、旧 Ear**：原采集器和转换器保持单账号接线。账号来源、凭据、归档、游标和写入身份由宿主注入。旧 Ear 导入仍按指定录音显式执行；LibreChat 合成文件验证不代表真实账号出口已授权。
- **录音、位置**：原手机收件、材料分派和 worker 可按账号实例化。录音的专用发布权、持久水位与离线模型约束继续生效。首批验证使用合成识别和地图响应；手机配对路由、现有浏览器收件入口及正式共享推理分别验收。
- **归属、活动提取、依赖分析**：复用现有 worker 启动命令。每户单写者、消费身份、进度和状态目录独立；活动提取的模型网关需要该账号的 Storage 权限。通用事件隔离测试不等于三种业务 worker 已端到端上线。
- **人物记忆**：保留原服务和消费者接口；还没有受管常驻入口。由宿主接线运行，而不是让计算逻辑判断当前用户。

## 录音：宿主单槽调度（未接入正式服务）

`recording_slot.py` 是 Linux 宿主的单次调度入口，不改变 Compose 生成器、HTTP 收件就绪状态或录音 worker 的原有 `--once` / `--watch` 行为。它只启动同一受信 Python 环境中安装的 `ear-native-worker --scheduled-once`，不接受账号输入、任意命令、用户选定路径或 shell。只在已建立隔离的环境使用，先用合成数据验收；不要与处理同一 spool 或共享执行资源的旧 worker 同时运行。

- 在受信宿主的同一本地挂载内预置私有 `0700` 根目录、持久 `slot/` 和每户目录。根下 `recording-slot.json`（`0600`）只写 `{"lanes":["account-a","account-b"]}`；名称须与 `runtime.json` 的普通账号 `subject` 一致。每户有 `runtime.json`、`recording.json`（`0600`），以及 `spool/`、`scratch/`、`worker-policy/`（`0700`）。本入口拒绝根目录下的嵌套挂载、路径串用和重复 Storage Origin 或凭据；不支持把此布局自动转成已有容器卷。权威模块设置根在调度根之外，仅供宿主访问。
- `runtime.json` 沿用 `python -m ear_api.runtime_projection` 的账号绑定格式（无需采集命令）。`recording.json` 沿用[专用录音发布配置](../../modules/preprocessing/recording/ai-docs/recording-preprocess.md)，三个目录必须分别绑定本户 `spool/`、`scratch/`、`worker-policy/`。由运维独立确认每户 Storage 确实对应不同数据空间（不同 URL/凭据不能证明）、spool 已经过**独立、显式**的录音切换。调度器不代为切换。运行期间不得更换目录、挂载、可执行文件、固定启动器、模型资源或账号绑定。
- 在已安装本仓库 Python 包及升级后 worker 的受信环境中，运行 `python deploy/account-runtime/recording_slot.py --root "$private_root" --init` 仅初始化新槽一次，然后由运维按需调用同命令的 `--once`。各次调用共用同一 `slot/`，不要删除或替换其锁及状态；状态丢失需核对，不能当作新槽初始化。每次最多一个 worker、最多领取一个任务。投影失败不领单；worker 完成身份和可选离线 socket 检查后，宿主再次刷新并明确放行，旧文件即使还显示开启也不能放行。放行是单次决定，不和策略写入构成跨进程原子事务。已放行作业使用固定的录音配置，不因后续停用而取消；入口收到 SIGTERM/SIGINT 后不再放行新作业，等待已放行的 worker 退出。
- `idle` 表示没有领到作业；`claimed` 只表示处理过一个领取，不表示转录完成；`published` 表示已获可信发布回执且 worker 正常退出，不表示一定重新执行了识别。`commit_unknown` 或放行后的不确定结果持久阻塞所有账号。用 `--pending` 查询；**只有**确认旧 worker 及其离线执行已停止、且已核对进程、队列和权威提交结果后，才能手动 `--resolve <token>`。解槽不会修改或重放被阻塞的作业。

这里的约束是一次只放行一个作业，不是进程/容器沙箱，也不从宿主强杀或定时取消在途作业。实际运行仍须配齐各户独立的 Storage 权限、可信离线 launchers、OS 强制无网络出口、私有临时目录及硬资源/作业清理限制。常驻共享 GPU、现有 split-UID socket 接线、`--watch` 就绪租约、真实录音与正式切换均未验证或接入。停止时只向调度器发信号；不能把它交给会自动强杀整组在途进程的停止策略。

[正式切换与验收](production-cutover.md) · [多用户设计](../../docs/design/multiuser.md) · [模块开发指南](../../docs/modules/third-party-module.md) · [隔离验证](../../ai-docs/verification.md)
