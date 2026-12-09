---
audience: human
doc-type: guide
based-on: Linux x86-64 完整候选包、私有数据库、账号进程隔离与双账号验收
---

# Linux 原生离线包（x86-64 / glibc）

使用**完整候选包**，不是源码中的单个启动脚本。包中包含 CPython、Web/API、PostgreSQL、NATS 和非 setuid 的 Bubblewrap。目标机无需 Docker、systemd、系统 Python、pip 或首次联网安装。当前用于本地试用，未完成生产发布验收。

## 安装与登录

要求 Linux x86-64、兼容的 glibc（构建基线 Debian 12）、`libgcc_s.so.1`、`libz.so.1`、`/bin/sh`，本地文件锁、Unix 套接字、seccomp 和**允许非特权用户命名空间**的内核及站点策略。以普通用户在可信私有目录中操作，先与独立取得的 SHA-256 核对，再解压：

```sh
sha256sum ear-portable-linux-x86_64.tar.gz
tar -xzf ear-portable-linux-x86_64.tar.gz
cd ear-portable
./ear start
```

`start` 等待本次启动的后台进程完成检查后返回，只监听 `http://127.0.0.1:18186/`。首次可改用 `./ear start --port 18286`，此后每次启动和重启保持相同端口。远程访问请转发同一回环端口，浏览器使用 `127.0.0.1`，不要改用 `localhost` 或公开监听。

1. 启动时只打印 `owner` 交接文件路径。在可信本机私下读取 `credential`，用它登录网页；不要把文件或令牌放进聊天、日志、URL 或仓库。
2. 管理员在「设置 → 账号管理」创建普通账号，立即保存只显示一次的新令牌，私下交给本人。
3. 在「设置 → 账号」退出并切换账号。用普通用户令牌登录，点「初始化个人数据环境」。等待「个人数据环境已就绪」后再使用个人设置。当前不执行录音任务、模型调用或 GPU 推理。

## 仓库外的站点配置

无需配置即可启动。所有命令默认查找 `${XDG_CONFIG_HOME:-$HOME/.config}/ear-portable/config.toml`，也可每次用同一个绝对路径，如 `./ear start --config "$HOME/private/ear.toml"`。指定文件必须存在。文件属于当前用户、权限 `0600` 或 `0400`、单链接、最大 64 KiB。新建目录使用 `0700`，不经过符号链接。不要覆盖内部基线或在程序目录内保存站点参数。

```toml
[server]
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

- 以上均为可省略的默认值。命令行 `--port`、`--external-origin` 优先于 `EAR_PORT`、`EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN`，其次是文件和内置值。若已有 TLS 代理，可设置 `external_origin = "https://ear.example.test"`，空字符串撤销。参见[入口约束](../../../docs/proposals/portable-distributions.md#发行与站点配置分离)。
- `paths` 为 **XDG 根目录**，不是下表中的最终子目录，接受绝对路径或 `~/`。`XDG_CONFIG_HOME`、`XDG_DATA_HOME`、`XDG_STATE_HOME` 优先于对应字段。文件只查找一次，`paths.config` 不会触发第二次查找。沿用旧部署时先核对三个根和原端口；不能通过改路径迁移数据。
- 配置不热加载。所有命令用同一用户、同一配置和环境；目标实例由实际数据目录确定。原有外部启动器仍可传参数和环境，不会自动加载 shell 或宿主服务环境文件。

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
- `running`（退出码 0）表示回环 Web 探针、数据库查询和开通监督线程检查通过。状态还显示运行秒数、端口及活跃账号初始化计数，不含账号名；不保证每户实时健康或任务完成。`stopped` 返回 3；`starting`、`stopping`、`degraded` 或检查失败返回 1。旧进程可能只报告 `listening`，不等于上述检查通过。
- `stop` 等待正常收尾，已停止时可重复执行。`restart` 仅重启运行中的实例，先核对原基线和路径，再等待停止确认，最后后台启动。并发操作可能被拒绝；启动失败、超时或停止未确认时先查状态及日志，不强杀、不自动回滚。升级前正常停机，备份上表三处 XDG 应用目录和外部配置及权限，再用新包 `start`。不会重新签发凭据。
- `logs` 默认最近 50 行，`--tail` 接受 0–10000；`-f` 跨轮转跟踪，Ctrl+C 结束。仅记录生命周期阶段及脱敏故障位置，不收集请求、凭据或子进程原始输出。日志级别为 `info`、`warning` 或 `error`，单文件限制 1–1024 MiB，保留 1–100 份（计入当前文件）。

- **启动失败**：记录错误类型、文件和行号。先查端口、磁盘、XDG 目录和[隔离要求](../isolation/README.md)。应用目录须属于当前用户、权限 `0700`，路径不能经符号链接，父目录不能允许组或其他人写入。首次安装可为不合规的 XDG 根指定独立私有绝对路径。如果 XDG 路径使 PostgreSQL 套接字地址达到 108 字节，[数据库启动器](cluster.py)会通过固定的目录描述符访问原私有套接字，不用迁移数据或改用共享临时目录。
- **初始化未完成**：点「重新检查状态」。若持续等待或提示联系管理员，保留原实例、错误阶段和版本。不要删进程文件、回执或目录，不要用 root、setuid 或关闭宿主保护绕过失败。
- **旧版状态**：启动时核对原账号目录和实例标记，自动添加个人运行资源，不改写基线配置。可用[旧版升级验收](../../../tests/test_portable_directory_upgrade.py)检查原凭据和网页开通；两个版本要使用同一 XDG 路径和端口，不要手动关闭 `account_directory_only`、换数据路径或接管其他部署。

## 从 Git 提交构建完整候选包

以下仅供制包者和测试人员。Linux x86-64 上需 Python 3.12+、Git、Docker、可用的构建缓存或网络，以及已建好的私有临时目录和输出目录。[构建器](release.py)从指定提交导出干净快照，核对 [CPython 3.12.14](https://github.com/astral-sh/python-build-standalone/releases/download/20260901/cpython-3.12.14%2B20260901-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz)、[PostgreSQL 17.12](https://ftp.postgresql.org/pub/source/v17.12/postgresql-17.12.tar.bz2)、[NATS 2.11.15](https://github.com/nats-io/nats-server/releases/tag/v2.11.15) 和 [Bubblewrap 0.13.1](https://github.com/containers/bubblewrap/releases/download/v0.13.1/bubblewrap-0.13.1.tar.xz) 的固定摘要。未传 `--bwrap-source` 时由构建机用 curl 下载。正式再分发还须核对 `notices`、许可证和对应源码提供义务。

```sh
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

用包内 `SOURCE_COMMIT` 核对源码版本。验收机另需 uv、Node.js 和 Chromium；[归档测试](../../../tests/test_portable_native_release.py)使用独立 XDG 目录，验证双账号网页开通、开关隔离和正常重启。反馈写入、重放与交叉 ID 拒绝另用认证 HTTP 检查。未指定真实归档时跳过的用例不能作为发行证据。详见[验收范围](../../../docs/proposals/portable-distributions.md)。
