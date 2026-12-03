---
audience: ai
doc-type: guide
based-on: 本次限范围 mapped 离线 shim 授权、现有 launcher/recording 与 stock offline 实现和合成测试
---

# C32 fixed mapped offline shim

固定客户端入口、三个 wrapper 的生成器与测试已实现；当前 mapped runtime/backend
已把 recording 绑定到这些固定路径，launcher 提供两个精确 socket 目录 bind。
这不代表 wrappers 已装入目标 release 或正式 listener 已验收。安装目标是经审核的
release rootfs，不是 socket bind 内的代码；本说明不授权部署或启停服务。
完整启动接口、两户原位升级缺口和发布步骤见 [mapped runtime handoff](../deploy/account-runtime/mapped_uid_handoff.md)。

- [固定入口](../deploy/account-runtime/octopus_mapped_offline.py)
- [测试](../deploy/account-runtime/test_octopus_mapped_offline.py)
- [原协议客户端](../tools/ear_recording_offline.py)
- [现有 launcher](../deploy/account-runtime/octopus_mapped_launcher.py)
- [现有 recording gate](../deploy/account-runtime/octopus_mapped_recording.py)

## 身份证明，不开放 /proc/sys

每个 shim 都核对完整 UID/GID map 为 `0 1000 1; 1 100000 65536`，
以及自身 real/effective/saved UID/GID 都为 10001、附加组为空。
因此 namespace 0 对应 host 1000，namespace 10001 对应 host 110000。

真实 procfs 根 inode 属于 initial namespace 的 UID/GID 0；host 0 不在这套 map 内，
所以 `/proc` 的 stat 所有者给出实际 overflow UID/GID。入口先验证 `/proc` 是完整的
procfs 根（mountinfo root `/`、fs type、设备号、inode 1、`subset=pid`、只读及
nosuid/nodev/noexec），拒绝 `/proc` 下的覆盖挂载，再证明两个 sentinel 都不是 expected 0。
既不假定 sentinel 永远是 65534，也不以「0 出现在 map 中」冒充 non-sentinel 证明。
证据缺失或不匹配时拒绝，不退回 stock 的同 UID 模式。

入口只适用于现有可信 launcher 建立的真实 procfs 和固定 host 映射，不是任意不可信
user namespace 的认证器；宿主须保持 mapping/overflow policy 和 immutable bundle 稳定。

适配器在独立、单线程 shim 进程里替换 stock 的两个身份检查函数，调用原 `_client_call`，
然后恢复函数。参数白名单、EAO1 framing、输入输出上限、deadline、取消和返回码均沿用 stock。
它在**实际请求连接发送任何字节前**重新检查 sentinel 和 `SO_PEERCRED == (uid=0,gid=0)`；
允许不可见宿主 listener 的 PID 为 0。recording gate 的空连接预检不能替代这一步。

## 生成到未发布的 release staging（示例命令，非部署）

由 host UID/GID 1000 在仓库根执行。`RELEASE_ROOT` 必须是新建、未在使用且受信的
staging rootfs；不要指向当前 release，不要在运行期间替换 bundle。
以下只说明如何打包；本任务没有向任何正式 release 安装。

```sh
: "${RELEASE_ROOT:?设置未发布的绝对 staging rootfs 路径}"
install -d -m 0755 "$RELEASE_ROOT/opt/ear-c32/offline"
install -m 0644 deploy/account-runtime/octopus_mapped_offline.py \
  tools/ear_recording_offline.py "$RELEASE_ROOT/opt/ear-c32/"
python3 -I -B deploy/account-runtime/octopus_mapped_offline.py \
  install-shims "$RELEASE_ROOT/opt/ear-c32/offline"
```

生成器拒绝覆盖已有 ffmpeg/ffprobe/recognize；目录和 wrappers 均为 host-1000-owned 0755。
生成内容不包含 staging 路径或构建机 Python 路径。bundle 必须已有可运行的
`/bin/sh`、`/usr/bin/python3`（Python 3.12+ 和完整标准库），及现有 recording 运行依赖。
两个 Python 文件放在 `/opt/ear-c32/`；三个可执行文件固定为：

