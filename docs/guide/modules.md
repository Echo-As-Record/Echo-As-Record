# 安装和使用功能模块

如果只想保存文件、查看基础记录，不需要额外模块。想让新上传的录音自动转写，就安装处理器；想用一个页面浏览本人的记录，就安装应用。下面先说明如何给已有 Core 增加一个模块，末尾提供从零演练的命令。

## 给已有实例增加模块

1. **审核并安装包。** 核对[配套版本](../modules/versions.md)、来源和服务声明。停止宿主后，按[源码安装](install.md#源码安装与更新)检查并安装功能包，把示例中的来源换成该包的源码目录或 Git 仓库。不要重复安装 Core。安装只保存程序，不授予它访问账号数据的权限。
2. **授予服务许可。** 对照下表和清单，分别用 `tenon --root "$ROOT" grant 提供方模块ID provide 服务名` 和 `tenon --root "$ROOT" grant 消费方模块ID consume 服务名` 允许调用。反向调用另算一条。下方有[应用](#应用的最小服务许可)和[处理器](#历史处理器演练)的示例。
3. **启用并启动。** 用 `tenon --root "$ROOT" enable 模块ID` 启用选定模块，再运行宿主。`status` 显示 `Ready` 后，检查客户端的在线目录；能看到模块，才说明 Core 接受了它提供的能力。
4. **用户确认。** 处理器由本人确认可接收哪些输入；应用由本人启用，读取记录等能力另行批准。一个账号授权不会为其他账号开通。应用能下载页面，也不代表 Desktop 和 Phone 已完成 WebView 验收。

## 个人设置与授权

有个人设置的模块会在在线目录中标记 `has_settings`。即使尚未启用或授权，用户也能先保存偏好。保存设置不会授予数据权限或触发重算。处理器在领取任务时、应用在每次调用时取得设置快照。不要在个人设置里保存凭据。

处理器只会在**首次收件**时自动匹配在线且已获准的输入。后来才授权、升级、重新上线或重传都不会补算。处理已保存的原件需由本人[显式发起重处理](../api/tasks.md)。撤销处理器授权会取消排队项，已领取的任务仍可能产生记录。应用交付前和每次受保护调用时分别检查权限。

## 普通模块与可选依赖

| 模块 | 提供 | 消费 |
|---|---|---|
| [eupho.core.main](../../package.toml) | `eupho.task_context` 4.1、`eupho.context` 3.3（兼容最低 3.0、3.1、3.2） | `eupho.processor` 2.0、`eupho.app` 3.0、`eupho.collector` 1.0，均可选 |
| [历史短文本处理器](#装配和授权示例)、[声音处理器](https://github.com/eupho-project/eupho-audio/tree/dev) | `eupho.processor` 2.0 | `eupho.task_context` 必要，最低 4.0；报告部分成功须要求 4.1 |
| 空模板 `example.blank.main` | `eupho.app` 3.0 | 不依赖 Core 反向服务 |
| [Eupho Records](https://github.com/eupho-project/eupho-records/tree/4337995c2a36fc5beda624fff8da92ab522969a9) `eupho.records.main` | `eupho.app` 3.0 | `eupho.context` 3.0，用于受保护调用 |

Core、App 和处理器均须在各自模块声明 `pipe = true`，不另授 Pipe 许可。Core 不等功能包 Ready 才启动。服务许可只决定宿主能否路由；通过[业务准入](../protocol/services.md)后才进入在线目录。**同一系统用户下的受信任进程并非文件系统沙箱。**

更换应用版本前先核对[回调依赖](../protocol/app.md)、服务许可和应用私有数据兼容性。更新软件包不会为新实例建立账号授权，也不会把旧环境的私有分区带到新实例。客户端的临时 HTTP 通道不影响 RPC，不能恢复 2.0 App。回退时配套恢复宿主、Core、模块、许可、私有数据和客户端。

## 装配和授权示例

下面只用于独立合成环境，不是已有实例的升级步骤。开发者可优先使用[自动验收](../verification.md)。需要手工核对许可时，从 Server 仓库根、同一 Bash 终端分段执行。把 `TENON` 设为[配套宿主](install.md#准备配套的-tenon)二进制的绝对路径。`EUPHO_CONFIG` 指向交付目录外、权限为 `0600` 的[首次启动配置](install.md#创建管理员并启用-core)，使用独立回环端口和合成管理员凭据。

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
host init
host inspect "$PWD"
host inspect "$PKG"
```

```sh
host install "$PWD" --yes --expected-fingerprint "${CORE_FP:?}"
host install "$PKG" --yes --expected-fingerprint "${PKG_FP:?}"
install -m 600 "$EUPHO_CONFIG" "$RT/config/$CORE.toml"
host enable "$CORE"
```

如需[预热](install.md#首次启动与预热)，令 `ROOT="$RT"`，按各包说明在已安装目录操作。以下两节按所选包**只执行一节**。首次启动就绪后从临时配置移除 `[initial_admin]`；从另一终端先核对 `/info` 的实例 ID、`normal` 和 `dev0-3`，再登录合成账号。演练后在宿主管理终端输入 `stop`，确认进程退出。手工创建的 `$LAB` 不会自动清理；核实实际路径与保留要求，勿清理已有运行根。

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

按[在线授权](../api/compatibility.md#操作与并发)启用，核对 `frontend` 和 `exports`。空模板无需数据权限，不能试探 `index`、`load` 等业务方法。Records 只读本人记录，启用不等于批准 `records.read`。通过[客户端验收](../api/compatibility.md#desktop-与-phone-验收门槛)另测主页面就绪、拒绝与批准后的实际行为。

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

按[在线授权](../api/compatibility.md#操作与并发)核对处理器身份并确认输入。首次上传 `type=text_note`、`format=null`、`media_type=text/plain` 的 UTF-8 文本 `你好，Eupho`，应得到 `字符数：8`。不要用已上传的同 ID 原件测试新授权。

在控制台输入 `revoke example.samples.text_count provide eupho.processor`，等在线目录移除该项；新上传不排队，本人旧授权和已发布记录仍在。输入 `grant example.samples.text_count provide eupho.processor` 后重新读取目录，复联不补算。

## 不能据此推断的能力

示例只验证本机受信进程和合成输入。历史短文本处理器的 128 KiB 限额不是平台上传上限；业务打回不表示原件上传失败。联调不验证真实模型、生产运维、完整备份恢复或 Desktop、Phone 的可用性。涉及已有环境时先读[备份、重建与回退](backup.md)。
