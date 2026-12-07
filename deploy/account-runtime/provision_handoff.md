---
audience: human
doc-type: guide
---

# 受管账号初始化：Linux 宿主配置

`provision_accounts.py` consumes the managed account directory's pending requests. It does not accept request bodies, login bearers, per-user commands, volumes, endpoints, or secrets from the API. The host inventory is fixed for all lanes. The default inventory (`{"version":1}`) is off and does not open the account directory, PostgreSQL, Docker or systemd.

## One host inventory

Use an installed Ear Python environment on Linux and an **owner-only 0600** JSON file in a **0700** directory. Pre-create four canonical, disjoint, owner-only 0700 roots: the account directory's parent, the published runtime registry, the private runtime resources root, and the existing `account_module_settings_directory` (policy root). Use the same public origin and model allowlist as the API. Do not mount the credentials or any of these roots into an untrusted process. Use a **disposable, dedicated loopback** PostgreSQL 17+ cluster in development; never point this at an existing data cluster. Use a local, pinned NATS 2.11 image ID, no pulling. The default runner uses only the local Docker socket and `systemd --user`.

```json
{
  "version": 1,
  "enabled": true,
  "inventory": {
    "account_directory_file": "/private/ear-c32/identities/accounts.json",
    "managed_runtime_directory": "/private/ear-c32/published",
    "managed_runtime_resources_directory": "/private/ear-c32/resources",
    "policy_root": "/private/ear-c32/policy",
    "public_origin": "http://127.0.0.1:8787",
    "postgres_admin_dsn": "host=127.0.0.1 port=15432 dbname=postgres user=postgres password=REPLACE",
    "nats_image": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "approved_model_base_urls": ["https://models.example.test/v1"],
    "recording": {
      "adapter_version": "ear-native/0.1.0+fixture",
      "launcher_argv": ["/trusted/path/to/fixed-offline-launcher"],
      "ffmpeg_path": "/usr/bin/ffmpeg",
      "ffprobe_path": "/usr/bin/ffprobe"
    },
    "max_lanes": 8
  }
}
```

## 宿主只安装一次

预先建立同级的 `slot` 私有 `0700` 目录；使用 `managed_dispatch.py --config /path/to/inventory.json --slot-directory /path/to/slot --init` 初始化一次。之后由同一个受信本机服务运行 `managed_runtime.py --config /path/to/inventory.json --slot-directory /path/to/slot --serve`。一次性检查可用 `--once`；常驻服务运行时不要并行运行独立预置器、录音 worker 或提取 worker。用户只需在网页点初始化，不需要知道目录、运行容器或工作令牌。

常驻服务在账号目录上持有单实例锁，复用绑定和轮转游标；重启后验证现有数据库、已绑定身份、NATS 容器和消费者，再恢复已知前提。丢失的消费者或可能已成功的凭据签发不会自动重建。`retry` 只重试同一规划下的暂态故障；未知初始化效果在可写目录中标为 `blocked`。关闭宿主服务只向其主进程发 SIGTERM，等待已准入工作退出；已有 lane 服务和所有历史保留。停用账号后，录音授权在最后一次私有管道授权前复核；提取轮询和领取各自重新授权，已经获得许可的操作可以完成。不恢复旧水位、不自动重跑未知录音、不删用户数据。

可选 `materials_policy_file` 放在独立的受信 `0700` 父目录下，权限 `0600`。使用现行材料策略声明来源、类型、版本和目标。初始化为每户绑定公共 Intake 的私有 SQLite inbox、配对存储和处理范围；安装的可信调用方使用 `provision_materials.bind_materials_ingress` / `bind_materials_worker`，不为图片或每个账号额外创建消息服务。不提供新的公开手机路由，不运行通用 OCR。安装或改变策略必须考虑已有 inventory 指纹，不会替现有账号重建收件。

## 新账号的人物和地点归属（可选）

受信宿主可在 `HostConfig` 顶层提供 `fresh_attribution` 对象，显式填写目标环境校准的 `cosine_threshold`（−1 至 1）和 `gps_threshold_m`（正数）。缺省不开启；账号请求、模块清单和用户上传均不能设置它。这不启用语音识别、位置采集或补扫。新账号计划和备用库锁定该选择。此选项控制新账号的归属凭据和调度，不选择库的归属格式：未设置阈值的新账号同样使用分域库。旧统一归属库不受支持；校验失败应保留旧资源并另建新库，不补发凭据、不自动清理。

启用 `fresh_attribution` 时，宿主为分域新库单独签发 `recording_attribution` 和 `location_attribution`，在账号发布前为两者分别绑定持久消费者和事务日志。受信的 `managed_runtime.py` 在原有串行循环内按实际账号状态工作，每户每轮两侧各最多取一条，不新增常驻进程或 GPU 配额。未归属的备用槽不领取；不复用录音采集器、API或其他账号的令牌。停用或移除账号后不允许新轮询，已准入的操作可以完成；关闭宿主选项并重启后停止调度，但不删除历史、积压和身份。恢复时参数须与实体计划匹配。不要重建缺失的身份、消息消费者或日志来消除错误。上传开关不是这个后台消费者的开关。

