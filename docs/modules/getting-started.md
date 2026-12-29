# 从空应用开始

第一步只确认一件事：一个没有业务方法的 App 能否启动并交付前端。无需账号、数据库或真机。要处理原件可直接跳到[修改文本计数](#修改文本计数)，那是独立的处理器练习。

## 取得模板

在 Linux 上准备 Bash、Git、uv 和 Python 3.14.8。按[版本对照](versions.md)审阅源码并设置 `TEMPLATE_REV`。在新的练习目录运行；首次获取源码和 SDK 需要网络。

```bash
git clone https://github.com/eupho-project/eupho-package-template.git blank
git -C blank fetch origin "${TEMPLATE_REV:?请设置空模板的完整提交}"
git -C blank checkout -b learn-app "$TEMPLATE_REV"
cd blank
TEMPLATE="$PWD"
uv sync --locked --no-dev --no-install-project
bash -n launch
.venv/bin/python -IB -W error -m unittest discover -s tests -v
```

预期测试显示 `OK`。它们用合成宿主消息和真实管道检查模块，不打开客户端。不要把 `main.py` 当网页服务器运行：它等待 Tenon 初始化帧，标准输出只供协议使用。

## 找到入口

| 文件 | 先检查什么 |
| --- | --- |
| `package.toml` | 只有 `example.blank.main`，启用 Pipe，提供 `eupho.app` 3.0，不要求反向服务 |
| `launch` | 从安装后的只读包根启动，依赖装在模块缓存，保留可执行位和 Pipe 通道 |
| `main.py` | 从清单所列的前端文件生成 ZIP，描述 `default`，接受取包请求，拒绝所有业务调用 |
| `web/index.html`、`web/boot.js` | 根入口相对引用脚本；脚本只通知 `window.eupho.ready()` |

## 测试与源码交付

在未修改的模板根运行下面的检查，直接观察交付给 Core 的字节，不用建服务器或写出 ZIP：

```bash
.venv/bin/python -B - <<'PY'
import hashlib, io, tomllib, zipfile
from pathlib import Path
from main import frontend

files = tomllib.loads(Path('package.toml').read_text())['package']['files']
data = frontend(files)
with zipfile.ZipFile(io.BytesIO(data)) as archive:
    print(archive.namelist())
print(len(data), hashlib.sha256(data).hexdigest())
PY
```

应看到 `['boot.js', 'index.html']` 和 **300** 字节。空白就是模板的预期内容。测试中的长度、摘要和文件内容对应这一固定版本；派生项目修改页面后应重新审阅归档并更新自己的断言，不要跳过校验。

Tenon 安装的是源码包，不是上面的 ZIP。根清单自动交付；新增运行文件也要列入 `[package].files`。不要把本地缓存、账号信息、测试夹具或预览产物交给客户端。准备好后按[源码包检查](testing.md)验收。要看真正的页面、业务方法和授权，请转到[独立的 Records 示例](app.md)。

## 修改文本计数

这条路径**不使用空模板**。另开一个练习目录，用[固定历史快照](https://github.com/eupho-project/eupho-package-template/tree/db409b1af1ca0f43c61317741db582f3a5c0a7dc)的处理器做离线练习。不要安装该快照的旧 App，也不要运行其中面向旧 Core 的整包联调。

```bash
PROCESSOR_REV=db409b1af1ca0f43c61317741db582f3a5c0a7dc
git clone https://github.com/eupho-project/eupho-package-template.git processor-lab
git -C processor-lab fetch origin "$PROCESSOR_REV"
git -C processor-lab checkout -b learn-processor "$PROCESSOR_REV"
cd processor-lab
uv sync --locked --group processor --no-install-project
.venv/bin/python -IB -m unittest discover -s tests -p test_text_count.py -v
```

先在 `tests/test_text_count.py` 的跨块测试中把 `字符数：131070` 改成 `字符数：131070，字节数：131072`。重跑最后一条命令，预期该断言失败。再把 [processor.py](https://github.com/eupho-project/eupho-package-template/blob/db409b1af1ca0f43c61317741db582f3a5c0a7dc/modules/text_count/processor.py) 的 `process` 返回记录中的 `content` 一行改成：

```python
"content": f"字符数：{len(text)}，字节数：{len(data)}",
```

再次运行处理器测试，应恢复通过。对 `你好，Eupho`，`len(text)` 得到 8 个 Unicode 码点，`len(data)` 得到 14 个 UTF-8 字节。输入回执始终按原始字节计算。接下来阅读[处理器开发](processor.md)；需要动态验收时，先将处理器整理成[独立的待验包](testing.md#检查处理器)。
