---
audience: human
doc-type: guide
---

# Fresh resume：私有 API 预检交接（启动前）

## 范围与结论

本次仅刷新 ear-c32-clean 私有 API 和精确源码制品，随后执行无网络预检。不是正式部署，不启动 provision/runtime，不停止旧服务、不切换 18186、不录音、不调用模型或 GPU、不 stage/commit/push。源码实际位于 vm-remote 的 /home/aytony/projects/ear-managed-accounts，保留开始时的 fresh dirty 改动。现场在 vm-octopus:/home/aytony/ear-c32-clean。

## 已读与现状

已读仓库及冻结源码 AGENTS.md、上一轮 receipt/HANDOFF.md、candidate/final-helpers/HANDOFF.md。inventory.enabled=false 是上轮 hold，不是用户否决 fresh；但独立网络策略仍无可核验证据，不能直接开启。原 clean 私有 API 可停留作回退，数据库、账号目录和 newcleancheck/cleancheck 等现有账号全部保留。

## 改动

- API verifier 的宿主 /proc 检查仅允许补充组集合为空或 {110000}；容器内探针仅允许空或 {10001}。UID/GID 全部值、5 类 capability=0、NNP=1、GroupAdd 为空、只读根及挂载指纹不变。foreignGroup、主组混入 foreignGroup、hostGroup 均有拒绝测试。实际 Docker API 无权限清组，不增加 CAP_SETGID；mapped launcher 与 worker 的清组/空组要求不变。
- 新增 fresh `--provision-only`：保留所有 owner/slot、API view、reconcile、backend/readback/publication 核验，但不选择 recording/extraction/materials，不触碰 GPU 锁。unknown/retry 仍 degraded，未改 unknown 守卫。
- assembly 可以保存 `trusted_network_no_docker=false` 的 hold；任何真实 launcher admission 仍首先拒绝 false。API 新增 `preflight_no_network()`，仅在 Docker NetworkMode=none 且未发布端口时做完整 API 元数据核验；不替代正常 `ApiView()`，不授 helper 启动许可。
- prepare 默认不再虚假声明网络可信。refresh.py 只创建新 clean 私有 API 容器、封存精确源文件及 rootfs；更新 image/binding/assembly/runtime-command 后才停止原 clean API、启动新 clean API。不会删除旧容器、账号或数据库，不改 inventory.enabled。
- source hash 现在包含宿主 runtime/backend 和 fresh installer，避免只改 supervisor 却复用同名 release；完整 source-manifest.json 另列每个源文件摘要。

## 启动前测试

390 passed、2 skipped、1 warning：runtime、launcher、unknown、bundle、fresh layout、managed-only API、clean installer。两个 skipped 为显式 opt-in kernel/target exec；这些单测不代表目标 helper 或 ready。ruff 与 git diff --check 通过。

## 本轮明确允许的下一步

1. 将当前工作树受控源文件打包到新的 candidate 子目录；保留旧 candidate/source 与旧 release。
2. 在目标用该快照 refresh.py 构建并刷新私有 API；保持 inventory.enabled=false、trusted_network_no_docker=false。
3. 用新冻结代码执行 API-only no-network 预检；在 network=none 的独立短命容器调用真实 directory/unclaimed helpers，只返回生命周期或状态，不输出 secret。
4. 记录实际结果、旧容器指纹和正式监听不变。

## 完整 pending -> ready 的前置阻塞

本次未发现主线另 agent 提供的 clean 网络 guard 代码、HANDOFF 或实际 OS 策略证明。不能启动保留宿主 netns 的 mapped helpers/Gateway 并谎称网络隔离。网络 guard 交接到位后须重新冻结/更新绑定并完成真实 DB/NATS/Storage/Gateway 的 fresh reconcile；不能把 no-network helper 验证、disabled runtime 或合成 empty 状态描述为真实 ready。backend 仍登记固定旧 native socket 路径；provision-only 不调用 recording，但正式派工前必须另行解决新 recording 绑定。GPU 锁 busy 不应阻挡 provisioning，不能因此改 unknown 守卫。
