---
audience: human
doc-type: guide
---

# ear-c32-clean：私有目标准备与单次集成交接

## 结论

已生成精确源码制品和全新的私有数据库、账号目录、API 容器及六项 mapped assembly。**不是完整目标栈验收成功，也未正式上线。** API 仅通过私有 UDS 提供服务；管理员以自己账号的凭据创建了新用户 `cleancheck`，新用户通过 HTTP 请求初始化，目前为 `pending`。没有运行动态 worker，没有完成上传→提取→笔记。

本轮选择现有 mapped backend：同 UID `managed_runtime/provision_local` 的业务链更短，但 API 无宿主权限时仍需要重新验证共享目录、数据库及网络视图；mapped 已有 Storage UDS、角色 UID、目录发布和 worker 入口。本轮不再为同 UID 路径重造隔离实现，不导入 existing/retained 账号或数据。

## 实际目标文件和资源

目标机为 `vm-octopus`，以下路径均为目标机绝对路径：

- 根目录：`/home/aytony/ear-c32-clean`，1000:1000 / 0700。
- 冻结源码和 rootfs：`/home/aytony/ear-c32-clean/release-5f1aa7131b66e8e6/`。
- rootfs 源码 hash：`5f1aa7131b66e8e65b518929273bc058efbaa01fa4b2108eeb1f6cbe78cae791`。
- rootfs manifest hash：`cd6f037c5140a2ee31e01f6e9282bfe118ada63351fbf1375fe5af1c24b367e9`；最终重验 2197 个条目。
- API image：`ear-c32-clean:5f1aa7131b66e8e6`，ID `sha256:3f4ea8c68e01a93a1329f155ef5db65e264f5b0401f549510da2d0100960577e`。
- 新容器：`ear-c32-clean-api`、`ear-c32-clean-postgres`；新网络 `ear-c32-clean-db-net`。
- PostgreSQL：`127.0.0.1:52329`，版本 17.11；查询时只有初始化系统数据库 postgres，没有用户 lane 数据库。
- API UDS：宿主 `mapped/api-run/api.sock`；容器 `/ear-c32/api-run/api.sock`。API `network=none`，没有发布 TCP 端口。
- 宿主控制：`host/inventory.json`、`host/assembly.json`、`host/binding.json`、`host/lanes/`、`host/slot/`。
- API 目录：`mapped/{directory,registry,resources,policy,api-config,api-run}`。
- PostgreSQL 独立目录：`postgres-data/`；无旧卷引用。`storage-sockets/` 是新的 Storage UDS 根。
- `receipt/` 为 0700，所有回执文件 0600，包括 `prepared.json`、`acceptance.json`、`api-view-trace.json`、`final-verification.json`、本地测试日志。

源码以 49e43b9 为基线，包含冻结时主线尚未提交的 managed-only/fresh 改动；不能将该制品标成纯 49e43b9。`release-*/source-manifest.json` 固定完整快照，`rootfs.manifest.json` 固定打包运行时源码与依赖。依赖复用 `/var/tmp/ear-python-exec.X6vGMTjv/deps`，重新计算源码 hash；没有下载、pip、pull 或生产容器导出。

冻结源码中的初版 installer 不等于最终工作树 installer：同一准备过程中修正了模型 allowlist（该验证器要求 HTTPS；最终为 `https://synthetic.invalid/v1`），并将 inventory 默认关闭、修正宿主 CLI 的 Python 参数。没有覆盖已冻结 source/rootfs；最终 helper 副本与 hash 在 `candidate/final-helpers/`。合成模型服务器尚未启动，不能把 `.invalid` 配置说成模型验收。

## UID/GID 与权限

| 角色 | 容器/namespace UID:GID | 宿主 UID:GID | 状态 |
|---|---|---|---|
| 宿主 provisioner、Storage supervisor | 宿主进程 | 1000:1000 | 尚未启动 |
| API | 10001:10001 | 110000:110000 | 私有 UDS 运行中 |
| mapped directory/layout/gateway/extraction/recording | 10001:10001 | 110000:110000 | assembly 已生成；后台未启动 |
| PostgreSQL | 70:70 | 100069:100069 | 新私有实例运行中 |
| 动态 NATS | 0:0 | 1000:1000 | image 已固定；未创建 lane broker |

UID/GID map 固定为 `0 1000 1; 1 100000 65536`。mapped 目录 110000:110000 / 0700，配置 0600；API 不挂载宿主控制、数据库管理员凭据、Docker socket、用户 systemd bus 或 bootstrap 凭据目录。Storage socket 根为 1000:1000 / 0710，仅给 110000 traverse-only ACL。API 为只读 rootfs、cap-drop ALL、NoNewPrivileges=1。

