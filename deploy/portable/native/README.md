---
audience: human
doc-type: guide
based-on: Linux x86-64 完整候选包、私有数据库、账号进程隔离与双账号验收
---

# Linux 原生离线包（x86-64、ARM64 / glibc）

使用**完整候选包**，不是源码中的单个启动脚本。标准包包含 CPython、Web/API、PostgreSQL、NATS、非 setuid 的 Bubblewrap 和独立的 EarLink 运行环境。设备交换默认安装、默认停用；公开基础包不含私有 SDK。普通包目标机无需 Docker、systemd、系统 Python、pip 或首次联网安装；显式选择昇腾包时另需下述受信运行环境。当前用于本地试用，未完成生产发布验收。

## 已有 Docker 容器内运行（独立构建选项）

**仅适合新建实例、由同一管理员独占的可信 Linux 容器。** 同一容器内可运行默认实例与[命名实例](#同一容器中的命名实例)，各用独立发行目录。此模式不在容器里启动 Docker，也不是把普通包改为 root 运行。使用下文同架构制包流程，给 [release.py](release.py) 额外传 `--restricted`；默认包含设备交换，要同时支持本地识别再传 `--recording-runtime cpu`。没有私有 SDK 或模型的公共包不能凭配置获得对应功能。原生和 Compose 默认校验不变，失败不自动切换。本模式不接受 CUDA。

- 运行环境：小端 ARM64 或 x86-64、符合制包基线的 glibc、Linux seccomp、pidfd、close_range、可用的本地文件锁和 Unix socket；设备或录音要求 Landlock ABI ≥ 1。无需创建用户命名空间、特权容器、Docker socket 或宿主机挂载。不能同不受信的服务共用容器、PID 或网络命名空间。启用 Docker 默认 seccomp；需容器内 root 有 CHOWN、DAC_OVERRIDE、SETUID、SETGID、SETPCAP、KILL、SYS_CHROOT，不能以放宽默认策略代替预检。
- 默认实例：管理员先为应用保留专用无登录用户和组 `10001:10001`（PostgreSQL 需能解析），另留设备组 10002、账号 UID/GID 200000–399999、录音 UID/GID 400000–499999，确认映射有效且没有既有进程或文件与这些保留身份冲突。启动器不修改系统账号。程序包、上级目录必须归 root 且无组或其他用户写权限；以 root 核对完整包摘要后，在新的私有容器中用 `tar --no-same-owner --same-permissions -xzf "$archive" -C /opt` 解压，确保应用用户能遍历程序树。严禁从业务可写路径执行。录音包的 `recording-jail/work` 必须为空、root:root 0711，运行时仅该目录下的本次任务可写。
- [前台启动器](restricted.py) 默认实例使用固定目录 `/var/lib/ear`，首次须为空或不存在，须独立持久化并整体备份。应用配置 `/var/lib/ear/home/ear-portable/config.toml`、初始管理员交接 `/var/lib/ear/home/ear-portable/handoff/owner.json`，配置和凭据只归应用用户，文件 0600、私有目录 0700。默认仅监听 `127.0.0.1:18186`，可[配置 Web 入口](#自定义-web-入口)。设备仍需合法 HTTPS 来源与可达网络。不得把此模式接管成旧原生或 Compose 实例；恢复时程序、设备树、账号池与私有库必须匹配，设备镜像版本不同拒绝启动。

```sh
/opt/ear-portable/python/bin/python3.12 -IBS /opt/ear-portable/restricted.py
```

用外层进程管理器向该前台进程发送 SIGTERM 并等待退出；不要用下节的 `ear start`、`restart` 或 `stop`。启动器依次等待应用（120 秒）、设备（20 秒）、媒体（15 秒）、账号监督（20 秒），未装配的服务跳过。各项是独立宽限期，120 秒不是整机停机时限。

**检查前台启动器的退出结果，不只看进程是否消失。** 应用可以自行正常结束，私有服务须保持运行直到轮到自己停止。直接子进程非零退出、被信号终止、私有服务提前退出、超时强制终止或无法确认结果时，启动器继续尝试释放其余服务，最终返回非零。见[停机诊断](../../../ai-docs/verification.md#m1-04停机交接与回收)。返回 0 只表示这条监督链未报告异常，不证明所有业务提交已完成。

**启动期间也可以请求停止。** 原生应用在启动数据库前接管 SIGTERM 和 SIGINT，直到账号和数据库收尾后才恢复原处理器。已开始的单户恢复会先返回或报错，不在信号处理器中打断镜像切换；看到停止请求后不再恢复下一户或宣布就绪。停止优先于 Web 重载。控制台尚未出现 Web 地址并不意味着没有进程在运行。

退出异常或结果不明时暂停版本切换，先核实进程、资源归属与回执。**第一次升级仍由旧程序停机**，不能只凭旧版返回 0 就认定已释放资源。不得直接清除数据库锁、录音目录或重建账号，不自动重放任务或用旧备份覆盖新写入。故障时不回退到普通子进程。

[账号隔离](../compose-isolation/README.md#显式受限容器模式原生发行)用预绑定和固定连接通道替代账号进程自行连接。录音解码器与 CPU 进程独立切根、只收受限命令和字节流。与原生设备版相同，[设备进程](device_guard.py)是跨账号的受信收件端，能联网并管理全部设备绑定和原件，不是按账号隔离的第三方插件；不可用未审核的 SDK 替换。它与应用共享文件 UID，但使用不同 GID；不能取得账号租约或请求录音执行。独立根中只暴露设备运行库、账号准入、控制文件及设备数据，不暴露宿主 `/proc`。Landlock 限制写入到收件区、设备状态及 RPC，系统调用过滤另禁路径截断、只读截断打开和权限变更。

[容器验收](accept_restricted.py)和[合成隔离测试](accept_guards.py)仅可在一次性断网测试镜像中执行。真实账号启动、私有数据库与重启测试不等于设备配对或模型效果验收；完整私有发行还须单独验证 SDK、移动端和桌面端传输、双阶段真实模型、目标资源与容器重启后的数据持久化。

### 同一容器中的命名实例

在下方制包命令中追加 `--restricted --instance next:1`，另选新的输出文件。名称和编号在制包时固定到该包的私有解释器、设备环境及录音执行边界，**不是**网页或环境变量选项。仅 `--restricted` 仍生成默认包。每个实例独立制包；要录音加 `--recording-runtime cpu` 或按下节选择昇腾包，设备交换仍须私有 SDK。不要把两个包解压到同一个位置，也不要修改包内标记。

| 资源 | 默认实例 | `next:1` |
|---|---|---|
| 程序 | `/opt/ear-portable` | `/opt/ear-next` |
| 整体持久化根 | `/var/lib/ear` | `/var/lib/ear-next` |
| 录音端点目录（仅录音包） | `/run/ear-recording` | `/run/ear-next` |
| 应用 UID:GID、设备 GID | `10001:10001`、`10002` | `10011:10011`、`10012` |
| 账号、录音 UID/GID | 200000–399999、400000–499999 | 500000–699999、700000–799999 |
| 默认回环 Web 端口 | 18186 | 18187 |

- `名称:编号`：名称以小写英文字母开头，只含小写英文字母和数字，最长 16 位，保留 `default`、`portable`、`recording`。编号 `n` 为 1–999 的十进制正整数，不加前导零；它标识系统身份区间，不是账号名额。程序、数据、录音目录分别为 `/opt/ear-名称`、`/var/lib/ear-名称`、`/run/ear-名称`。站点文件仍相对各自数据根取 `home/ear-portable/config.toml`。默认 Web 端口为 `18186+n`；站点端口覆盖仍生效，冲突时绑定失败，不自动改端口。外部域名、设备 UDP 端口及中继身份也须独立。
- 管理员预留无登录账号 `ear-名称`，UID 与主 GID 均为 `10001+10n`，设备组 GID 比主 GID 大 1；两组不得有额外成员。账号和任务分别将默认区间平移 `300000n`。预先确认整段 UID/GID 已映射且没有旧文件、用户或进程占用；**即使停机也不重命名或复用这些系统身份**。启动器核验账号、组和当前进程，不自动创建用户或遍历整机文件。共用容器管理员、内核和资源预算，不为相互不信任的管理员提供隔离。
- 核对完整包摘要后，在新的、归 root 所有的空目录 `/opt/ear-next` 解包（去掉归档首层 `ear-portable/`）。前台入口为 `/opt/ear-next/python/bin/python3.12 -IBS /opt/ear-next/restricted.py`。不要对已有目录重复解包。首次数据根必须为空或不存在，启动器在持锁后写入专属 `.ear-instance`；重启须匹配，缺失、错误或未标记的非空目录均拒绝接管。备份须包含该标记、扩展属性和原始数字属主；不能用更换编号迁移旧实例，不能复用其他实例的配对、数据库或录音工作区。
- [断网双实例测试](accept_restricted.py)在一次性测试容器中检查同名账号、跨实例凭据与本地端点拒绝、录音替身和独立重启。测试分别构建默认、命名两个公共发行包并封装合成录音环境，不代表私有设备、真实推理、生产迁移或目标机已验证。

### 受限实例独立安装时序记录

制包时在 `--restricted` 完整发行上追加 `--separate-reader`。它只移出「时序记录」的实现与视图，保留其他所选服务；不与 `--core-only` 或 `--recording-only` 合用。「活动与笔记」另用 [`--separate-activity`](#单独安装活动与笔记)，两个参数可同时使用。未选中的应用仍随完整发行捆绑。使用[同一审核快照构建应用](#单独安装时序记录)，不得把其他版本的摘要写进运行目录。独立应用只由降权后的 Web 宿主加载，要求 Linux `memfd` 密封和 `/proc/self/fd`。

先确认无上传、待执行或在途任务，完整备份，再由外层管理器停止对应前台启动器并等待退出。下例仅用于已安装分离版的 `next:1`，容器管理员将制品置于 root 持有、无组或其他用户写权限的常规文件，使用绝对路径；不要用应用用户运行。默认实例改用对应程序目录。

```sh
module() { /opt/ear-next/python/bin/python3.12 -IBS /opt/ear-next/restricted.py module "$@"; }
module list
module install /root/reader.earmod
module info sequential_records
module enable sequential_records
```

用原前台入口启动，核对账号运行环境、模块设置、两条时间线查询和设备实际就绪状态，不能只看 Web 首页。实例启用不代替账号授权。下次停机后可执行 `module disable sequential_records` 或 `module uninstall sequential_records`，不会删除历史记录、修订或账号偏好。所有命令（包括查询）均需停机，使用与前台启动器相同的身份检查和实例锁，不开管理端口。

实例数据根的 `official/` 由 root 控制，目录 `0750`、槽文件 `0440`，专用应用组只读。管理员进程核对发行摘要，制品解析和启用预检在独立的降权子进程内执行。损坏、冲突或与新版本不匹配的槽会阻止加载；用配套的程序和完整备份恢复，不修改摘要或放宽权限。发行摘要将变化时先用旧版停机卸载，再按新发行授权安装和启用。设备镜像必须按[制包说明](#同一容器中的命名实例)和下方升级规则与发行匹配，装卸同一发行的应用不更换镜像。

### 昇腾单卡录音（可选）

仅在可信管理员独占的 ARM64 容器内，给同架构制包命令传 `--restricted --recording-runtime npu`，可同时指定 `--instance next:1`。此选项不适用于常规原生、Compose、CUDA、精简包或外置识别器。制包仍用同一份模型快照、CPU 依赖锁和解码器，不复制厂商库，不运行设备安装程序。不要把 CPU 包的配置改成 NPU 代替重新制包。

1. 运行前核对**容器内**只暴露一张 Ascend 910B3（逻辑 `npu:0`），已提供兼容驱动、`/dev/davinci<编号>`、`/dev/davinci_manager`、`/dev/devmm_svm`、`/dev/hisi_hdc`。仅运行推理的专用身份需能访问设备；不要向账号环境挂载设备或更改全局设备权限。预留超过 16 GiB 空闲显存。PyTorch 分配器限额为单卡容量的 14%，不代表驱动或整机总用量。
2. 管理员须验收并保护宿主依赖闭包，含 `/usr/local/Ascend/cann-9.0.0`、`/usr/local/Ascend/driver`、`/usr/local/dcmi`、`/usr/local/python3.12.13/bin/python3.12` 及其系统包 `torch==2.10.0+cpu`、`torch_npu==2.10.0`。不得让普通用户修改这些路径、依赖或上级目录。它们不在发行包签名内。不要在运行中替换驱动、解释器或模型。缺少匹配环境时停止使用该配置，不降低隔离要求。
3. 仍用上文前台入口。每个实例的录音身份池最后两个 UID/GID 专用于 CPU 特征和昇腾进程。后者是**跨账号受信服务**，不是普通录音任务的 chroot：受限读取系统运行库、驱动所需的 `/proc`、`/sys`、已封装模型和设备；不能联网、也不能读取账号私有卷。不要把凭据或业务内容放在进程参数里。它有别于 CPU 包的逐录音进程隔离；不接受此信任边界时选择 CPU 包。
4. 开启录音后检查转写设备为「昇腾 NPU」。用合成音频分别核对转写、声纹、环境音及第二次任务的实际版本，确认正常停止后无残留进程、工作目录或端点。设备检查不替代真实推理验收。参见[运行机制](../../../modules/preprocessing/recording/README.md#昇腾常驻推理)。切换不同发行摘要前先暂停收件、排空任务并整体备份；不能用新包冒充旧任务的模型版本。

## 安装与登录

要求 Linux x86-64 或小端 ARM64（`aarch64`）、兼容的 glibc（构建基线 Debian 12）、`libgcc_s.so.1`、`libz.so.1`、`/bin/sh`，本地文件锁、Unix 套接字、seccomp 和**允许非特权用户命名空间**的内核及站点策略。录音运行时还要求 Landlock ABI ≥ 3。请用实际服务账号检查 `unshare -Ur true`；若返回权限错误，须先核对宿主或容器的命名空间策略，不能用 root 或关闭隔离代替。以下命令仅用于上述两种架构、装有 Python 的 Linux 预检机，返回值低于 3（包括负数）时不部署录音运行时：

```sh
python3 -c 'import ctypes; print(ctypes.CDLL(None).syscall(444, 0, 0, 1))'
```

以普通用户在可信私有目录中操作，先与独立取得的 SHA-256 核对，再解压：

```sh
archive="ear-portable-linux-$(uname -m).tar.gz"
sha256sum "$archive"
tar -xzf "$archive"
cd ear-portable
./ear start
```

`start` 等待本次启动的后台进程完成检查后返回，默认只监听 `http://127.0.0.1:18186/`。可用 `./ear start --port 18286` 指定端口。远程访问可转发同一回环端口，浏览器使用 `127.0.0.1`，不要改用 `localhost`。对外服务见[自定义 Web 入口](#自定义-web-入口)。

1. 启动时只打印 `owner` 交接文件路径。在可信本机私下读取 `credential`，用它登录网页；不要把文件或令牌放进聊天、日志、URL 或仓库。
2. 管理员在「设置 → 账号管理」创建普通账号，立即保存只显示一次的新令牌，私下交给本人。
3. 在「设置 → 账号」退出并切换账号。用普通用户令牌登录，点「初始化个人数据环境」。等待「个人数据环境已就绪」后再使用个人设置。默认不执行录音任务、模型调用或 GPU 推理。模块安装、账号允许和识别环境授权是三件事。

## 最小发行与模块安装

最小包传 `--core-only --without-earlink`。默认构建带官方业务包，包括原材料浏览应用。`--recording-only` 只选录音业务，和 `--core-only` 二选一；这两个选项都不改变 EarLink 的安装选择。最小发行可以独立建号、登录、开通个人空间和管理空清单。按[模块安装与运行授权](../../../docs/proposals/portable-distributions.md#模块安装与运行授权)安装额外应用或配置离线识别。只替换程序，不删除账号目录；启停模块不等于卸载数据。

### 单独安装时序记录

普通 Linux 原生包使用 `--core-only` 或 `--recording-only` 构建时，从同一次审核的源码生成 `official-apps.json`，只收录可选应用的 SHA-256。管理员先核验原生发行包来源和摘要，再取配套的 `.earmod`。标准包已捆绑时序记录，不能再叠加同名应用。受限发行另见[受限实例独立安装时序记录](#受限实例独立安装时序记录)。Compose 和既有受管扩展维持原安装方式。

维护者在与发行包相同提交的干净仓库中执行 `uv run python tools/build_earmod.py --output /absolute/path/reader.earmod`，将制品独立交付。目标机无需 pip、源码或联网。此版本仅接受发行方审核的完整制品，不能通过命令行指定新摘要或自行给模块授权。

在解压的程序目录中用同一个普通用户操作。使用自定义站点时，在每条命令末尾传入相同的 `--config` 绝对路径。所有写操作须先停机；`list` 和 `info` 查看独立安装的模块和实例启用状态。

```sh
./ear stop
./ear module list
./ear module install /absolute/path/reader.earmod
./ear module info sequential_records
./ear module enable sequential_records
./ear start
```

安装初始状态为停用。实例启用后，仍需满足站点查询授权和管理员全局开关。普通用户在个人设置里开启「时序记录」。`info` 的 `enabled` 只描述本地安装开关；账号生效状态以各自设置为准。安装目录是数据目录的同级私有 `official/`，每个应用只有一个完整制品，文件后缀标识停用或启用。程序树保持只读。运行时要求 Linux `memfd`、文件密封和可访问的 `/proc/self/fd`。

```sh
./ear stop
./ear module disable sequential_records
./ear module uninstall sequential_records
./ear start
```

只需暂时关闭时跳过卸载。卸载不删除账号偏好、共享记录或历史版本；重装后须再次执行实例启用。摘要不符时停止加载，不自动替换或降级。跨版本更换宿主前保留原发行和制品，用原版停机卸载独立包，再换宿主、安装配套制品。启动失败时先恢复匹配的发行和安装目录备份，或用匹配版本停机停用、卸载后重新启动。不要在运行时修改目录、重建账号或删除数据库。

### 单独安装活动与笔记

普通和受限的完整原生发行都可以传 `--separate-activity`，同时移出「活动与笔记」的查询后端、Web 资源和内部提取工具。受限版可以再加 `--separate-reader`；普通 `--core-only` 和 `--recording-only` 已为两个应用保留安装位，无需也不能再加分离参数。默认完整发行不变。维护者从与发行同一审核提交构建一个制品：

```sh
uv run python tools/build_earmod.py --module activity_notes --output /absolute/path/activity_notes.earmod
```

先核对程序和制品来源，等上传与提取任务结束，完整备份并停机。普通发行按[上节](#单独安装时序记录)设置站点和用户，执行：

```sh
./ear module install /absolute/path/activity_notes.earmod
./ear module info activity_notes
./ear module enable activity_notes
./ear start
```

受限版按[受限实例说明](#受限实例独立安装时序记录)停机并使用其中的 `module` 函数，将 `./ear module` 替换为 `module`；用原前台入口启动，不执行 `./ear start`。**管理的是 `activity_notes`，不单独安装 `activity`。**

- **只读使用**：用户在应用设置启用后即可按授权浏览已有活动和笔记，无需安装「时序记录」、运行录音处理器或配置模型。启用应用不授予模型或写入权限。
- **手动提取**：只有部署另行授权内部工具 `activity` 的 `storage.transcript_extraction` 和 `model.generate`，才会接入手动操作。带录音运行时的完整发行保留既有授权；显式站点授权表优先，包括空表。还需配置受批准的模型并由账号保存、确认确切区间。无工具时不会把旧录音面板的手动提取请求转存成待办任务。
- **停用和卸载**：下次停机执行 `./ear module disable activity_notes` 或 `./ear module uninstall activity_notes`（受限版同上替换命令）。保留偏好、记录、版本与原回执；不清理旧任务。普通重启或重复启用已开启的实例不改变确认。停用后再启用、卸载重装或从捆绑版改为独立版，先查旧任务状态，确需新提取时再重新确认并使用新的请求 ID。不得手改槽文件名、复制旧槽以恢复授权或单独回退数据库。

**从捆绑版迁移或回退**：先在原版逐账号核对手动回执，等待在途任务完成，对尚未执行的确认撤销模型授权并保存，确认修订号已变化。无法清点或撤销时不要切换。启用代际仅适用于独立版，旧捆绑程序不识别它；直接沿用原授权回切捆绑程序可能重新认领其先前未完成的请求。回退也要核对原程序、授权、回执和数据版本，不用旧快照覆盖新产生的记录。

### 单独安装录音预处理

普通或受限完整原生发行加 `--separate-recording`，不与 `--core-only`、`--recording-only` 同用。可与该发行支持的应用分离选项叠加。默认捆绑不变。制包会同时产生宿主归档和在输出名后追加 `.recording.earpack` 的配套文件。例如 `--output /out/ear.tar.gz` 对应 `/out/ear.tar.gz.recording.earpack`。宿主不含录音实现、上传页、推理环境或模型；保留历史读取所需契约。处理器包按平台交付，不是 `.earmod`，也不是第三方代码安装入口。构建失败时即便已产生配套文件也不能发布；核对输出后换用新文件名重试。

- 未选 `--recording-runtime` 时只有处理器代码、设置、上传与回执等，不自动获得识别能力；这不是可恢复的暂停模式。选 `cpu`、`cuda` 或 `npu` 时，模型、工具及其隔离环境随处理器交付，仍受原平台约束。受限模式只支持 CPU 或 ARM64 昇腾。服务仅在启用并通过完整性校验后启动。站点显式授权表优先，空表不会启动处理任务；原有全局开关及账号选择仍然有效。
- **只收件、暂不处理**：保留已启用、有授权且路由就绪的处理器，在管理员系统参数中关闭「自动处理上传的录音」。详见[暂停与仅归档的区别](../../../modules/preprocessing/recording/README.md#只收件暂不自动处理)。卸载后专用上传入口不再提供；设备获准归档的原件不会在重装时补建任务。
- **装卸**：核验程序、发行策略与配套文件来源。确认收件和任务状态，暂停领取，等在途操作结束，备份整个实例（包括属主、权限、扩展属性、账号与设备状态），按原方式停机。用同一用户和站点配置执行下列命令。输入是绝对路径、单链接的常规文件，属主为管理员，建议 `0400`。安装默认停用；启用后按原入口重启。命令不修改程序树，不联网。

```sh
./ear processor install /out/ear.tar.gz.recording.earpack
./ear processor info recording_upload
./ear processor enable recording_upload
# 下次停机需要移除时，先停用，再卸载：
./ear processor disable recording_upload
./ear processor uninstall recording_upload
```

受限实例由容器内 root 使用 `"$BUNDLE/python/bin/python3.12" -IBS "$BUNDLE/restricted.py" processor ...` 替换 `./ear processor ...`，`BUNDLE` 指本实例程序目录。使用前台启动入口，不用普通版后台命令。受限安装目录是实例根下的 `processors/`，普通版与 `data/` 同级。安装、启用预检通过应用身份导入。受限版由 root 持锁校验逐文件摘要、权限与全树后才启动媒体服务；不要将该目录挂到外部卷、手工重命名槽或复制单独的模型子目录。停用不加载专用入口，卸载只移除已停用且校验一致的制品；历史记录、原件、偏好、已建队列和原回执不删除。重新启用仍按原切点和任务状态恢复，不是失败任务重跑。

**跨运行时版本更新前必须排空**：上面的暂停和恢复仅指同版本运行时。若更换模型、运行时摘要或不兼容的执行后端，先停止新输入，逐账号核对未分派材料、主任务、语音及环境音阶段，包括暂停中和非活跃的账号。用旧版在原授权下完成待办并核对提交结果未知的任务；若无法核实或排空，保留旧包和旧策略，不切换。已经发布主记录的子任务绑定旧摘要，不能由新版冒用旧版本执行，强行切换可能使待办失败。活动提取的历史版本许可只用于读取，不授予执行权。

**单独更新**：维护者可在同架构的可信制包环境、经审核的源码快照中，针对只读解包的匹配分离宿主（不是线上实例）运行[独立制包工具](build_processor.py)，例如：

```sh
python3.12 deploy/portable/native/build_processor.py --base /in/ear-portable --output /out/processor --recording-runtime cpu
```

这不重新编译主程序、数据库或设备镜像。已有执行授权时必须显式选运行时。输出 `recording.earpack` 和**待另行审核的发行策略** `native-processor.json`，有运行时则还包括 `module-grants.json`。策略属于宿主信任边界，包含可执行文件的逐项授权，不能从不可信包、账号配置或安装命令接受。先核对目标宿主版本、架构、实例身份、授权差异和历史录音版本。涉及活动提取时按[迁移要求](#单独安装活动与笔记)清点旧确认；只自动衔接一个先前的本地录音版本，无法保留旧版本范围时拒绝自动轮换。用旧策略停机卸载旧制品，按正式发行流程在停机期间成套更新经审核的只读策略（受限版 root:root，`0444`），再安装、启用配套制品。不同策略不可混用。不用旧程序打开已升级的队列，不以回退为由覆盖新数据。

## 仓库外的站点配置

无需配置即可启动。所有命令默认查找 `${XDG_CONFIG_HOME:-$HOME/.config}/ear-portable/config.toml`，也可每次用同一个绝对路径，如 `./ear start --config "$HOME/private/ear.toml"`。指定文件必须存在。文件属于当前用户、权限 `0600` 或 `0400`、单链接、最大 64 KiB。新建目录使用 `0700`，不经过符号链接。不要覆盖内部基线或在程序目录内保存站点参数。

```toml
[server]
bind = "127.0.0.1"
port = 18186
external_origin = ""

[paths]
config = "~/.config"
data = "~/.local/share"
state = "~/.local/state"

[logging]
level = "info"
max_size_mb = 20
keep_files = 5
```

- 以上均为可省略的默认值。命令行 `--bind`、`--port`、`--external-origin` 优先于 `EAR_BIND`、`EAR_PORT`、`EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN`，其次是文件和内置值。若已有 TLS 代理，可设置 `external_origin = "https://ear.example.test"`，空字符串撤销。参见[入口约束](../../../docs/proposals/portable-distributions.md#发行与站点配置分离)。
- `paths` 为 **XDG 根目录**，不是下表中的最终子目录，接受绝对路径或 `~/`。`XDG_CONFIG_HOME`、`XDG_DATA_HOME`、`XDG_STATE_HOME` 优先于对应字段。文件只查找一次，`paths.config` 不会触发第二次查找。沿用旧部署时先核对三个根；不能通过改路径迁移数据。
- 配置不自动加载变更。所有命令用同一用户、同一配置和环境；目标实例由实际数据目录确定。原有外部启动器仍可传参数和环境，不会自动加载 shell 或宿主服务环境文件。

### 自定义 Web 入口

`server.bind` 是单个 IPv4 或 IPv6 字面量，不加方括号、接口名或端口。`server.port` 是本地 TCP 端口（1–65535）。默认回环 HTTP，支持 `::1`；IPv6 套接字只接收 IPv6。已有实例可改端口，**不要编辑基线 `api.json`、账号描述或回执**。浏览器按新地址重新登录，原令牌不变。

**直接提供 HTTPS**：以下示例会监听所有 IPv4 接口，仅在已批准开放、已限制访问范围并备好域名证书时使用。可改成指定本机地址；IPv6 全接口用 `::`。每个实例只开一个 Web 监听，不另外保留 HTTP 回环入口。

```toml
[server]
bind = "0.0.0.0"
port = 20001
external_origin = "https://ear.example.test:20001"

[server.tls]
cert_file = "/private/ear/fullchain.pem"
key_file = "/private/ear/key.pem"
```

- `external_origin` 填浏览器访问的精确 HTTPS 来源（小写 DNS 域名，非 443 端口必须写出，443 必须省略，无尾斜线）。端口映射不一致时填外部端口。直连只接受这个 Host，外部写请求仍要同源 Origin。非回环地址必须同时配置来源与 TLS，缺失或无效时拒绝启动，不降级到明文。已有 HTTPS 反代则保持回环 HTTP，不填 `[server.tls]`，按[代理约束](../../../docs/proposals/portable-distributions.md#发行与站点配置分离)转发。
- 证书链和对应的未加密私钥均为 PEM、绝对路径、单链接普通文件，各不超过 64 KiB。私钥归应用用户、权限 `0600` 或 `0400`；证书也可归 root 或使用 `0644`、`0444`。目录和文件不得经过符号链接。不要放进程序、账号、设备或网页目录。启动前用本地握手检查密钥、域名和有效期，不代表公网客户信任此链；DNS、证书签发续期、端口映射和防火墙由站点管理。
- **仅重载 Web**：原子替换私有配置或证书后，普通包用 `./ear reload`（自选配置继续传 `--config`）；受限包由外层管理器向已就绪的 `restricted.py` 前台启动器发送 `SIGHUP`，不要发给整个进程组。读取的是启动时的配置路径和原命令行、环境覆盖值。请求受理不代表切换成功；核对 `status --json`、事件日志和实际登录，受限包用日志及实际请求。切换会短暂中断 Web，先等上传结束；不会重启私有库、账号监督、推理服务或容器。
- 配置、证书或新端口预检失败会保留旧监听。相同地址和端口可重载证书；同端口从回环改到全接口等有绑定冲突的变更，请先换空闲端口或安排完整停启。带设备包变更 `external_origin` 需要完整重启 Ear，以同步邀请兑换地址。路径、日志及设备配置也不在 Web 重载范围内。重载后端启动失败不保证自动回滚；恢复原配置再启动，切勿清空数据。

## 可选多端同步

使用发行方提供的**默认私有包**（有独立 `device-packages/`），不需要另装 SDK、系统服务或配置逐户映射。无此目录的基础包，或者未配置外部 HTTPS 来源时，不装配设备服务。已有便携实例先正常停机、完整备份三个根目录，再换包并沿用原配置。站点在上面的私有 TOML 中设置 `server.external_origin`，按需另加：

```toml
[devices]
bind = "127.0.0.1:0"
```

这是 EarLink 的 UDP 监听地址，不是网页端口。默认仅回环，端口 0 由系统选择，适合本机检查；跨端直连改用本站可达的 IP 字面量及固定端口（IPv6 用 `[地址]:端口`），或在网页配置获准中继并核实实际连通性。变更文件后重启 EAR。**HTTPS 反代只提供页面和邀请兑换，不转发 EarLink 流量**；没有自动配置 DNS、防火墙或中继准入。不要因网页正常就认定手机可用。

1. 通过配置的 HTTPS 域名登录。管理员在「设置 → 多端同步」启用（新装默认关闭），重新读取设置，等宿主确认并检查实时连接。核心先就绪，设备进程启动期间可能短暂不可用。启用和禁止新增配对是不同开关。
2. 已初始化用户在「设置 → 我的设备」生成一次性邀请。使用支持[新版材料协议](../../../docs/modules/device-exchange.md)的客户端配对。旧 `recording.import` 配对不能直接沿用。录音和 Context 分别等持久回执，文件传输完成不代表收件，收件也不代表转写、GPS 提取或笔记已生成。
3. 只撤销某台设备时使用「我的设备」。停用整个模块或重启不删配对、材料或密钥。重新启动仍沿用上次启用意图。私有数据根的 `devices/` 和 `identity/` 应随整套实例停机一起备份，不能仅复制配对文件或让两个实例共用身份。

设备管理进程由 EAR 在单独的 Bubblewrap 文件系统及 PID 空间内运行，使用宿主网络，非出站白名单。仅给它只读账号目录和控制配置、可写设备状态、材料和私有 RPC 目录，不把账号数据库和管理员交接交给它。Web 和账号进程不加载 SDK。容器版另见 [Compose 设备交换](../compose-devices.md)。

## 状态、重启与诊断

| 内容 | 默认位置（可由对应的 XDG 环境变量指定） |
|---|---|
| 基线配置 | `${XDG_CONFIG_HOME:-$HOME/.config}/ear-portable/config/api.json` |
| 身份、个人资源、数据库和消息数据 | `${XDG_DATA_HOME:-$HOME/.local/share}/ear-portable/data/` |
| 首次管理员交接（`0600`） | `${XDG_STATE_HOME:-$HOME/.local/state}/ear-portable/handoff/owner.json` |
| 生命周期事件（`0600`） | `${XDG_STATE_HOME:-$HOME/.local/state}/ear-portable/logs/events.log` |

```sh
./ear status
./ear status --json
./ear logs --tail 100
./ear logs -f
./ear restart
./ear stop
```

- `start` 脱离终端，不注册系统服务；保留 `./ear` 和 `./ear run` 前台运行，适合交给外部进程管理器或用 Ctrl+C 退出。不要并用两套管理方式。关闭终端与主机注销时清理用户进程、开机自启、崩溃重拉是不同问题，后三者取决于宿主策略。
- `running`（退出码 0）表示本机 Web 探针（直连 HTTPS 时使用配置域名和证书链）、数据库查询和开通监督线程检查通过。状态还显示运行秒数、端口及活跃账号初始化计数，不含账号名；不保证每户实时健康或任务完成。`stopped` 返回 3；`starting`、`stopping`、`degraded` 或检查失败返回 1。旧进程可能只报告 `listening`，不等于上述检查通过。
- `stop` 等待正常收尾，已停止时可重复执行。`restart` 仅重启运行中的实例，先核对原基线和路径，再等待停止确认，最后后台启动。并发操作可能被拒绝；启动失败、超时或停止未确认时先查状态及日志，不强杀、不自动回滚。升级前正常停机，备份上表三处 XDG 应用目录和外部配置及权限，再用新包 `start`。不会重新签发凭据。
- `logs` 默认最近 50 行，`--tail` 接受 0–10000；`-f` 跨轮转跟踪，Ctrl+C 结束。仅记录生命周期阶段及脱敏故障位置，不收集请求、凭据或子进程原始输出。日志级别为 `info`、`warning` 或 `error`，单文件限制 1–1024 MiB，保留 1–100 份（计入当前文件）。

- **启动失败**：记录错误类型、文件和行号。先查端口、磁盘、XDG 目录和[隔离要求](../isolation/README.md)。应用目录须属于当前用户、权限 `0700`，路径不能经符号链接，父目录不能允许组或其他人写入。首次安装可为不合规的 XDG 根指定独立私有绝对路径。如果 XDG 路径使 PostgreSQL 套接字地址达到 108 字节，[数据库启动器](cluster.py)会通过固定的目录描述符访问原私有套接字，不用迁移数据或改用共享临时目录。
- **初始化未完成**：点「重新检查状态」。若持续等待或提示联系管理员，保留原实例、错误阶段和版本。不要删进程文件、回执或目录，不要用 root、setuid 或关闭宿主保护绕过失败。
- **旧版状态**：启动时核对原账号目录和实例标记，自动添加个人运行资源，不改写基线配置。可用[旧版升级验收](../../../tests/test_portable_directory_upgrade.py)检查原凭据和网页开通；两个版本要使用同一 XDG 路径，回退旧版须使用首次安装端口，不要手动关闭 `account_directory_only`、换数据路径或接管其他部署。

## 从 Git 提交构建完整候选包

以下仅供制包者和测试人员。与目标同架构的 Linux 上需 Python 3.12+、Git、Docker、可用的构建缓存或网络，以及已建好的私有临时目录和输出目录。[构建器](release.py)从指定提交导出干净快照，核对 [CPython 3.12.14](https://github.com/astral-sh/python-build-standalone/releases/download/20260901/cpython-3.12.14%2B20260901-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz)、[PostgreSQL 17.12](https://ftp.postgresql.org/pub/source/v17.12/postgresql-17.12.tar.bz2)、[NATS 2.11.15](https://github.com/nats-io/nats-server/releases/tag/v2.11.15) 和 [Bubblewrap 0.13.1](https://github.com/containers/bubblewrap/releases/download/v0.13.1/bubblewrap-0.13.1.tar.xz) 的固定摘要。未传 `--bwrap-source` 时由构建机用 curl 下载。正式再分发还须核对 `notices`、许可证和对应源码提供义务。

以下示例为 x86-64。ARM64 构建机使用 [CPython aarch64](https://github.com/astral-sh/python-build-standalone/releases/download/20260901/cpython-3.12.14%2B20260901-aarch64-unknown-linux-gnu-install_only_stripped.tar.gz) 和 `nats-server-v2.11.15-linux-arm64.tar.gz`，输出名改为 `ear-portable-linux-aarch64.tar.gz`。不交叉编译。两种包的 `ARCHITECTURE` 应与 `uname -m` 一致。要随包交付录音处理，另加 `--recording-runtime cpu`；ARM64 不支持 CUDA。公开 ARM64 CI 检查基础包、数据库、消息服务、系统调用策略和解码器，并在断网命名实例的录音隔离环境中用锁定的 CPU 轮子验证 PyTorch 取种和 QNNPACK 动态量化前向计算。CI 不含私有 SDK、模型权重或 x86-64 专用 KVM 验收；部署前另验账号隔离、双端收件和真实模型的合成音频处理。

```sh
export EARLINK_CHECKOUT=/private/authorized/EarLink
sha=$(git rev-parse HEAD)
archive=/private/out/ear-portable-linux-x86_64.tar.gz
python3 deploy/portable/native/release.py --revision "$sha" --python-archive /path/to/python.tar.gz \
  --postgres-source /path/to/postgresql-17.12.tar.bz2 --nats-archive /path/to/nats-server-v2.11.15-linux-amd64.tar.gz \
  --scratch /private/build --output "$archive"
sha256sum "$archive"
EAR_PORTABLE_SOURCE_COMMIT="$sha" EAR_PORTABLE_DATABASE_ARCHIVE="$archive" \
  EAR_PORTABLE_NATIVE_ARCHIVE="$archive" EAR_PORTABLE_CHROME=/absolute/path/to/chromium \
  uv run --locked pytest -q tests/test_portable_native*.py
```

原生及受限发行默认包含 EarLink。制包者设置 `EARLINK_CHECKOUT` 或传 `--earlink-checkout /private/authorized/EarLink`（命令行优先）；没有授权检出时构建失败，不自动下载。仅限受权本机构建机和可信提交。[固定子树导出器](../../fresh-host/build_device_image.py)核对对象与摘要；只读挂入构建容器的是导出归档而非 Git 仓库或凭据。成品含私有 SDK，须限制交付范围，不可上传到公开 CI。公开 CI 和无需设备交换的站点须显式传 `--without-earlink`，该选项忽略环境中的检出路径，不能与 `--earlink-checkout` 并用。

跟随 `dev` 发布的站点：制包前执行 `git fetch origin dev`，将 `sha` 设为 `git rev-parse origin/dev` 的完整结果，不用未合入的功能分支。切换前重新核对远端分支，若有推进，重新评估差异并制包。受限版先排空任务，完整备份并保留回退程序；升级设备运行环境时保留原 `device/state`，由启动器从新包重建只读运行文件，不单独改写版本标记。切换后核对包内 `SOURCE_COMMIT`、设备镜像 `.release`、外层管理器的版本约束与远端提交一致，再验证账号、设备和已授权的录音服务。

**设备验收**仅在全新可丢弃实例运行。用独立 HOME 和 XDG 根，默认配置位置设 `server.external_origin = "https://ear.example.test"`，端口与下例一致，`devices.bind` 选空闲固定回环端口；不配置中继。用相同环境启动和测试，另备 Node、Chromium 和装有锁定 `ear-device-exchange[worker]` 的测试 Python。驱动在本机模拟受信 HTTPS 入口，不连接实际域名；会创建账号并重启该实例，绝不能对个人站点运行。

```sh
/private/sdk-env/bin/python -B deploy/portable/accept_devices.py \
  --chrome /absolute/path/to/chromium --port 18186 --create-disposable-account \
  --restart-ear /private/disposable/ear-portable/ear \
  < "$XDG_STATE_HOME/ear-portable/handoff/owner.json"
```

用包内 `SOURCE_COMMIT` 核对源码版本。验收机另需 uv、Node.js 和 Chromium；[归档测试](../../../tests/test_portable_native_release.py)使用独立 XDG 目录，验证双账号网页开通、开关隔离和正常重启。反馈写入、重放与交叉 ID 拒绝另用认证 HTTP 检查。未指定真实归档时跳过的用例不能作为发行证据。详见[验收范围](../../../docs/proposals/portable-distributions.md)。
