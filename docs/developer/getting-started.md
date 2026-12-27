# 修改第一个处理器

目标是把 `你好，Eupho` 的统计结果从 `字符数：8` 改为 `字符数：8，字节数：14`。只需要改一行业务代码，不改消息协议。这条入门路径不需要账号、数据库或 Docker。文本处理器使用模板锁定的 Tenon SDK，首次准备需要联网。

## 取得模板

在 Linux 上准备 Git、uv 和含 SQLite 的 Python 3.14.8，确认 `python3` 指向这个版本。按[版本对照](versions.md)设置 `TEMPLATE_REV`，在新的练习目录用 Bash 执行，首次获取源码需要网络。只想开发应用也可以从这一步开始。

```bash
git clone https://github.com/eupho-project/eupho-package-template.git samples
git -C samples fetch origin "${TEMPLATE_REV:?请设置配套模板的完整提交}"
git -C samples checkout -b learn-modules "$TEMPLATE_REV"
cd samples
TEMPLATE="$PWD"
uv sync --locked --group processor --python 3.14.8
.venv/bin/python -IB -m unittest discover -s tests -v
```

预期测试通过并显示 `OK`。测试会启动实际模块进程，模拟宿主并使用合成输入。无需直接运行模块的 `main.py`，它等待的是 Tenon 消息，不是键盘输入。

## 找到业务入口

根清单 `package.toml` 定义整个包。每个模块的 `main.py` 负责协议适配，业务文件就在旁边。

| 目录 | 先看哪个文件 | 作用 |
| --- | --- | --- |
| `modules/text_count/` | `processor.py` | 声明能处理的输入、检查适用性、计算结果 |
| `modules/daylist/` | `daylist.py` 和 `page.json` | 按用户分区保存清单，声明编辑页面 |
| `modules/record_count/` | `counts.py` 和 `page.json` | 逐页聚合本人记录，按偏好显示明细 |

如果要做带页面的功能，可以直接转到[开发应用](app.md)或[修改页面](ui.md)。不需要先完成下面的处理器练习。

## 修改文本计数

在 `tests/live.py` 中把短文本预期 `字符数：8` 改为 `字符数：8，字节数：14`。此外，`tests/test_text_count.py` 的 `test_unicode_count_across_blocks_and_pipe_backpressure` 和 `tests/live.py` 都验证 128 KiB 跨块样本，把两处 `字符数：131070` 改为 `字符数：131070，字节数：131072`。先运行本地处理器测试：

```bash
.venv/bin/python -IB -m unittest discover -s tests -p test_text_count.py
```

这时应只有 Unicode 计数测试失败，差异是旧内容里没有字节数。再打开 [processor.py](https://github.com/eupho-project/eupho-package-template/blob/dev/modules/text_count/processor.py)，将 `process` 返回的记录中的 `content` 一行替换为：

```python
"content": f"字符数：{len(text)}，字节数：{len(data)}",
```

`len(text)` 数的是 Unicode 码点。`len(data)` 数的是原始字节，其中“你”“好”和全角逗号各占 3 个 UTF-8 字节，`Eupho` 共占 3 个。这里仍返回一条纯文本 `character_count` 记录，没有改变输出组合。输入回执也始终按原始字节计算。

## 测试与源码交付

```bash
.venv/bin/python -IB -m unittest discover -s tests -v
PKG="$PWD"
```

现在测试应重新通过。把受信的模板源码根直接交给 Tenon，无需生成中间目录。根清单自动交付，`[package].files` 递归包含整个 `modules/`，新增业务文件或页面无需逐项登记。清单不支持 glob 或排除规则；本地目录里的缓存和未跟踪文件也会随包交付并影响指纹。检查交付目录，私有配置、测试数据和虚拟环境放在目录外，依赖变化时更新锁文件。

下一步可以[核对处理器边界](processor.md)或[让 Core 验收源码包](testing.md)。交付给别人之前先[替换自己的包身份](versions.md#修改身份之前)。