管理员只有 `owner` 的 AccountDirectory 凭据，没有另发 admin token。秘密不在本文或终端输出：宿主提取副本在 `receipt/owner-credential.json`，1000:1000 / 0600；初始副本在 `mapped/bootstrap/owner.json`，110000:110000 / 0600；验收用户凭据在 `mapped/api-run/cleancheck-credential.json`，110000:110000 / 0600。

## 本轮真实验收

- 本地针对新部署文件、managed-only API、mapped runtime 和 layout：182 passed（一个依赖弃用警告）。这些是本地工作树测试，不等同于部署快照完整回归。
- 新 PostgreSQL 可连接、系统数据库为空业务状态。
- 私有 UDS API 健康、匿名拒绝、owner 自身凭据管理成功。
- HTTP 创建 `cleancheck` 成功、本人 HTTP 初始化请求返回 pending；普通用户管理账号返回 403。
- API 无网络/无端口发布；rootfs 全清单和模式重验成功。
- 前置捕获的 17 个运行中旧容器仍为相同 ID，运行中且启动时间未晚于准备开始；18186 监听地址保持不变，18286/18386 均未监听。没有修改旧卷/配置、停止旧服务、运行真实模型或访问 GPU。

## 明确阻塞与停止点

1. **实际 API-view 失败**：Rootless Docker 为 `--user=10001:10001` 加上补充组 `Groups: 10001`（宿主为 110000）。冻结代码 `octopus_mapped_runtime.py:380` 的 `_process` 要求 `not fields['Groups'].split()`，因此拒绝。UID/GID、零 capabilities、NNP 本身匹配。跟踪只记录文件/函数/行号，未输出 credentials。没有绕过、放宽检查或更改保护。
2. **没有 clean 专属的已验证 OS 出站/Docker TCP 排除策略**。assembly 的 `trusted_network_no_docker=True` 是格式要求/操作员声明，不是已验证的网络策略；不得据此启动。API 本身已有 `network=none`，但 mapped helpers 保留宿主 netns。
3. **合成录音不能直接接入当前固定路径**：backend `_assembly()` 使用 launcher `_RECORDING_BINDS`，固定源为 `/run/user/1000/ear-native-recording/{d,r}`。本轮未绑定或调用旧 native sockets，未构建新合成 decode/recognize 服务。
4. `SmokeLock` 仍固定引用旧 `fresh/.offline-gpu-smoke.lock`。只读取了 inode 元数据供 binding，未获取/重置该锁；GPU/锁所有权交接由主线负责。

因此 `host/inventory.json` 最终为 `enabled:false`，未安装常驻 runtime unit。没有动态 lane PostgreSQL/NATS/Storage/Gateway、没有真实动态 worker、没有浏览器端上传和笔记验收。按一次目标集成迭代边界保留全部新状态，不再次扩展框架或反复试部署。

## 启动命令与主线 remaining

私有 API 当前已启动。若只需恢复这个相同容器，可执行：

```sh
ssh vm-octopus /home/aytony/ear-c32-clean/start-private-api.sh
```

当前关闭的 runtime 完整命令保存在目标 `runtime-command.txt`。其形式为：

```sh
/home/aytony/ear-c32-clean/release-5f1aa7131b66e8e6/rootfs/usr/bin/python3 -E -s -B \
  /home/aytony/ear-c32-clean/release-5f1aa7131b66e8e6/source/deploy/account-runtime/octopus_mapped_runtime.py \
  --installation-mode fresh --mapped \
  --config /home/aytony/ear-c32-clean/host/inventory.json \
  --assembly /home/aytony/ear-c32-clean/host/assembly.json \
  --binding /home/aytony/ear-c32-clean/host/binding.json \
  --slot-directory /home/aytony/ear-c32-clean/host/slot --serve
```

**不要只把 enabled 改为 true 就启动。** 主线先解决实际补充组与 verifier 的不一致，完成 clean 的网络策略和合成识别/模型链，重新冻结涉及源码及 image/binding/assembly，才执行一次完整自助初始化→上传→笔记验证。正式 GPU 交接、旧服务停用、18186 最终切换和集群运维记录同步仍由主线协调。

没有 git add/commit/merge/push，未编辑 AGENTS、既有用户数据或保护检查。这里只新增 `deploy/clean-install/` 文件；他人的 fresh API/runtime 工作树改动保持原样。
