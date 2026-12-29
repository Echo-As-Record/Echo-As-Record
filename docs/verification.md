# Core 集成验证

以下命令仅供开发和验收，使用临时运行根、私有数据库和合成材料。验收完成后环境会销毁。部署可长期使用的实例请看[安装与启动](guide/install.md)。

## 先跑一次完整验收

使用非 root 的 Linux 账号，在仓库根目录准备 [uv](https://docs.astral.sh/uv/getting-started/installation/) 和 Python 3.14.8。测试复用 Core 的 PostgreSQL 17 下载和校验流程，不需要 Docker 或系统数据库。请确保 `/var/tmp` 可执行程序且有足够空间；没有预备的下载材料时需要联网。

```sh
uv run --locked python -m tests.integration.server
```

[数据库验收](../tests/integration/server.py)用合成材料运行全套 `unittest`。它创建临时集群，只监听私有 Unix Socket，不连接已有实例。每个用例独立建库、用完即回收，验收结束后停止集群并清理临时目录。另需运行[原生安装验收](../tests/integration/native.py)，使用真实宿主和模块自己的 PostgreSQL，验证首次启动、管理员设置、合成 WAV 上传、记录编辑、异常退出、卸载重装后身份与数据恢复。临时环境会销毁，不用于留存文件。

## 复现

按[数据库验收](#先跑一次完整验收)准备非 root 的 Linux 开发环境，另需 Rust 工具链。以下命令从 Eupho Server 仓库根目录执行。`HOST` 是独立、干净且已审阅的 Tenon 检出绝对路径；不要指向运行实例。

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

[CI](../.github/workflows/ci.yml) 先做[源码安装检查](../tests/integration/source.py)，验证空缓存预热、协议 stdout、交付边界和独立导入，不启动业务。随后六项隔离联调中，凡运行 Core 的套件都从受信的 Server 仓库根直接安装 Core，并在已安装目录执行 `./run --prewarm`。每个新缓存首次[预热](guide/install.md#首次启动与预热)都可能联网。只传受信宿主二进制，驱动自行准备临时运行根、私有 PostgreSQL、回环 HTTP 和合成账号。不要传入已有数据库或真实材料。

| 验收 | 重点 |
|---|---|
| [native](../tests/integration/native.py) | 自动初始化、合成上传和记录、数据库与模块进程故障、卸载重装 |
| [tenon](../tests/integration/tenon.py) | 仅有 Core 的空目录、无 SDK 双文件处理器、动态许可、成功零条与打回、进程中断及迟到提交 |
| [processor](../tests/integration/processor.py) | 最低依赖 4.0 的处理器、同服务多个提供者、单流多块读取、逐条暂存、账号隔离、撤权及重启 |
| [app](../tests/integration/app.py) | App 3.0 准入、ZIP、JSON 与二进制、权限、换绑与服务变体 |
| [capabilities](../tests/integration/capabilities.py) | 使用测试专用探针而非实际 Core，验证获准绑定、描述准入、角色冲突与离线撤权 |
| [live_processor](../tests/integration/live_processor.py) | 4.1 上下文和 Pipe、部分成功、坏摘要与坏回执、打回、失联清理与同批次显式重试 |

## 模块作者验收

只想检查自己的软件包时，不必运行上面的六项 Core 套件。按[用 Core 检查源码包](modules/testing.md)执行 `tools.eupho_check`。该指南统一维护静态检查、指纹审批、完整 `--module` 选择、合成样本和 App 检查命令。对 App，[检查器](../tools/eupho_check.py)只在隔离环境启用后逐入口下载归档并核对长度与摘要，不执行页面，也不试调业务方法。

[模板联调入口](../tests/integration/template.py)执行外仓的 `tests/live.py`，不属于上述六项 CI 套件。**教程固定的[模板快照](https://github.com/eupho-project/eupho-package-template/tree/f8b65c38f4e530fb156626bc14a00a37c8c62521)尚未适配本版 Tenon**：它没有初始化运行根，安装仍使用旧参数。当前请按[模块作者指南](modules/testing.md#验证空模板的完整安装)验收，不要把外仓脚本当作本版已通过的检查。

待模板支持 `init` 和 `install --yes --expected-fingerprint` 后，先审阅整份模板和锁定的 SDK，确认与所用宿主匹配，再传入干净的 `--trusted-template` 和 `--tenon`。验收要核对唯一应用、启用前后下载、300 字节 ZIP、未导出调用拒绝和撤销。这不验证真机 `ready()`。

### 短录音转写与解码验证

[声音处理器](https://github.com/eupho-project/eupho-audio/tree/dev)独立构建、自检、安装和测试。选择符合[现行处理器协议](protocol/task-context.md#处理器协议与回调)的修订，按其说明准备解码环境和识别器，再授予[双向服务许可](guide/modules.md#装配和授权示例)及账号输入权限。Core 不安装 FFmpeg 或下载模型。合成输入和测试替身不验证真人识别质量。

## 一次合成测量的时序

[整数数组探针](../tests/fixtures/sample/main.py)与[历史短文本处理器](guide/modules.md#历史处理器演练)是不同处理器，使用相同的[任务契约](protocol/task-context.md)：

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

`accepted` 和 `received` 都不等于数据库已提交。按[本人批次历史](api/tasks.md#处理任务)核对最终状态。绑定丢失时排队项取消，运行中的未提交项中断；撤销账号授权只取消本人排队项，已领取的尝试仍可完成。复联、重启和重传不自动重试，不能追回已经合法交付的字节。