非 C32 的单账号空库可分别运行 `ear-storage bootstrap-core` 与 `ear-storage init-core-identities --output <新的绝对私有输出文件>`（数据库连接与管理身份的顺序见[存储部署](../../modules/core/storage/ai-docs/deployment.md)）。为两侧准备不同的 `0600` 私有 JSON（UID 10001）：`module` 与 `consumer` 都填各自的上述身份，`storage_url` 指向该账号 Storage，`storage_token` 取本侧凭据，`state_dir` 填 `/state`，`journal_namespace` 取各自稳定的命名空间；人物侧只给声纹阈值，地点侧只给 GPS 阈值。将两份文件路径分别绑定 `EAR_RECORDING_ATTRIBUTION_CONFIG_FILE`、`EAR_LOCATION_ATTRIBUTION_CONFIG_FILE`，用[分域 overlay](../compose.split-attribution.yaml)与基础 Compose 组合，显式选 `--profile split-attribution`。这两个服务不共享凭据或卷；各消费者均应在首次接入该账号材料之前就绪。这不是针对已写入数据库的在线升级方式。

## 空闲开通与计时

默认仍在用户点击后为该户创建资源。仅在显式开启的受管部署上，可将耗时从用户请求移到实例空闲期：

- `standby_database: true`（HostConfig 顶层）只预备一份不属于任何用户的 PostgreSQL 库、独立角色与默认规则；`standby_db.py --fill` 用于补货。后端仍在点击后启动 Storage、Gateway 和消息队列。不能把“库已准备好”当作“用户已开通”。
- `standby_slot: true` 是完整运行槽模式。只有受信宿主可以准备和核验匿名槽。它没有登录凭据、没有业务数据，对账号列表不可见，不领取任何账号的业务任务；它有自己的库、队列、目录、Storage 和 Gateway。用户用自己的凭据提交空对象，不能选择物理槽。API 只在有当前有效的宿主供给、描述符匹配、实际受保护的 Storage 套接字可用时，才把槽永久绑定给一个账号。管理员停用、移除或轮换凭据不会将已绑定的环境还给空闲池。已有账号的目录和已发布数据不改名。
- 逻辑账号和物理环境均不按户数设限。旧 inventory 的 `max_lanes` 仅为兼容既有 plan 指纹保留，不要改写其值来扩容。开通仍由受信宿主串行执行；只保留一个未分配的完整预热槽。点击时若已有未领取槽但尚在准备、租约过期或无法通过验证，返回可重试的 `503 standby_slot_unavailable`，不伪报就绪；没有储备时仍走冷开通。首次部署、资源耗尽、服务故障及接连开通不享有与空闲且准备完成时相同的延迟。

账号目录仍有 1 MiB 私有文件字节预算；按实际序列化大小为每个已准入账号预留撤权及修订号空间，不能用满预算阻止停用。调度快照、待处理列表和槽绑定按页传输，完整视图校验后才进入调度；读到变化中的分页则丢弃整次扫描重新核对，而不是截掉末尾账号。每个请求、帧、身份认证、资源证明、端口唯一性和在途工作门控保持独立。

首次预备完整槽后，账号目录会包含私有 `slots`，原来的严格解析器不能读取它。API、目录助手、调度器和探针应从同一候选制品切换。需要停止继续备槽时使用仍能读取该映射的版本并关闭补货；这不是切回原冷开通的开关。若还有已准备但停发租约的无主槽，新的初始化会明确暂不可用，须恢复可信宿主续租或人工核查后处理。不得删除 slots、把物理目录改名、用旧账号目录覆盖已生效的撤权，或宣称旧二进制可无损回退。

测量应在同一账号、同一页面，从实际点击计时到页面进入个人功能，并以该户第一次真实写入及读回确认；还应验证另一账号读同一对象被拒绝。单报 200/202、规划文件的时间戳或只测本机单 UID 均不能作为现场开通耗时。

## 管理员清除独占在线数据

「停用」和旧的「永久移除账号」都不会触发清理。只有管理员在账号管理页选择「删除用户并清除数据」、核对目标并确认后，才登记该户的清理请求。新访问被拒绝，已准入的操作先排空。页面的待清理、失败和已完成分别对应宿主尚未确认、需要核查并显式重试、独占在线资源已验证不存在；列表里的不可复用标识不是可登录账号。共享数据库服务、模型和备份不随单户清除。

**发布必须配套。** 先部署并核查与实际代次匹配的 API、设备侧车、目录与映射助手、宿主执行器；确认旧写者已经排空，服务和各挂载仍指向同一实例。托管 API 仅在显式开启 `EAR_API_ACCOUNT_PURGE=1` 时提供入口；完整 fresh mapped 宿主用 `--mapped --serve --installation-mode fresh --account-purge` 消费请求（原有固定配置、绑定及 slot 参数仍必需）。不能仅换网页、只改配置数字，或让宿主在只读预检期间启动真实清理。没有证明全部资源归属、设备状态或服务关闭结果时保持未完成，不能手改状态、删目录或恢复旧账号快照来消除错误。

