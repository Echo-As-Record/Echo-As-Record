# Ear 模块接入 Tenon：装配与本机验证

**安装包、授予服务许可、批准账号权限是三个不同操作。** 本页说明怎样复现联调和装配受审成品。服务契约见[标准服务](role-services.md)，数据库与运行方式见[运行手册](../../README.md#本地运行)。宿主和 SDK 使用 [pyproject.toml](../../pyproject.toml) 锁定的同一 Tenon 提交。

## 复现

使用非 root 的 Linux 开发账号、Rust 工具链、Python 3.14、uv 和本机 Docker 的 `postgres:17-alpine` 镜像。以下命令从 Ear Server 仓库根目录执行。`HOST` 是独立、干净且已审阅的 Tenon 检出绝对路径；不要指向运行实例。

```sh
set -eu
: "${HOST:?请先设置 Tenon 源码根目录}"
TENON_REV=$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["tool"]["uv"]["sources"]["tenon-module-sdk"]["rev"])')
test "$(git -C "$HOST" rev-parse HEAD)" = "$TENON_REV"
test -z "$(git -C "$HOST" status --porcelain)"
cargo build --manifest-path "$HOST/Cargo.toml" --release --locked
TENON="$HOST/target/release/tenon"
test -x "$TENON"
uv sync --locked --python 3.14
for suite in tenon processor app capabilities live_processor; do
    uv run --no-sync python -m "tests.integration.$suite" --tenon "$TENON"
done
```

[CI](../../.github/workflows/ci.yml) 使用相同五项联调。只传受信宿主二进制，驱动自行准备临时运行根、无网络 PostgreSQL、回环 HTTP 和合成账号。不要传入已有数据库或真实材料。

| 验收 | 重点 |
|---|---|
| [tenon](../../tests/integration/tenon.py) | 仅有 Core 的空目录、无 SDK 双文件处理器、动态许可、成功零条与打回、进程中断及迟到提交 |
| [processor](../../tests/integration/processor.py) | 同服务多个提供者、跨窗读取、分块暂存、账号隔离、撤权及重启 |
| [app](../../tests/integration/app.py) | 在线 App、受限页面、网关调用、权限与服务变体 |
| [capabilities](../../tests/integration/capabilities.py) | 获准绑定、描述准入、角色冲突与离线撤权 |
| [live_processor](../../tests/integration/live_processor.py) | 2.0 上下文、坏回执、打回、失联清理与同批次显式重试 |

## 普通模块与可选依赖

| 模块 | 提供 | 消费 |
|---|---|---|
| [ear.core.main](../../package.toml) | `ear.task_context` 2.0、`ear.context` 3.0 | `ear.processor` 1.0、`ear.app` 2.0、`ear.collector` 1.0，均可选 |
| 短文本模板、[声音处理器](https://github.com/Echo-As-Record/ear-speech/tree/dev) | `ear.processor` 1.0 | `ear.task_context` 2.0，必要 |
| 普通应用，仅操作自己的分区 | `ear.app` 2.0 | 不依赖 Core 反向服务 |
| 需读取记录的应用，如[合成探针](../../tests/fixtures/app/package.toml) | `ear.app` 2.0 | `ear.context` 3.0，用于受保护调用 |

Core 不等功能包 Ready 才启动。服务许可只决定宿主能否路由；通过[业务准入](role-services.md)后才进入在线目录。**同一系统用户下的受信任进程并非文件系统沙箱。**

**从旧 App 切换**：按[应用迁移说明](apps.md#先判断应用是否需要回调)更新接收逻辑和清单，不能只改版本号。按[维护步骤](../../README.md#处理器使用与升级注意事项)在隔离副本核验成套程序、最小许可和私有数据兼容性。若需回退，先停止新写者、保全新增写入，再恢复匹配的程序、许可、配置和私有数据。旧 HTTP 前缀不能回退 RPC。

## 装配和授权示例

用 [Package 模板](https://github.com/Echo-As-Record/ear-package-template/tree/dev)中的短文本处理器演练。选择符合上表、提供 `tools/pack.py` 且模块 ID 为 `example.text_count.main` 的修订。先按[本地运行](../../README.md#启用真实账号和存储)准备独立 v5 测试实例和合成账号，停止独立 HTTP 进程。沿用上节的 `TENON`；设置 `TEMPLATE` 为模板检出绝对路径，`TEMPLATE_REV` 为已审阅的完整提交号，`EAR_CONFIG` 为该实例的绝对配置路径。宿主模式只打开已初始化且监听 `127.0.0.1` 的实例，不初始化、不升级。

在同一个终端分段执行。先生成两个独立成品，检查清单、程序、权限和指纹：

```sh
set -eu
umask 077
: "${TENON:?请先构建宿主}" "${TEMPLATE:?请设置模板源码路径}" "${EAR_CONFIG:?请设置独立测试配置路径}"
test "$(git -C "$TEMPLATE" rev-parse HEAD)" = "${TEMPLATE_REV:?请指定已审阅的模板提交号}"
test -z "$(git -C "$TEMPLATE" status --porcelain)"
test -f "$EAR_CONFIG"
LAB=$(mktemp -d /tmp/ear-tenon.XXXXXXXX)
RT="$LAB/runtime"
CORE=ear.core.main
PROC=example.text_count.main
host() { "$TENON" --root "$RT" "$@"; }
uv run --locked --no-dev python tenon_packages.py "$LAB/platform"
python3 -ISB "$TEMPLATE/tools/pack.py" "$LAB/processor"
host inspect "$LAB/platform/core"
host inspect "$LAB/processor"
```

[装配器](../../tools/tenon_packages.py)只生成 `core`，不带功能包、虚拟环境、实例配置或模型。输出目录必须不存在；生成的入口依赖本机装配解释器，移动环境后应重新装配、审阅。指纹校验防止受审成品和安装内容不一致，不证明发布者身份。**不要把未经审阅的检查结果自动当成批准。**

分别把审核确认的完整 `sha256-v1:…` 值设为 `CORE_FP`、`PROC_FP`。安装后，将 Core 唯一的宿主配置项 `config_path` 指向独立配置文件，再授予双向许可：

```sh
: "${CORE_FP:?请设置已核准的 Core 指纹}" "${PROC_FP:?请设置已核准的处理器指纹}"
host install "$LAB/platform/core" --approve --expected-fingerprint "$CORE_FP"
host install "$LAB/processor" --approve --expected-fingerprint "$PROC_FP"
python3 -ISB - "$EAR_CONFIG" "$RT/config/$CORE.toml" <<'PY'
import json, sys
from pathlib import Path
config = Path(sys.argv[1]).resolve(strict=True)
Path(sys.argv[2]).write_text('config_path=' + json.dumps(str(config), ensure_ascii=False) + '\n', encoding='utf-8')
PY
host grant "$CORE" provide ear.task_context
host grant "$PROC" consume ear.task_context
host grant "$PROC" provide ear.processor
host grant "$CORE" consume ear.processor
host enable "$CORE"
host enable "$PROC"
host run
```

从另一终端核对 `/info` 的实例 ID、`normal` 和 `dev0-2`，登录合成账号，按[在线授权示例](dev0-2.md#操作与并发)核对 `example.text_count.main` 后确认输入。首次上传 `type=text_note`、`format=null`、`media_type=text/plain` 的 UTF-8 文本 `你好，Ear`，应得到 `字符数：6`。不要用已上传的同 ID 原件测试新授权。

在 `host run` 的控制台输入 `revoke example.text_count.main provide ear.processor`，等在线目录移除该项；新上传不排队，本人旧授权和已发布记录仍在。输入 `grant example.text_count.main provide ear.processor` 后重新读取目录，复联不补算。输入 `stop` 正常停止，确认进程退出。手工示例的 `$LAB` 不会自动删除；清理前核对路径、私有数据和保留要求，不要清空已有运行根。

### 应用的最小服务许可

沿用上述测试根与 `host` 函数，先停止宿主。独立核验并安装符合 `ear.app` 2.0 的受信应用，`APP` 为清单中的完整 Module ID。只管理自身分区的应用需要以下两项许可：

```sh
: "${APP:?请设置已安装应用的完整模块 ID}"
host grant "$APP" provide ear.app
host grant "$CORE" consume ear.app
```

仅在该应用确实要通过 `ear.context` 3.0 读取记录时，再执行以下两项。宿主许可不会替代方法的 `records.read` 声明和本人批准。

```sh
host grant "$CORE" provide ear.context
host grant "$APP" consume ear.context
```

按需执行 `host enable "$APP"`、`host run`，再按[应用指南](apps.md)核对目录、页面和调用。普通应用不需要为了取参而获取读取记录的权限。

## 一次合成测量的时序

[整数数组探针](../../tests/fixtures/sample/main.py)与上面的短文本模板是不同处理器，使用相同的[任务契约](live-tasks.md)：

```text
Core → Processor : ear.processor.describe({})，准入后才进入在线目录
HTTP 首次收件     : 原件元数据、基础记录和符合条件的任务同事务提交
Core → Processor : start({ticket})，只交给本次绑定
Processor → Core : ear.task_context.accept({ticket})，parent_id 指向 start 的 invoke
Core → Processor : 本次 handle 与必要元数据
Processor → Core : 回复 start {accepted:true}；后续调用不再使用 parent_id
Processor → Core : next({handle,offset})，通过一次性窗口读件
Processor → Core : complete({handle,size,sha256,records})、reject 或 fail
Core → PostgreSQL: 复核尝试、绑定、租约和权限，提交终态；成功才整批发布记录
```

`accepted` 和 `received` 都不等于数据库已提交。按[本人批次历史](../../API-Standard.md#处理任务)核对最终状态。绑定丢失时排队项取消，运行中的未提交项中断；撤销账号授权则取消本人的未提交任务。复联、重启和重传不自动重试，不能追回已经合法交付的字节。

## 不能据此推断的能力

示例只验证本机受信进程和合成输入。探针或模板的 128 KiB 限额不是平台上传上限；业务打回不表示原件上传失败。联调不验证真实模型、生产运维、完整备份恢复或 Desktop、Phone 的可用性。已有实例切换必须遵循[停服升级和回退手册](../../README.md#已有重写库的显式升级)。
