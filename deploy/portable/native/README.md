---
audience: human
doc-type: guide
based-on: portable 私有账号目录轮廓、固定 CPython 发行归档和工作区锁定依赖
---

# Linux 原生离线包（x86-64 / glibc）

**发行边界：私有 Web/API 控制面。** 包里有自己的 CPython、编译扩展、锁定的服务依赖及 Web 资源；Web 与 API 同进程。不是源码启动脚本，不需要系统 Python、pip、uv、Docker、systemd 或首次联网安装。目标机须有兼容的 Linux x86-64 glibc 基础用户空间（含 `libgcc_s.so.1`、`libz.so.1`）、`/bin/sh`，并支持本地文件锁和 Linux abstract Unix socket。不要用 root 运行。此包**不提供 C32 账号运行隔离**，不会启动无用的 PostgreSQL/NATS，也不会将请求转到共享数据区；登录和管理入口不表示个人空间、录音、模型或端到端流水线可用。

## 收到发行包后

从可信发布方核对独立提供的 SHA256，在自己的目录里解压。保持整棵解压目录，不要只复制启动脚本。

```sh
tar -xzf ear-portable-linux-x86_64.tar.gz
./ear-portable/ear
```

浏览器打开 `http://127.0.0.1:18186/`。只监听 IPv4 回环，不支持指定公共监听地址。第一次生成 owner，凭据仅在本机私有交接文件中（启动时打印路径，不打印内容）。不要上传或分享凭据。默认前台运行；Ctrl+C 优雅停止。另一个同用户终端可执行以下命令，无需查 PID：

```sh
./ear-portable/ear status
./ear-portable/ear stop
./ear-portable/ear                  # 原地重启，不重新发凭据
```

端口占用时不接管现有进程。可在**首次启动**时选择 `./ear-portable/ear run --port 18286`，以后使用同一端口。配置不一致、私有目录不安全、初始化不完整时停止，不帮你删除/修复/覆盖旧数据。

| 状态 | XDG 路径（未设置变量时的默认值） |
| --- | --- |
| API 配置 | `${XDG_CONFIG_HOME:-$HOME/.config}/ear-portable/config/api.json` |
| 账号与持久数据 | `${XDG_DATA_HOME:-$HOME/.local/share}/ear-portable/data/` |
| 私有 owner 交接 | `${XDG_STATE_HOME:-$HOME/.local/state}/ear-portable/handoff/owner.json` |

应用子目录须为本用户所有、0700，不能经过符号链接；使用独立、可信、支持本地 `flock` 的文件系统。控制套接字是按数据目录标识隔离的临时内核对象，不存 PID、不向日志写凭据；重启和 stop/status 使用相同 XDG 设置。停止后一起备份上述目录，保留权限；换包不应删除或重建状态。

## 发布方构建与验证（不是用户首次启动步骤）

