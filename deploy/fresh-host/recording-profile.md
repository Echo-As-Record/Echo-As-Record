---
audience: human
doc-type: guide
---

# Fresh 离线录音：冻结 profile，不等于启动许可

[profile 工具](recording_profile.py)仅在受信主机上**以普通用户**读取专用、不可变 staging，不导入资产、不调用 Docker/GPU、不安装或启动监听、不触碰线上锁。原生录音的[版本契约](../../modules/preprocessing/recording/contracts/src/ear_recording_contracts/native_audio.py)接受 `ear-native/0.1.0+<profile>`；stock 本身不根据镜像或模型字节自动计算此标识。[stock server](../../tools/ear_recording_offline.py)接受 `--model-profile` 标签，认识的完整设备组合目前只有 MOSS CUDA、ECAPA CPU、PaNNs CPU。CPU-only 不能冒充已通过这个 server 的配置。

**输入不是线上路径推测。** 从独立可信来源选取并核验 decode/recognize 两个本地不可变 OCI image ID（`sha256:` 加 64 位 hex，不是 tag），复核对应 entrypoint、镜像脚本与[构建/隔离约束](../Dockerfile.recording-offline)。将下列八项冻结在一个新的专用目录，均为受信任用户或 root 所有，不允许组/其他写入；不要传入 HOME、线上数据、混合下载缓存、账号目录或密钥目录。先审查模型来源和文件安全性，哈希不证明可信。此工具既不下载资产，也不验证 Docker 中实际加载了哪个镜像。

| staging（只允许这八项） | recognize 内只读挂载目标 |
|---|---|
| `source/` | `/source`，已核准的旧 Ear 源码导出 |
| `pydeps/` | `/assets/pydeps`，匹配镜像 Python ABI 的冻结依赖 |
| `moss/` | `/assets/moss`，含 stock 固定的 `snapshots/e8681d68e7042738ffca8ac8212bc8fcb1131ab8` |
| `ecapa/` | `/assets/ecapa`，含 `snapshots/0f99f2d0ebe89ac095bcc5903c4dd8f72b367286` |
| `Cnn14_DecisionLevelMax.pth`、`class_labels_indices.csv` | `/assets/panns/` 下同名的两个文件（分别挂载） |
| `libcuda.so.1`、`libnvidia-ptxjitcompiler.so.1` | `/usr/lib/x86_64-linux-gnu/` 下同名的两个实际文件 |

导出树可以包含模型 snapshot 指向**同角色树内**普通文件的相对软链接；链接名/目标、树中的每个条目、文件权限和实际文件字节均纳入摘要。拒绝硬链接、特殊文件、跨设备遍历、目录软链接和越界链接。每角色有条目数/大小/深度上限。不要在计算或使用期间修改此树；这不是原子快照。将本次输出与独立复核的摘要比较，例如：

```sh
python3 -I deploy/fresh-host/recording_profile.py --assets "$REVIEWED_ASSETS" \
  --decode-image "$DECODE_IMAGE_ID" --recognize-image "$RECOGNIZE_IMAGE_ID" \
  --expected-basis-sha256 "$REVIEWED_BASIS_SHA256"
```

输出给出两条 **stock ENTRYPOINT 的参数**、固定 placement、角色内容摘要、新 profile 和匹配的 `adapter_version`。即使摘要匹配，`live_proof`、`dispatch_authorized` 也始终是 `false`。安装者必须证明真实 recognizer 使用同一 profile、相同镜像、八个源的精确只读挂载与设备白名单；decoder 不得拥有模型或 GPU。具体的 CPU/memory/pids/只读/no-new-privileges/`network=none`/seccomp/Landlock 限制以 [Dockerfile](../Dockerfile.recording-offline)和 [server 的启动校验](../../tools/ear_recording_offline.py)为准，不因提供此标签而豁免。

账号阶段通过 `recording_profile.reviewed_recording(contract_path, docker)` 获得 stock `Recording` 的四个字段（`adapter_version`、`launcher_argv`、`ffmpeg_path`、`ffprobe_path`）。`contract_path` 为非软链的私有 0600 JSON，父目录 0700，内容**仅限** `assets`（上述 staging 的绝对路径）、`decode_image`、`recognize_image`、`expected_basis_sha256` 四个字符串。两个 image ID 来自已审核且已缓存的实际镜像，摘要必须由独立审核取得；该入口重算实际文件摘要，通过调用者钉住的 rootless daemon 只读 `image inspect` 逐项核对镜像 ID、Linux/amd64、容器用户、stock ENTRYPOINT 和角色 CMD。缺镜像/输入、标签代替 ID 或不匹配均不生成 Recording 元数据；不会 pull，不接受用手填 `synthetic` 替代。该查询不验证运行中容器，也不是启动 daemons 的接口。

## 为什么不能用 profile 或两个 sockets 开启 GPU

- [mapped shim](../account-runtime/octopus_mapped_offline.py)在实际请求前检查精确 userns 映射与服务端 `SO_PEERCRED`；stock daemon 需在对应 rootless 映射下用容器 UID 0 启动，两个命令均限制 `--peer-uid 10001`。应验证 socket 父目录 provenance、设备/inode、正确容器+实际 listener 身份，以及正/负 split-UID 交易。文件所有者、存在 socket 或非空 profile 的字符串都不是这些验证。
- stock server 的 `execution.lock` **只排除同一个 listener 重复创建**。收到 RPC 时它认证 peer UID，不检查请求方是否持有这一代的 [offline execution lock](../account-runtime/offline_execution_lock.py)。独立 `ear_native_once`、老部署、同 mapped UID 客户端、恢复任务或其它 GPU 进程未必走该锁；用户不能由一次 `flock` 成功推断不存在它们。两个锁作用不同。正式启用必须有独立可信的全调用方协调/硬围栏；没有它，保持录音禁用，勿把已有服务改绑到新目录。
- 此交付没有替换 daemon、执行真实模型或在目标机排查 GPU。锁保护调度并不证明崩溃后 GPU 已排空；分发、取消、unknown/restart 仍需按既有生命周期复核。[split-UID 内核验证说明](../../ai-docs/octopus-mapped-offline.md#测试及限制)列出本地合成测试的证据边界。
