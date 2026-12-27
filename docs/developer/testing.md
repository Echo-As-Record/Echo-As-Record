# 用 Core 检查源码包

离线测试证明你的业务逻辑符合自己的预期。静态检查回答“这个包声明了什么”，动态检查回答“Core 能否接纳并调用这个模块”。三者不能互相替代。

## 准备配套工具

使用非 root 的 Linux 开发账号，准备 Git、rustup、C 链接器、uv 和 Python 3.14.8；动态验收另需[私有数据库的运行依赖](../development/tenon.md#首次启动与预热)。下面用 Bash，假定 Cargo 使用默认输出目录。先在[模板根目录](getting-started.md#测试与源码交付)执行。`EUPHO_REV` 是所读指南对应、经审阅的 Eupho Server 完整提交号。

```bash
set -eu
TEMPLATE="$PWD"
PKG="$TEMPLATE"
test -f "$PKG/package.toml"
cd ..
git clone https://github.com/eupho-project/eupho-server.git core
git -C core checkout --detach "${EUPHO_REV:?请设置配套的 Eupho Server 完整提交}"
cd core
EUPHO="$PWD"
TENON_REV=$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["tool"]["uv"]["sources"]["tenon-module-sdk"]["rev"])')
git clone https://github.com/eupho-project/tenon-host.git ../host
git -C ../host checkout --detach "$TENON_REV"
(cd ../host && cargo build --release --locked)
TENON="$(cd ../host && pwd)/target/release/tenon"
uv sync --locked --python 3.14.8
```

已有受信检出时直接设置上述绝对路径，核对[版本](versions.md)并在 Core 根同步锁定依赖。`EUPHO` 和 `PKG` 只指向受信的 Core 和待验包源码根，均须含 `package.toml`；不用中间产物或运行中的部署目录。Git 来源先检出要验收的提交，`eupho_check` 不代替宿主的[来源管理](../development/tenon.md#源码安装与更新)。`eupho_check` 需要开发依赖，不要加 `--no-dev`，不要连接真实数据库。

## 静态检查与人工核对

```bash
cd "$EUPHO"
uv run --locked python -m tools.eupho_check package "$PKG" --tenon "$TENON"
```

预期列出 `example.samples.text_count`（processor）、`example.samples.daylist` 和 `example.samples.record_count`（app），以及 `fingerprint=sha256-v1:…`。这一步不启动模块。指纹只用于锁定受审内容，不能证明程序值得信任。

## 选一个模块动态验收

动态检查以本机用户执行代码，**不提供沙箱**。工具准备临时 Tenon 运行根、仅本地套接字的私有 PostgreSQL、回环 HTTP 和合成账号，从源码根直接安装 Core 和待验包，只启用 Core 和目标模块。启动前对已安装的 Core 执行 [`./run --prewarm`](../development/tenon.md#首次启动与预热)；Core 预热和目标模块首次启动都可能联网。

先检查来源、交付文件、服务声明、解释器与依赖，独立确认后手动粘贴待验包 `fingerprint=` 右侧完整的值。交付内容变动后必须重新核对，递归目录里的本地缓存和未跟踪文件也会影响指纹。

```bash
read -r -p '已审阅的完整指纹：' APPROVED
check() {
  uv run --locked python -m tools.eupho_check "$1" "$PKG" \
    --tenon "$TENON" --approve "${APPROVED:?}" --module "$2" "${@:3}"
}
```

在同一终端按需选用以下命令。修改过模块身份的项目应替换完整 ID。

```bash
# 合成样本放在包外。确认结果为一条记录；工具不判断正文是否正确。
SAMPLE=$(mktemp)
printf '你好，Eupho' > "$SAMPLE"
check processor example.samples.text_count --input "$SAMPLE" --type text_note --media-type text/plain

# 清单不需要记录权限。只检查默认页面、index、load，不写业务文档。
check app example.samples.daylist

# 只有统计应用需要在临时账号中明确授予记录读取权限。
check app example.samples.record_count --allow-records
```

处理器不带 `--input` 时只验准入。样本上限为 16 MiB，可加 `--format`、`--duration-ms`。模块启动按清单的 `startup_timeout_ms` 等待。处理器任务的检查默认等待 60 秒，`--timeout` 最多 1800 秒，不延长任务本身的期限。样本上限并不是具体算法的输入上限。用完核对并清理自己创建的临时样本。

## 验证三个模块协作

先核对[版本表](versions.md)指定的 `TEMPLATE_REV` 和本地改动，确认两个仓库的源码及工具可信。确认模板和 Core 都使用支持目录交付的版本。

在同一终端用 Python 3.14.8 运行。[联调入口](../../tests/integration/template.py)将当前 Core 源码根和宿主交给配套模板的 `tests/live.py`，由模板统一完成初始化和业务断言。这会执行源码包以外的测试代码，必须审核整个检出，不能只确认包指纹。脚本在新的隔离实例中从源码根安装 Core 和模板，逐模块预热缓存，再运行 Core 和三个示例模块。首次预热可能联网；不复用上一步的指纹审批或测试数据。

```bash
cd "$EUPHO"
uv run --locked python -B -m tests.integration.template --trusted-template "$TEMPLATE" --tenon "$TENON"
```

- **处理器**：确认授权、首次收件、128 KiB 跨块读取、空文件零条、非法编码打回和撤权。做过字节数练习时，还要检查 `字符数：8，字节数：14`。
- **统计应用**：检查无权读取时的拒绝、跨页与跨日统计、两台设备的设置快照，以及同一账号下基础记录与处理器结果都能被统计。
- **清单应用**：确认无回调许可也能保存、并发旧修订被拒绝、账号分区和重启后的回执重放。两个合成 HTTP 会话不能代替真实客户端交互验收。

## 排查顺序

| 现象 | 先核对 |
| --- | --- |
| 静态检查失败 | 是否指向含根清单的包目录？清单、入口权限和服务主版本是否匹配？ |
| 进程 Ready 但不在目录 | Core 是否通过 Tenon 运行？双向许可和 `describe` 有没有通过[准入](../development/role-services.md)？ |
| 没有预期结果 | 区分仅验准入、未匹配、成功零条、打回和失败。已有 ID 重传不会自动补算 |
| 保存成功但别的设备看不到 | 是否同一实例、账号、完整模块身份和日期？是否重新加载了最新修订？ |
| 统计读取被拒绝 | 核对服务依赖、方法 `needs`、用户同意和本次调用的句柄，不要自动补授 |

手动安装与最小服务许可参见 [Tenon 接入](../development/tenon.md#装配和授权示例)。