单户清理也有运行边界，不是新的用户数上限：宿主控制树的证明文件最多 4 MiB，单树最多 32768 个条目；映射侧清单最多 16 MiB、131072 个条目。遇到超限、部分建户缺少关键收据、关闭结果不明、无法证明归属的目录或其他写者时，应保留撤权状态，核查该户资源后再重试或作专项回收。切勿截断清单、把失败改成完成，或复制其他账号的收据。

## API and E2E seam

- The only API publication is `<managed_runtime_directory>/<subject>.json` (0600), with `{version: 1, account: <ear_api.config.Settings input>, model_profile_file: <absolute path>}`. The binding contains a generated placeholder API token that is **never issued** and must not authenticate anywhere. Directory credentials and the current lifecycle remain authoritative. A descriptor may be visible before `finish_initialization` returns (or after an interrupted run). API and dispatch must gate on `active` **and** `ready`, not file existence. The last host recheck and the directory CAS are not a cross-file transaction.
- Under `<managed_runtime_resources_directory>/<subject>/`, `spool/` is the stock recording intake with an armed watermark. `model-profile/profile.json` is initially **absent** (unconfigured), and its private parent is ready for the API's atomic updates. It is never seeded with a model key or copied from another account. Default-off policy is projected to `worker-policy/`; `runtime.json` is the stock `RuntimeLane` input.
- `recording.json` is the stock `ear-native-worker` configuration; `extraction.json` is the stock `tools/mvp_worker.py` configuration. The backend checks recording publish identity, Storage readiness, gateway access, and registers the exact stock extraction consumer without fetching. The provisioner starts Storage, Gateway and Outbox Relay; the separate host service dispatches the native slot and bounded extraction ticks. A managed lane gets its own no-action notes rule and a manual-only recording profile without fixed windows. No worker overrides can come from the initialization endpoint. The supplied launcher is an operator assertion of offline isolation; this provisioner validates its config but does not run it or enforce an OS sandbox.
- `reconcile_once(config, directory, backend)` is importable from this directory. `LocalLaneBackend(inventory, services=...)` can take a **trusted** `Callable[[Lane], None]` that starts the stock services instead of using systemd (e.g. a test-owned subprocess), using `provision_lane.py <lane-root>`. The same backend still performs real PostgreSQL/JetStream work and validates HTTP and consumer readiness. `LaneBackend` is a trusted code interface, not a serialized plugin or shell option.

## Octopus 的 Rootless JetStream

`nats_docker_mode` 未设置时沿用固定系统 Docker。`octopus-rootless` 是显式宿主选项：只使用 Octopus 的指定本机 Rootless 客户端和套接字，不读取 Docker 环境覆盖。每户 NATS 使用各自核验的 Docker 网络和专用身份，只在宿主回环发布。两个独立合成 broker 已在目标 daemon 验证消息互不串用及重启后的持久性。`rootless-nats-test` 仍只供使用专用 daemon 的隔离测试，不能用于常规管理运行。

这里只验证了 JetStream 的部署边界。即使启用 `octopus-rootless`，正式 API 与宿主仍须把账号目录、策略、动态绑定、录音暂存、模型配置和 Storage 监听按职责分开，并在实际拓扑跑通一次新账号初始化、停用与恢复。单独启用 NATS 选项不构成正式发布。

## 既有账号迁移预检

`migrate_accounts.py --legacy-config /private/input/multiuser.json --stage-dir /private/staging/candidate --admin-subject <现有普通账号标识>` 默认只校验一份受保护的正式配置副本；加 `--stage` 才会写一个全新私有目录。明确选择系统管理员，不导入旧运维令牌为登录身份。工具保留两户原登录，在新目录中只保存其散列；Storage、GPS、收件路径、原模块状态不改。它不会启动任何服务或修改原配置。候选仍引用原有数据路径，不能直接当作合成环境启动。

可选 `--module-policy /private/input/policy.json` 接收一份经人工核对的 `0600` 快照，例如 `{"version":1,"enabled_by_subject":{"owner":["recording_upload","location_upload","activity_notes","sequential_records"],"member":["activity_notes","sequential_records"]}}`。必须明确列出两户；未列出的模块初始关闭，不能用一户的设置替另一户推断。只写新的账号策略根，不覆盖已有策略或修改 broker，更不启动 worker。发布时仍要在目标 API 命名空间验证账号、入口和历史回执；镜像回退不能越过已撤销的登录或角色变更，不可直接恢复旧的静态账号配置。

## 发布边界

这是一套隔离运行实现，不是正式切换工具。真实 Octopus 的 Docker、录音 launcher、跨 UID 挂载、系统重启和原有账号迁移仍须在该宿主验证。没有上线账号目录或迁移旧凭据；不把合成语音和提供者替身当作真实识别、上游模型或共享 GPU 验收。不要用真实用户库作为这里的初始化资源。
