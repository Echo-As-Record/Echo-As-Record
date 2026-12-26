# 用 Core 检查成品

离线测试证明你的业务逻辑符合自己的预期。静态检查回答“这个包声明了什么”，动态检查回答“Core 能否接纳并调用这个模块”。三者不能互相替代。

## 准备配套工具

使用非 root 的 Linux 开发账号，准备 Git、rustup、C 链接器、Python 3.11+、uv、Python 3.14 和本机 Docker。下面用 Bash，假定 Cargo 使用默认输出目录。先在[模板根目录](getting-started.md#测试与打包)执行。默认检查 `dist`；若做了页面练习，将下一段的 `dist` 改为 `dist-ui`。

```bash
set -eu
TEMPLATE="$PWD"
PKG="$TEMPLATE/dist"
test -f "$PKG/package.toml"
cd ..
git clone https://github.com/Echo-As-Record/Echo-As-Record.git core
git -C core checkout --detach 2932cb316a3a4157d30d8066cd13e9b9d059af41
cd core
EAR="$PWD"
TENON_REV=$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["tool"]["uv"]["sources"]["tenon-module-sdk"]["rev"])')
git clone https://github.com/Echo-As-Record/tenon-host.git ../host
git -C ../host checkout --detach "$TENON_REV"
(cd ../host && cargo build --release --locked)
TENON="$(cd ../host && pwd)/target/release/tenon"
uv sync --locked --python 3.14
```

如果已有受信的配套检出，直接设置 `TEMPLATE`、`PKG`、`EAR`、`TENON` 四个绝对路径，核对[版本](versions.md)并在 Core 根同步锁定依赖。`ear_check` 需要开发依赖，不要加 `--no-dev`。不要把运行中的部署目录或真实数据库交给检查工具。

## 静态检查与人工核对

```bash
cd "$EAR"
uv run --locked python -m tools.ear_check package "$PKG" --tenon "$TENON"
```

预期列出 `example.samples.text_count`（processor）、`example.samples.daylist` 和 `example.samples.record_count`（app），以及 `fingerprint=sha256-v1:…`。这一步不启动模块。指纹只用于锁定受审内容，不能证明程序值得信任。

## 选一个模块动态验收

动态检查会以本机用户执行受信代码，不提供沙箱。工具为本次检查准备临时 Tenon、Core、无网络 PostgreSQL、回环 HTTP 和合成账号，只启用目标模块和 Core。检查来源、成品文件、服务声明、解释器与依赖，独立确认后手动粘贴 `fingerprint=` 右侧完整的值；成品变动后必须重新核对。

```bash
docker pull postgres:17-alpine
read -r -p '已审阅的完整指纹：' APPROVED
check() {
  uv run --locked python -m tools.ear_check "$1" "$PKG" \
    --tenon "$TENON" --approve "${APPROVED:?}" --module "$2" "${@:3}"
}
```

在同一终端按需选用以下命令。修改过模块身份的项目应替换完整 ID。

```bash
# 合成样本放在包外。确认结果为一条记录；工具不判断正文是否正确。
SAMPLE=$(mktemp)
printf '你好，Ear' > "$SAMPLE"
check processor example.samples.text_count --input "$SAMPLE" --type text_note --media-type text/plain

# 清单不需要记录权限。只检查默认页面、index、load，不写业务文档。
check app example.samples.daylist

# 只有统计应用需要在临时账号中明确授予记录读取权限。
check app example.samples.record_count --allow-records
```

处理器不带 `--input` 时只验准入。样本上限为 16 MiB，可加 `--format`、`--duration-ms`。等待默认 60 秒，`--timeout` 最多 1800 秒，不延长任务本身的期限。样本上限并不是具体算法的输入上限。用完核对并清理自己创建的临时样本。

## 验证三个模块协作

在同一终端运行。此命令会**重新装配模板源码**并在新的隔离实例执行全部模块，运行前要确认整份源码和工具可信。它不复用上一步只针对某个成品的审批或测试数据。

```bash
cd "$TEMPLATE"
"$EAR/.venv/bin/python" -ISB tests/live.py --ear "$EAR" \
  --ear-python "$EAR/.venv/bin/python" --tenon "$TENON"
```

- **处理器**：确认授权、首次收件、空文件零条、非法编码打回和撤权。做过字节数练习时，还要检查 `字符数：6，字节数：12`。
- **统计应用**：检查无权读取时的拒绝、跨页与跨日统计、两台设备的设置快照，以及同一账号下基础记录与处理器结果都能被统计。
- **清单应用**：确认无回调许可也能保存、并发旧修订被拒绝、账号分区和重启后的回执重放。两个合成 HTTP 会话不能代替真实客户端交互验收。

## 排查顺序

| 现象 | 先核对 |
| --- | --- |
| 静态检查失败 | 用的是成品目录吗？清单、入口权限和服务主版本是否匹配？ |
| 进程 Ready 但不在目录 | Core 是否通过 Tenon 运行？双向许可和 `describe` 有没有通过[准入](../development/role-services.md)？ |
| 没有预期结果 | 区分仅验准入、未匹配、成功零条、打回和失败。已有 ID 重传不会自动补算 |
| 保存成功但别的设备看不到 | 是否同一实例、账号、完整模块身份和日期？是否重新加载了最新修订？ |
| 统计读取被拒绝 | 核对服务依赖、方法 `needs`、用户同意和本次调用的句柄，不要自动补授 |

手动装配与最小服务许可参见 [Tenon 接入](../development/tenon.md#装配和授权示例)。
