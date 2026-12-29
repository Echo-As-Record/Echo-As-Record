# 安装与启动

以下步骤在一台 Linux 主机上启动新的 Core 0.17.0 实例，默认仅本机可访问。Tenon 下使用同一系统账号的模块不受文件系统沙箱保护，只安装可信的软件包。已有实例请先看[备份、升级与恢复](backup.md)，不要用空目录代替原来的数据盘。

## 准备配套的 Tenon

使用非 root 账号，准备一条独立、稳定且可写的短绝对路径作为运行根。源码放在运行根之外。下文使用 Bash，示例中的路径需预先分配给运行账号。

```bash
ROOT=/opt/tenon/runtime
```

本版使用 [项目依赖](../../pyproject.toml)锁定的 [Tenon b2a6767](https://github.com/eupho-project/tenon-host/tree/b2a6767ccabf648ef1b9d20d6e86dabde135858a)。已有配套二进制可直接放入 `PATH`。使用 Cargo 默认安装目录时，确保 `$HOME/.cargo/bin` 在 `PATH` 中。若从源码构建，先准备 Git、Rust 1.91.1、Cargo 和 C 链接器，再在独立目录执行：

```bash
git clone https://github.com/eupho-project/tenon-host.git tenon-host
(
  cd tenon-host &&
  git checkout --detach b2a6767ccabf648ef1b9d20d6e86dabde135858a &&
  cargo install --locked --path .
)
tenon --version
```

在**新实例的空目录**初始化一次。`--root` 省略时使用当前目录；本指南始终指定运行根，避免把源码目录当成运行根。运行根应由运行账号所有，组和其他用户不可写。若末级目录尚不存在，上级目录必须已存在。

```bash
tenon --root "${ROOT:?}" init
```

已有运行根不要再次执行 `init`。若旧宿主留下的目录缺少 `tenon.toml`，先停写并[备份](backup.md)，保留原宿主和数据，不要清空目录或自行伪造标记。

支持 Linux x86_64 和 aarch64。准备 Bash、可访问的 `/proc/self/fd`、常用 GNU 工具（含 `sha256sum`、`mktemp`、`mv -T`）、`tar`、`gzip`、`flock` 和 Git。宿主从只读包根启动，默认不继承代理设置，并传入本模块独占的可写缓存绝对路径 `TENON_MODULE_CACHE`。`./run` 校验并解压随包 uv，按 Python 3.14.8 和 `uv.lock` 同步非开发依赖（含指定 Git 修订的 SDK），再运行 `src.eupho_core.tenon`。无需预装 uv、SDK 或保留开发环境；冷启动可能需要联网获取 Python、依赖和 SDK。准备依赖、初始化和报告就绪共用 5 分钟启动时限。

Core 在模块缓存内核验并准备 [PostgreSQL 17.12 程序](../../src/eupho_core/pg_tools.py)。首次下载使用 [Zonky Embedded PostgreSQL Binaries](https://github.com/zonkyio/embedded-postgres-binaries) 的 Maven Central Linux `amd64` / `arm64v8` 17.12.0 制品，锁定来源、长度和 SHA-256。需 glibc、libstdc++、libgcc 和受信 HTTPS 根证书，无需 JVM。制品由运行环境下载，不打入 Git 包；遵守上游封装的 Apache-2.0、[PostgreSQL License](https://www.postgresql.org/about/licence/) 和所带库的许可证。缓存不含数据库文件，不能拿缓存恢复实例。

## 源码安装与更新

[根清单](../../package.toml)定义包 `eupho.core` 和模块 `eupho.core.main`。Tenon 自动包含根清单，按 `[package].files` 递归交付 `src/`、`vendor/` 的全部内容，另选根目录的 `run`、`.python-version`、`uv.lock` 和 `pyproject.toml`。不支持 glob 或排除规则。安装不执行包代码。

本地安装读取实际文件，不按 Git 跟踪状态筛选。选中目录里的 `__pycache__/` 和其他未跟踪文件即使被 Git 忽略，也会随包交付并影响指纹。实例配置、凭据、开发环境和测试数据应放在交付范围外。

下例使用独立的 `ROOT` 绝对路径及配套的 `tenon`，**两种来源任选其一**。先 `inspect`，人工核对来源、程序、依赖、服务和完整 `sha256-v1:…` 指纹，再设置 `FP` 执行对应的 `install`。指纹只核对交付内容，不证明发布者身份。指纹不符应停下重新审阅。示例中的 `--yes` 表示确认安装，`--expected-fingerprint` 限定允许安装的内容；默认不启用，也不授予服务许可。

### 从本地安装

在受信的 Eupho Server 仓库根执行。先检查输出，再输入你已独立核准的完整指纹。

```bash
tenon --root "${ROOT:?}" inspect .
read -r -p '已核准的整包指纹：' FP
tenon --root "$ROOT" install . --yes --expected-fingerprint "${FP:?}"
```

### 从 Git 安装

如果不使用本地检出，在同一终端执行以下命令。`dev` 是可变分支；若要复现特定版本，请把 `REF` 设为受审的完整提交号。不要把凭据写进 URL。

```bash
URL=https://github.com/eupho-project/eupho-server.git
REF=dev
tenon --root "${ROOT:?}" inspect --git "$URL" --ref "$REF"
read -r -p '已核准的整包指纹：' FP
tenon --root "$ROOT" install --git "$URL" --ref "$REF" --yes --expected-fingerprint "${FP:?}"
```

安装只创建只读快照，不启动程序、不建库，也不会跟随分支自动更新。已有安装请走[更新流程](backup.md#更新程序)。

## 首次启动与预热

网络正常时可以直接[配置管理员并启动](#创建管理员并启用-core)。若启动时不能联网或下载太慢，可在安装后、启用前用运行账号从**已安装的受审版本目录**预热。`PROGRAM` 是该版本在 `$ROOT/packages/eupho.core/` 下的绝对路径，不能指向开发检出。

```sh
umask 077
CACHE="${ROOT:?}/cache/eupho.core.main"
mkdir -p -m 700 "$CACHE" && (cd "${PROGRAM:?}" && env -i TENON_MODULE_CACHE="$CACHE" ./run --prewarm)
```

需要代理时，管理员可在上面的 `env -i` 后显式加上 `HTTPS_PROXY="${HTTPS_PROXY:?}"`。Server 联调和 `eupho_check` 动态验收也可从调用环境将 `HTTPS_PROXY` 传给受信 Core 的 `./run --prewarm`。预热时传入的变量不会保存在运行配置里。若运行时确实需要代理，`run --inherit-proxy` 会对该宿主启动的所有模块生效，先核对信任范围。

预热不启动 HTTP、不读取实例配置。保留同机解释器和缓存供宿主复用；缓存不存业务数据，清除缓存、切换依赖或解释器后重新预热。同包模块也不共享缓存；按[配套模板](../modules/versions.md)所指定修订的说明逐模块预热。

## 创建管理员并启用 Core

1. 检查 `$ROOT/data/eupho.core.main` 所在的挂载点。新实例应使用空的数据根。若本应有数据却看到空目录，立即停止，先排查挂载。
2. 在 `$ROOT/config/eupho.core.main.toml` 创建仅运行账号可读写的文件（`0600`），按[配置示例](configuration.md#首次管理员)设置用户名和唯一强密码。没有有效的初始管理员配置，空实例不会建库。
3. 启用模块。这里用的是三段模块 ID，不是安装时的包名。

```bash
tenon --root "${ROOT:?}" enable eupho.core.main
```

## 启动或重启

```bash
tenon --root "${ROOT:?}" run
```

在宿主管理终端输入 `status`，等待 `eupho.core.main` 进入 `Ready`。**首次就绪后，立即从配置文件中移除整个 `[initial_admin]` 段**，不要留下明文密码。配置文件中保留 `[server]`。

## 验证服务

另开终端检查默认端口。若已改端口，请相应修改地址。

```bash
curl -fsS http://127.0.0.1:8001/health/live
curl -fsS http://127.0.0.1:8001/info
```

- 第一条应返回 `{"status":"ok"}`，只证明 HTTP 进程存活。
- 第二条应显示 `mode` 为 `normal`，默认 `api_versions` 仅含 `dev0-3`。记下 `instance_id`，以后连接时核对；不能只按服务器地址判断。
- 用初始管理员登录，确认能读取[实例设置](configuration.md#实例设置)。公开注册默认关闭。若检查失败，先看[故障排查](troubleshooting.md)。

在宿主管理终端输入 `stop` 停止宿主，再次启动只需运行上面的 `run`。已有实例不重复创建管理员。跨设备使用前先[配置安全入口](configuration.md#跨设备访问)。