```text
/opt/ear-c32/offline/ffmpeg
/opt/ear-c32/offline/ffprobe
/opt/ear-c32/offline/recognize
```

冻结 bundle 后再按现有 launcher 规则捕获 rootfs pin；代码只读且可执行，mapped UID 不得写入。
不存在运行时 Python、socket、UID 或模型选择开关。不要用 stock `install-shims --server-uid 0`
替换这些 wrapper。

## 具体绑定

现有受保护 assembly 的 recording LaunchSpec 必须保留两个**目录** bind，均 `read_only=true`：

| 宿主源目录 | mapped 目标目录 |
| --- | --- |
| `/run/user/1000/ear-native-recording/d` | `/ear-c32/offline-decode` |
| `/run/user/1000/ear-native-recording/r` | `/ear-c32/offline-recognize` |

目录 host `1000:1000 / 0711`；各目录内 `execution.sock` 为 host `1000:1000 / 0622`。
继续使用 launcher 的非递归、私有、ro/nosuid/nodev/noexec bind 和目录 inode pin。
ffmpeg/ffprobe 只连接 decode 的 `execution.sock`，recognize 只连接 recognize 的同名 socket。
不要绑定整个 `/run`、单个 socket inode 或 `/proc/sys`。

受保护 `recording.json` 的相关字段保持：

```json
{
  "offline_sockets": null,
  "ffmpeg_path": "/opt/ear-c32/offline/ffmpeg",
  "ffprobe_path": "/opt/ear-c32/offline/ffprobe",
  "launcher_argv": ["/opt/ear-c32/offline/recognize"]
}
```

这是字段片段，不是完整配置；其余账号、路径、身份和凭据字段仍按原 gate 校验。
外部 lane 的身份/客户端白名单仍须匹配 host 1000/110000（在其固定 map 下为 0/10001）。

## 测试及限制

```sh
EAR_C32_TEST_OFFLINE_KERNEL=1 .venv/bin/pytest -q \
  deploy/account-runtime/test_octopus_mapped_offline.py
```

kernel 测试要求 Linux、host UID/GID 1000、newuidmap/newgidmap、对应 subordinate ranges，
以及允许 user/mount/PID namespaces。只建 disposable roots；若 `/tmp` 配额不足，可把 `TMPDIR`
指向自己可写且允许执行的临时文件系统。未启用开关时 kernel 用例明确跳过。

测试实际生成并 exec 三种 wrapper，挂载新 `subset=pid` procfs，确认 `/proc/sys` 不存在，
复现 stock 的 FileNotFoundError，再发送合成 PROBE/AAC/ALAC/RECOGNIZE 请求，验证成功、FAILED、
PARTIAL 和时间元数据。宿主合成 listener 读取真实 SO_PEERCRED，断言客户端为 110000:110000。
另建 socket inode 仍属 host 1000、但实际 listener UID 或 GID 错误的连接；客户端必须在
发送第一个 header 字节前拒绝。测试不执行 FFmpeg、模型或正式 listener。

已报告本地开启 kernel 的运行 **41 passed**；另一个 **1020 passed, 12 skipped**
结果仅是合成回归，不能合并称为目标整栈通过。这里不证明正式 rootfs/API-view、GPU
执行、录音业务端到端或部署验收。kernel fixture 的 `/usr` 来自只读本机依赖，
只证明 exec 兼容，不证明 release 依赖完备。

宿主 runtime 已在整次录音运行中持有 durable slot 和既有共享 GPU 锁；recording
wrapper 将 stock `claimed` 转为 `unknown`，防止 prepare 失败／内层传输丢失时误解锁。
`unknown`／`commit_unknown` 保留双锁并等待显式核对，shim 退出不是远端已排空的证据。
进程被 SIGKILL 或宿主死亡会丢失内核 flock，恢复前须独立排除旧服务并核对远端执行
和权威发布结果；不可仅清 slot。升级 stock 的私有函数接口时必须一起跑兼容测试。

剩余工作是审核并打包确切 release、核对正式 split-UID listener 白名单与 OS 出口限制、
完成目标形状验收，以及两户完整原位升级／停止恢复接线；当前 assembly 保留静态两户
不等于替它们接好了所有新模块。PR #50 仍 draft，required review 不绕过。
