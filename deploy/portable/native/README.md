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
./ear-portable/ear
```

默认前台运行，只监听 `http://127.0.0.1:18186/`。首次可改用 `./ear-portable/ear run --port 18286`，此后保持相同端口。远程访问请转发同一回环端口，浏览器使用 `127.0.0.1`，不要改用 `localhost` 或公开监听。

1. 启动时只打印 `owner` 交接文件路径。在可信本机私下读取 `credential`，用它登录网页；不要把文件或令牌放进聊天、日志、URL 或仓库。
2. 管理员在「设置 → 账号管理」创建普通账号，立即保存只显示一次的新令牌，私下交给本人。
3. 在「设置 → 账号」退出并切换账号。用普通用户令牌登录，点「初始化个人数据环境」。等待「个人数据环境已就绪」后再使用个人设置。当前不执行录音任务、模型调用或 GPU 推理。

## 仓库外的站点配置

由外部启动器设置 XDG 目录并传入原 `--port`。若已有 TLS 反向代理，可在该启动器的私有环境中设置 `EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN=https://ear.example.test`，再运行原包。默认不启用。不要修改发行目录或引导配置。参见[入口约束](../../../docs/proposals/portable-distributions.md#发行与站点配置分离)。

## 状态、重启与诊断

| 内容 | 默认位置（可由对应的 XDG 环境变量指定） |
|---|---|
| 基线配置 | `${XDG_CONFIG_HOME:-$HOME/.config}/ear-portable/config/api.json` |
| 身份、个人资源、数据库和消息数据 | `${XDG_DATA_HOME:-$HOME/.local/share}/ear-portable/data/` |
| 首次管理员交接（`0600`） | `${XDG_STATE_HOME:-$HOME/.local/state}/ear-portable/handoff/owner.json` |

另开终端，用相同用户及 XDG 设置运行 `./ear-portable/ear status` 或 `./ear-portable/ear stop`。`listening` 只表示 Web 正在监听。也可在前台按 Ctrl+C，等待正常退出，再用原命令启动。停写后一起备份三处完整目录及权限。重启不会重新签发凭据。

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
