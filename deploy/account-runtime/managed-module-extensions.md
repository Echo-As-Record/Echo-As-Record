---
audience: human
doc-type: guide
based-on: managed_runtime.Runtime、managed_module_tick、正式多用户模块准入与材料领取接口；隔离调度接线和真实 Linux 对端测试
---

# 为受管账号接入新模块的被动 worker

本入口用于**受信、另行安装**的 Linux 模块包。由服务管理器按账号与模块启动一个专用低权限进程，由既有 mapped 调度器在原 owner lock 内请求它执行一次工作。不是插件沙箱，也不是把任意 Python 命令交给网页。安装、允许模块、授予工作身份、用户启用、运行服务是不同的步骤。未配置本功能时，原录音、提取与账号初始化路径保持不变。

## 拓扑和配置

1. 先为正式 API 安装受信包、声明部署授权及材料来源/路由。在 API 的 `managed_module_workers` 为每个 `(subject,module_id)` 配两份**不同**的窄权限凭据：`permit_only:true` 仅给宿主，`permit_only:false` 仅给该包的独立进程。不要使用普通用户、管理员或供应商密钥。这两个字段必须由部署分发为不同的 43 字符 URL-safe 随机值。对应账号必须 active/ready、自身启用该模块且依赖有效。仅有包或凭据不会启动任务。
2. 在私有 `HOST_CONFIG` 的顶层设置 `module_extensions.bindings`。每项字段为 `subject`、`module_id`、`socket_path`、`worker_uid`、`permit_token`。`permit_token` **仅取 permit_only 的值**；`worker_uid` 是**宿主命名空间的实际 UID**，不得用宿主、API 或其他账号/模块的执行身份。该设置独立于原账号的冻结 inventory 指纹；不要向原 `materials_policy_file` 填写共享卷或重写既有账号计划。普通本地旧布局的 `materials_policy_file` 仍禁止接到 mapped 布局。
3. 仅对**全新且已核实无未知任务**的部署，在宿主停机维护窗口、以调度器身份显式初始化一次：

   ```sh
   python managed_module_tick.py --init-new-ledger /absolute/host-control-parent
   ```

   参数是宿主 `inventory.managed_runtime_resources_directory` 的父目录，即原 owner lock 所在的 `0700` 私有目录。此操作不能覆盖账本。缺失、损坏或留有 pending 的已有账本不能当成新装。添加/移除绑定不需重新初始化。账本不要挂进任何 worker。
4. 给每个包身份单独的隔离进程、私有 `0700` 配置根、受限的网络/Storage 权限和独占的运行目录。worker 的 `0600` JSON 只含 `subject`、`module_id`、`api_origin`（本命名空间可信的 `http://127.0.0.1:PORT`）、`socket_path`、`scheduler_uid`（worker 命名空间看到的对端 UID）、`worker_token`。不要给它宿主令牌、其他账号 Storage、Docker、GPU、原始收件卷或全站目录。跨命名空间部署须由运维提供可信的回环转发与准确 UID 映射；本入口不会配置网络、转发或防火墙。宿主端 `public_origin` 须为可信完整正式实例的回环地址，不追随重定向或代理。
5. 专用 socket 的父目录必须由 worker 所有且不可由组/其他人写；例如 `0750`、组为允许调度器访问的专用 GID。正式 CLI 在导入包前检查 `NoNewPrivileges=yes`、空 capability bounding/ambient/effective/inheritable/permitted sets，以及无附加外部组；应在服务单元设置 `CapabilityBoundingSet=` 和 `AmbientCapabilities=`。配置其非零有效 GID/目录权限，使 worker 能创建、宿主能连接 `0660` socket。每个绑定一个路径，双方检查内核 `SO_PEERCRED`，不同绑定不得复用 worker UID。限制包只能访问自己业务所需的挂载、账号凭据和出站目标；UID 检查不替代容器/服务的网络、挂载和资源隔离。启动一个包自己安装的固定入口：

   ```sh
   python /trusted/deploy/account-runtime/managed_module_tick.py \
     --serve-config /run/ear-private/worker.json --handler installed_package.worker:tick
   ```

   `tick(cfg,ticket)` 是部署方审核的同步包函数（包在该 worker 环境中安装）。函数用模块的 scoped token 和 `{"ticket":ticket}` 调用正式材料 claim，只领取一次；有任务则产生结果并按协议 complete 后返回 `done`，无任务返回 `idle`。不能从用户输入选择 callable、路径或宿主命令；不能把用户正文、密钥或 ticket 打进日志；不确定是否提交就抛错，不返回成功。签名票据绑定账号、模块、随机操作号和 60 秒到期时间；在接收方只准使用一次，不能拿长期 worker 凭据绕过调度器领料。结果写入仍由有权限的模块身份负责，不让宿主代写。

## 停用、卸载与不确定结果

- 调度器先确认当前账号通过 mapped 生命周期与已发布服务的验证，再按绑定的主体/模块调用正式 `GET /v1/module-worker/permit`。只有精确身份和 `enabled:true` 才会触达 worker；worker 在接手时再次检查、正式认领端再次鉴权。常驻模式先跑原有录音/提取，再从就绪账号按主体和模块公平轮转，每轮最多唤醒一个；拒绝、离线或未知也会推进游标。单次显式 `--once` 则对每个就绪绑定各检查一次，避免重复执行 `--once` 总是只选第一项。宿主串行等待每个已发出的终态回执，默认最多 30 秒：该入口适合有界的一步工作，不适合在唯一调度回路无限等待。不要把服务自身的 accept 循环改成轮询 Inbox 的第二个调度器。
- 人员停用/撤消后不能新增准入；已经领取的工作有独立结果协议。卸载前先撤收件路由（或明确选择保留积压），停止新准入并排空，核对下游和状态，保留原结果与未知，再协调移除包与绑定，受控重启。默认不会为此回放历史。
- 请求发出前，宿主记录持久的 `(subject,module_id,operation)`。超时、断连、含糊的响应、进程崩溃会留下该绑定的 `unknown`；其他绑定不会被这个条目自动解锁或重试。重启/重装时仍使用同一账本。遇到 unknown 必须核对原 module 进程、具体 claim、Storage 业务提交、complete 和原票据；账本不是业务去重的替身。**本接口未提供自动恢复或一键清除操作；不能删账本、换主体或复制结果来处理未知。** 正常回执只含身份、操作号和状态，不回传签名、凭据或业务内容。
- legacy 与 mapped 底座严格分开。调度接线测试用实际单调度框架和生命周期、替身后端就绪证据；Linux 内核测试使用 userns 的独立非零 UID、真实 AF_UNIX 和写后断连。它们不是目标机整栈、新冷启动或真实模型证明。

```sh
EAR_RUN_MODULE_PEER_TESTS=1 uv run pytest -q deploy/account-runtime/test_managed_module_tick.py deploy/account-runtime/test_mapped_runtime.py
```

内核测试需要 Linux 的非特权 userns/subuid/subgid 和 util-linux 的 `unshare --map-auto`；不开开关时会明确跳过对应测试。不因测试平台缺权限而降低生产 UID、目录或锁的校验。
