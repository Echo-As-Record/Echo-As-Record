# Eupho 模块接入 Tenon：源码安装与本机验证

**安装包、授予服务许可、批准账号权限是三个不同操作。** 服务契约见[标准服务](role-services.md)，数据库与运行方式见[运行手册](../../README.md#本地运行)。宿主和 SDK 使用 [pyproject.toml](../../pyproject.toml) 锁定的同一 Tenon 提交 [`96370915c357f82a95ceff36e7044dec2296bc99`](https://github.com/eupho-project/tenon-host/tree/96370915c357f82a95ceff36e7044dec2296bc99)。

## 源码安装与更新

[根清单](../../package.toml)定义包 `eupho.core` 和模块 `eupho.core.main`。Tenon 自动包含根清单，按 `[package].files` 递归交付 `src/`、`vendor/` 的全部内容，另选根目录的 `run`、`.python-version`、`uv.lock` 和 `pyproject.toml`。不支持 glob 或排除规则。安装不执行包代码。

本地安装读取实际文件，不按 Git 跟踪状态筛选。选中目录里的 `__pycache__/` 和其他未跟踪文件即使被 Git 忽略，也会随包交付并影响指纹。实例配置、凭据、开发环境和测试数据应放在交付范围外。

旧的离线装配和验收包导出入口已移除。外部联调只传受信的源码根，不依赖 Server 的开发解释器或中间包。改用源码安装后，重新审阅交付内容和指纹。

下例使用独立的 `ROOT` 绝对路径及配套的 `tenon`，**两种来源任选其一**。先 `inspect`，人工核对来源、程序、依赖、服务和完整 `sha256-v1:…` 指纹，再设置 `FP` 执行对应的 `install`。指纹只核对交付内容，不证明发布者身份。指纹不符应停下重新审阅。

```sh
# 本地：在受信的 Eupho Server 仓库根执行
tenon --root "${ROOT:?}" inspect .
tenon --root "$ROOT" install . --approve --expected-fingerprint "${FP:?}"
```

```sh
# Git：核对解析出的提交；不要把凭据写入 URL
URL=https://github.com/eupho-project/eupho-server.git
tenon --root "${ROOT:?}" inspect --git "$URL" --ref dev
tenon --root "$ROOT" install --git "$URL" --ref dev --approve --expected-fingerprint "${FP:?}"
```

`dev` 只示范 Git 来源，不保证包含 0.17.0。联调时使用受审的配套修订。安装后从只读快照运行，不再读取原检出；Git 来源不会自动跟随分支切换程序。对上面的 Git 安装，管理员可查询 `outdated`（省略包名查全部），按记录的来源重新检查候选，再决定是否更新。仅对存储兼容的包更新使用下方命令，先停宿主、按[备份与回退要求](../../README.md#备份重建与回退)核对恢复能力。`--compatible` 不是存储转换工具，也不替代授权审核。**旧 Ear 库和外部 PG 不能靠更新程序接入 Core。**

```sh
tenon --root "$ROOT" outdated eupho.core
tenon --root "$ROOT" inspect --git "$URL" --ref dev
# 审核新候选后另设 NEW_FP，包名不是模块 ID
tenon --root "$ROOT" upgrade --tracked eupho.core --approve --compatible --expected-fingerprint "${NEW_FP:?}"
```

### 首次启动与预热

支持 Linux x86_64 和 aarch64。准备 Bash、可访问的 `/proc/self/fd`、常用 GNU 工具（含 `sha256sum`、`mktemp`、`mv -T`）、`tar`、`gzip`、`flock` 和 Git。宿主从只读包根启动，清空继承环境，只传本模块独占的可写缓存绝对路径 `TENON_MODULE_CACHE`。`./run` 校验并解压随包 uv，按 Python 3.14.8 和 `uv.lock` 同步非开发依赖（含指定 Git 修订的 SDK），再运行 `src.eupho_core.tenon`。无需预装 uv、SDK 或保留开发环境；冷启动可能需要联网获取 Python、依赖和 SDK。每次启动共用 300000 毫秒，包括准备、初始化和就绪。

Core 在模块缓存内核验并准备 [PostgreSQL 17.12 程序](../../src/eupho_core/pg_tools.py)。首次下载使用 [Zonky Embedded PostgreSQL Binaries](https://github.com/zonkyio/embedded-postgres-binaries) 的 Maven Central Linux `amd64` / `arm64v8` 17.12.0 制品，锁定来源、长度和 SHA-256。需 glibc、libstdc++、libgcc 和受信 HTTPS 根证书，无需 JVM。制品由运行环境下载，不打入 Git 包；遵守上游封装的 Apache-2.0、[PostgreSQL License](https://www.postgresql.org/about/licence/) 和所带库的许可证。缓存不含数据库文件，不能拿缓存恢复实例。

若启动时不能联网或下载太慢，可在安装后、启用前用运行账号从**已安装的受审版本目录**预热。`PROGRAM` 是该版本在 `$ROOT/packages/eupho.core/` 下的绝对路径，不能指向开发检出。

```sh
umask 077
CACHE="${ROOT:?}/cache/eupho.core.main"
mkdir -p -m 700 "$CACHE" && (cd "${PROGRAM:?}" && env -i TENON_MODULE_CACHE="$CACHE" ./run --prewarm)
```

需要代理时，管理员可在上面的 `env -i` 后显式加上 `HTTPS_PROXY="${HTTPS_PROXY:?}"`。Server 联调和 `eupho_check` 动态验收也可从调用环境将 `HTTPS_PROXY` 传给受信 Core 的 `./run --prewarm`。这只用于启动前预热，不代表安装时或宿主启动模块时会透传代理。

预热不启动 HTTP、不读取实例配置。保留同机解释器和缓存供宿主复用；缓存不存业务数据，清除缓存、切换依赖或解释器后重新预热。同包模块也不共享缓存；按[配套模板](../developer/versions.md)所指定修订的说明逐模块预热。

## 复现

按[数据库验收](../../README.md#先跑一次完整验收)准备非 root 的 Linux 开发环境，另需 Rust 工具链。以下命令从 Eupho Server 仓库根目录执行。`HOST` 是独立、干净且已审阅的 Tenon 检出绝对路径；不要指向运行实例。

```sh
set -eu
: "${HOST:?请先设置 Tenon 源码根目录}"
TENON_REV=$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["tool"]["uv"]["sources"]["tenon-module-sdk"]["rev"])')
test "$(git -C "$HOST" rev-parse HEAD)" = "$TENON_REV"
test -z "$(git -C "$HOST" status --porcelain)"
(cd "$HOST" && cargo build --release --locked)
TENON="$HOST/target/release/tenon"
test -x "$TENON"
uv sync --locked --python 3.14.8
uv run --no-sync python -m tests.integration.source --tenon "$TENON"
for suite in native tenon processor app capabilities live_processor; do
    uv run --no-sync python -m "tests.integration.$suite" --tenon "$TENON"
done
```

[CI](../../.github/workflows/ci.yml) 先做[源码安装检查](../../tests/integration/source.py)，验证空缓存预热、协议 stdout、交付边界和独立导入，不启动业务。随后六项隔离联调中，凡运行 Core 的套件都从受信的 Server 仓库根直接安装 Core，并在已安装目录执行 `./run --prewarm`。每个新缓存首次[预热](#首次启动与预热)都可能联网。只传受信宿主二进制，驱动自行准备临时运行根、私有 PostgreSQL、回环 HTTP 和合成账号。不要传入已有数据库或真实材料。

| 验收 | 重点 |
|---|---|
| [native](../../tests/integration/native.py) | 自动初始化、合成上传和记录、数据库与模块进程故障、卸载重装 |
| [tenon](../../tests/integration/tenon.py) | 仅有 Core 的空目录、无 SDK 双文件处理器、动态许可、成功零条与打回、进程中断及迟到提交 |
| [processor](../../tests/integration/processor.py) | 最低依赖 4.0 的处理器、同服务多个提供者、单流多块读取、逐条暂存、账号隔离、撤权及重启 |
| [app](../../tests/integration/app.py) | App 3.0 准入、ZIP、JSON 与二进制、权限、换绑与服务变体 |
| [capabilities](../../tests/integration/capabilities.py) | 使用测试专用探针而非实际 Core，验证获准绑定、描述准入、角色冲突与离线撤权 |
| [live_processor](../../tests/integration/live_processor.py) | 4.1 上下文和 Pipe、部分成功、坏摘要与坏回执、打回、失联清理与同批次显式重试 |

## 模块作者验收

只想检查自己的软件包时，不必运行上面的六项 Core 套件。按[用 Core 检查源码包](../developer/testing.md)执行 `tools.eupho_check`。该指南统一维护静态检查、指纹审批、完整 `--module` 选择、合成样本和 App 检查命令。对 App，[检查器](../../tools/eupho_check.py)只在隔离环境启用后逐入口下载归档并核对长度与摘要，不执行页面，也不试调业务方法。

另验[空模板](https://github.com/eupho-project/eupho-package-template/tree/f8b65c38f4e530fb156626bc14a00a37c8c62521)时，先独立审阅模板提交及其测试脚本。`TEMPLATE` 是该版本的干净源码根，不能指向旧三模块快照。沿用上节的 `HOST`、`TENON`，在 Server 根执行：

```sh
: "${TEMPLATE:?请设置已审阅的空模板源码根}" "${TEMPLATE_REV:?请设置完整提交号}"
test "$(git -C "$TEMPLATE" rev-parse HEAD)" = "$TEMPLATE_REV" || exit 1
test -z "$(git -C "$TEMPLATE" status --porcelain)" || exit 1
TENON_TEST_SOURCE="${HOST:?}" uv run --no-sync python -m tests.integration.template \
    --tenon "${TENON:?}" --trusted-template "$TEMPLATE"
```

[联调入口](../../tests/integration/template.py)执行模板自己的 `tests/live.py`，传入本仓源码根与宿主二进制。它在临时根安装两包、预热并使用合成账号核对唯一应用、启用前后下载、300 字节 ZIP、未导出调用拒绝和撤销。不要向它传未审阅的 PR。这不是上述六项 CI 套件之一，也不验证真机 `ready()`。

## 普通模块与可选依赖

| 模块 | 提供 | 消费 |
|---|---|---|
| [eupho.core.main](../../package.toml) | `eupho.task_context` 4.1、`eupho.context` 3.0 | `eupho.processor` 2.0、`eupho.app` 3.0、`eupho.collector` 1.0，均可选 |
| [历史短文本处理器](#装配和授权示例)、[声音处理器](https://github.com/eupho-project/eupho-audio/tree/dev) | `eupho.processor` 2.0 | `eupho.task_context` 必要，最低 4.0；报告部分成功须要求 4.1 |
| 空模板 `example.blank.main` | `eupho.app` 3.0 | 不依赖 Core 反向服务 |
| [Eupho Records](https://github.com/eupho-project/eupho-records/tree/4337995c2a36fc5beda624fff8da92ab522969a9) `eupho.records.main` | `eupho.app` 3.0 | `eupho.context` 3.0，用于受保护调用 |

Core、App 和处理器均须在各自模块声明 `pipe = true`，不另授 Pipe 许可。Core 不等功能包 Ready 才启动。服务许可只决定宿主能否路由；通过[业务准入](role-services.md)后才进入在线目录。**同一系统用户下的受信任进程并非文件系统沙箱。**

更换应用版本前先核对[回调依赖](apps.md)、服务许可和应用私有数据兼容性。更新软件包不会为新实例建立账号授权，也不会把旧环境的私有分区带到新实例。客户端的临时 HTTP 通道不影响 RPC，不能恢复 2.0 App。回退时配套恢复宿主、Core、模块、许可、私有数据和客户端。

## 装配和授权示例

下面只用于独立合成环境，不是已有实例的升级步骤。优先使用上面的自动验收。需要手工核对许可时，从 Server 仓库根、同一 Bash 终端分段执行。沿用已审阅的 `TENON`。`EUPHO_CONFIG` 指向交付目录外、权限为 `0600` 的[首次启动配置](../../README.md#启用真实账号和存储)，使用独立回环端口和合成管理员凭据。

选一个受信、干净的功能包源码根作为 `PKG`，将 `PKG_REV` 设为审核过的完整提交。可选[空模板或 Records](#普通模块与可选依赖)；仅演练处理器时，使用[历史模板固定快照](https://github.com/eupho-project/eupho-package-template/tree/db409b1af1ca0f43c61317741db582f3a5c0a7dc)。不要在同一轮混装。先核对两个包的全部交付物及服务声明，再手动填写本次确认的完整 `sha256-v1:…` 指纹 `CORE_FP`、`PKG_FP`。

```sh
set -eu
umask 077
: "${TENON:?}" "${EUPHO_CONFIG:?}" "${PKG:?}" "${PKG_REV:?}"
test -f "$EUPHO_CONFIG"
test "$(git -C "$PKG" rev-parse HEAD)" = "$PKG_REV"
test -z "$(git -C "$PKG" status --porcelain)"
LAB=$(mktemp -d /tmp/eupho-tenon.XXXXXXXX)
RT="$LAB/runtime"
CORE=eupho.core.main
host() { "$TENON" --root "$RT" "$@"; }
host inspect "$PWD"
host inspect "$PKG"
```

```sh
host install "$PWD" --approve --expected-fingerprint "${CORE_FP:?}"
host install "$PKG" --approve --expected-fingerprint "${PKG_FP:?}"
install -m 600 "$EUPHO_CONFIG" "$RT/config/$CORE.toml"
host enable "$CORE"
```

如需[预热](#首次启动与预热)，令 `ROOT="$RT"`，按各包说明在已安装目录操作。以下两节按所选包**只执行一节**。首次启动就绪后从临时配置移除 `[initial_admin]`；从另一终端先核对 `/info` 的实例 ID、`normal` 和 `dev0-3`，再登录合成账号。演练后在宿主管理终端输入 `stop`，确认进程退出。手工创建的 `$LAB` 不会自动清理；核实实际路径与保留要求，勿清理已有运行根。

### 应用的最小服务许可

两种应用都需要 Core 消费 `eupho.app`、App 提供该服务。空模板到此即可，Records 另需反向读取记录的许可。按实际包设置 `APP`：

```sh
APP=example.blank.main  # 如果安装的是 Records，改为 eupho.records.main
host grant "$APP" provide eupho.app
host grant "$CORE" consume eupho.app
if [ "$APP" = eupho.records.main ]; then
    host grant "$CORE" provide eupho.context
    host grant "$APP" consume eupho.context
fi
host enable "$APP"
host run
```

按[在线授权](dev0-2.md#操作与并发)启用，核对 `frontend` 和 `exports`。空模板无需数据权限，不能试探 `index`、`load` 等业务方法。Records 只读本人记录，启用不等于批准 `records.read`。通过[客户端验收](dev0-2.md#desktop-与-phone-验收门槛)另测主页面就绪、拒绝与批准后的实际行为。

### 历史处理器演练

只在 `PKG` 为上述固定快照时运行。安装的是 `example.samples` 整包，**只启用 `example.samples.text_count`**，旧 App 不授予许可、不启用，也不运行旧模板的联调脚本。当前空模板没有处理器。

```sh
test "$PKG_REV" = db409b1af1ca0f43c61317741db582f3a5c0a7dc
PROC=example.samples.text_count
host grant "$CORE" provide eupho.task_context
host grant "$PROC" consume eupho.task_context
host grant "$PROC" provide eupho.processor
host grant "$CORE" consume eupho.processor
host enable "$PROC"
host run
```

按[在线授权](dev0-2.md#操作与并发)核对处理器身份并确认输入。首次上传 `type=text_note`、`format=null`、`media_type=text/plain` 的 UTF-8 文本 `你好，Eupho`，应得到 `字符数：8`。不要用已上传的同 ID 原件测试新授权。

在控制台输入 `revoke example.samples.text_count provide eupho.processor`，等在线目录移除该项；新上传不排队，本人旧授权和已发布记录仍在。输入 `grant example.samples.text_count provide eupho.processor` 后重新读取目录，复联不补算。

## 一次合成测量的时序

[整数数组探针](../../tests/fixtures/sample/main.py)与上面的历史短文本处理器是不同处理器，使用相同的[任务契约](live-tasks.md)：

```text
Core → Processor : eupho.processor.describe({})，准入后才进入在线目录
HTTP 首次收件     : 原件元数据、基础记录和符合条件的任务同事务提交
Core → Processor : start({handle,input})，input 仅含本次原件的必要元数据
Processor → Core : 回复 start {accepted:true}；后续回调独立执行，无需轮询和续租
Processor → Tenon: 非空原件用任务绑定创建 receive Pipe，保留读端
Processor → Core : open({handle,pipe_id})，Core 核验并领取写端，回复 {size}
Core → Processor : Pipe 顺序写入，处理器核对长度、摘要和 EOF
Processor → Core : 每条 emit({handle,record})，逐条等确认；允许零条
Processor → Core : complete({handle,size,sha256})、reject 或 fail
Core → PostgreSQL: 复核尝试、绑定、期限和授权快照，提交终态；成功才整批发布记录
```

`accepted` 和 `received` 都不等于数据库已提交。按[本人批次历史](../../API-Standard.md#处理任务)核对最终状态。绑定丢失时排队项取消，运行中的未提交项中断；撤销账号授权只取消本人排队项，已领取的尝试仍可完成。复联、重启和重传不自动重试，不能追回已经合法交付的字节。

## 不能据此推断的能力

示例只验证本机受信进程和合成输入。历史短文本处理器的 128 KiB 限额不是平台上传上限；业务打回不表示原件上传失败。联调不验证真实模型、生产运维、完整备份恢复或 Desktop、Phone 的可用性。涉及已有环境时先读[备份、重建与回退](../../README.md#备份重建与回退)。