需要 Linux x86-64、Python 3.12+、uv、足够临时空间。使用可信仓库 checkout；uv 在**制包时**按工作区锁文件构建非 editable 的 `ear-api` 与传递依赖。下载 [python-build-standalone 固定版解释器](https://github.com/astral-sh/python-build-standalone/releases/download/20260901/cpython-3.12.14%2B20260901-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz)；builder 自行校验 SHA256 `72748da13197c1fb161e3afeef20a6a385ff24f2165e6e2758e47008e7faba4c`，不接受任意宿主 Python 或 virtualenv 作为替代。缓存充分时可设 `UV_OFFLINE=1` 构建。`--output` 不覆盖已有文件。

```sh
python3 deploy/portable/native/build.py --python-archive /path/to/python.tar.gz \
  --scratch /path/to/private-scratch --output /path/to/ear-portable-linux-x86_64.tar.gz
sha256sum /path/to/ear-portable-linux-x86_64.tar.gz
EAR_PORTABLE_NATIVE_ARCHIVE=/path/to/ear-portable-linux-x86_64.tar.gz \
  uv run --locked pytest -q tests/test_portable_native*.py
```

归档验收在 Linux 测试机使用 `libseccomp.so.2` 禁止被启动的服务及其子进程调用 `connect(2)`，同时清空命令搜索路径并使用全新的 XDG 目录。该库不是最终用户的启动依赖。另设 `EAR_PORTABLE_CHROME=/path/to/chromium` 可在该测试的合成实例上用无头浏览器创建并登录普通账号，重启后再核对账号目录；浏览器验收机另需 Node.js。

### 从 Git 提交构建完整候选包

下列步骤在**发布机器**上完成。仅运行前面的 `build.py --python-archive ...` 会得到用于开发验证的账号目录包，不含数据库、消息服务和隔离工作进程。正式候选请使用 `release.py`。

发布验收使用 `release.py` 从指定提交的 `git archive` 构建，而非打包当前工作树或复用测试机上的程序。维护者需 Python 3.12+、Docker、上文的固定解释器归档和[官方 PostgreSQL 17.12 源码](https://ftp.postgresql.org/pub/source/v17.12/postgresql-17.12.tar.bz2)。另需[官方 Linux x86-64 NATS 2.11.15 归档](https://github.com/nats-io/nats-server/releases/tag/v2.11.15)。构建器核验这三份输入后，在固定 Debian 12 基线上构建。另需 [Bubblewrap 0.13.1 官方源码](https://github.com/containers/bubblewrap/releases/download/v0.13.1/bubblewrap-0.13.1.tar.xz)，SHA256 `0e85c8702248b8dd64144f594147553650cdd0e4c951690345faace79c217c4d`。可显式传入 `--bwrap-source`，否则 `release.py` 在发布主机用 curl 下载并校验，再只读挂入构建容器，编译前再次校验。Docker、编译器和下载仅用于发布方制包，不是用户启动的前置依赖。

构建输出自带非 setuid、无文件能力的 `bwrap` 和对应 `libcap`、`libseccomp`、只读的工作进程程序树 `rootfs`、独立的受信 `control` 模块以及 `notices` 里的版权、许可证、Bubblewrap 对应源码与所用 Debian 软件包版本。正式分发时还须按各许可证提供对应上游源代码。隔离工作进程要求内核和站点策略允许非特权用户命名空间、挂载隔离、seccomp 等[运行条件](../isolation/README.md)；辅助程序存在不表示内核允许开通。不要用 setuid、特权容器或关闭宿主策略来解决此类拒绝。

```sh
sha=$(git rev-parse HEAD)
python3 deploy/portable/native/release.py --revision "$sha" --python-archive /path/to/python.tar.gz \
  --postgres-source /path/to/postgresql-17.12.tar.bz2 --nats-archive /path/to/nats-server-v2.11.15-linux-amd64.tar.gz \
  --scratch /private/build --output /private/out/ear.tar.gz
EAR_PORTABLE_DATABASE_ARCHIVE=/private/out/ear.tar.gz EAR_PORTABLE_SOURCE_COMMIT="$sha" \
  uv run --locked pytest -q tests/test_portable_native_postgres.py
```

归档内的 `SOURCE_COMMIT` 可用于核对测试对象。数据库验收在搬移后的目录运行真实 PostgreSQL，无需主机 PostgreSQL：首次创建专属集群、使用 SCRAM 和私有 Unix 套接字，用正式账号建库逻辑创建两户，验证各自读写、双向跨库拒绝和重启保留。部分状态或实例标识不匹配时不接管。**这是数据库组件验收，不是 WebUI 已就绪**；普通 `./ear` 尚不启动该组件、不更改既有账号，也不自动升级。私有数据库控制目录只交给受信进程，不能作为同 UID 账号进程之间的隔离手段。

普通测试只覆盖生命周期与安全约束；不传真实归档时，归档解压/移位、隔离 PATH 启动、真实认证、停止与重启的测试标为 skipped，不能据此宣称验证了可交付包。目标发行版与 glibc 兼容性需要在目标机测试，不能以构建主机测试代替。
