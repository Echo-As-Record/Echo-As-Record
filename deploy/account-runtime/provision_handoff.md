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

## API and E2E seam

- The only API publication is `<managed_runtime_directory>/<subject>.json` (0600), with `{version: 1, account: <ear_api.config.Settings input>, model_profile_file: <absolute path>}`. The binding contains a generated placeholder API token that is **never issued** and must not authenticate anywhere. Directory credentials and the current lifecycle remain authoritative. A descriptor may be visible before `finish_initialization` returns (or after an interrupted run). API and dispatch must gate on `active` **and** `ready`, not file existence. The last host recheck and the directory CAS are not a cross-file transaction.
- Under `<managed_runtime_resources_directory>/<subject>/`, `spool/` is the stock recording intake with an armed watermark. `model-profile/profile.json` is initially **absent** (unconfigured), and its private parent is ready for the API's atomic updates. It is never seeded with a model key or copied from another account. Default-off policy is projected to `worker-policy/`; `runtime.json` is the stock `RuntimeLane` input.
- `recording.json` is the stock `ear-native-worker` configuration; `extraction.json` is the stock `tools/mvp_worker.py` configuration. The backend checks recording publish identity, Storage readiness, gateway access, and registers the exact stock extraction consumer without fetching. The provisioner starts Storage, Gateway and Outbox Relay; the separate host service dispatches the native slot and bounded extraction ticks. A managed lane gets its own no-action notes rule and a manual-only recording profile without fixed windows. No worker overrides can come from the initialization endpoint. The supplied launcher is an operator assertion of offline isolation; this provisioner validates its config but does not run it or enforce an OS sandbox.
- `reconcile_once(config, directory, backend)` is importable from this directory. `LocalLaneBackend(inventory, services=...)` can take a **trusted** `Callable[[Lane], None]` that starts the stock services instead of using systemd (e.g. a test-owned subprocess), using `provision_lane.py <lane-root>`. The same backend still performs real PostgreSQL/JetStream work and validates HTTP and consumer readiness. `LaneBackend` is a trusted code interface, not a serialized plugin or shell option.

## 发布边界

这是一套隔离运行实现，不是正式切换工具。真实 Octopus 的 Docker、录音 launcher、跨 UID 挂载、系统重启和原有账号迁移仍须在该宿主验证。没有上线账号目录或迁移旧凭据；不把合成语音和提供者替身当作真实识别、上游模型或共享 GPU 验收。不要用真实用户库作为这里的初始化资源。
