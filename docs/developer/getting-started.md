# 修改第一个处理器

目标是把 `你好，Ear` 的统计结果从 `字符数：6` 改为 `字符数：6，字节数：12`。只需要改一行业务代码，不改消息协议。这条入门路径不需要账号、数据库、Docker 或 SDK。

## 取得模板

在 Linux 上准备 Git、Python 3.11+（含 SQLite）和 GNU `env`。在新的练习目录用 Bash 执行，首次获取源码需要网络。只想开发应用也可以从这一步开始。

```bash
git clone https://github.com/Echo-As-Record/ear-package-template.git samples
git -C samples checkout -b learn-modules 1dc0d49703f33da09ede2912b5fcf32066ef48de
cd samples
TEMPLATE="$PWD"
python3 -ISB -m unittest discover -s tests -v
```

这个修订应显示 `Ran 28 tests` 和 `OK`。测试会启动实际模块进程，模拟宿主并使用合成输入。无需直接运行模块的 `main.py`，它等待的是 Tenon 消息，不是键盘输入。

## 找到业务入口

根清单 `package.toml` 定义整个包。每个模块的 `main.py` 负责协议适配，业务文件就在旁边。

| 目录 | 先看哪个文件 | 作用 |
| --- | --- | --- |
| `modules/text_count/` | `processor.py` | 声明能处理的输入、检查适用性、计算结果 |
| `modules/daylist/` | `daylist.py` 和 `page.json` | 按用户分区保存清单，声明编辑页面 |
| `modules/record_count/` | `counts.py` 和 `page.json` | 逐页聚合本人记录，按偏好显示明细 |

如果要做带页面的功能，可以直接转到[开发应用](app.md)或[修改页面](ui.md)。不需要先完成下面的处理器练习。

## 修改文本计数

在 `tests/test_text_count.py` 的 `test_unicode_count_and_single_source` 和 `tests/live.py` 中，把期望的 `字符数：6` 分别改为 `字符数：6，字节数：12`。前者检查进程输出，后者检查真实 Core 发布的记录。先只运行前者：

```bash
python3 -ISB -m unittest discover -s tests -p test_text_count.py
```

这时应只有 Unicode 计数测试失败，差异是旧内容里没有字节数。再打开 [processor.py](https://github.com/Echo-As-Record/ear-package-template/blob/1dc0d49703f33da09ede2912b5fcf32066ef48de/modules/text_count/processor.py)，将 `process` 返回的记录中的 `content` 一行替换为：

```python
"content": f"字符数：{len(text)}，字节数：{len(data)}",
```

`len(text)` 数的是 Unicode 码点。`len(data)` 数的是原始字节，其中“你”“好”和全角逗号各占 3 个 UTF-8 字节，`Ear` 共占 3 个。这里仍返回一条纯文本 `character_count` 记录，没有改变输出组合。输入回执也始终按原始字节计算。

## 测试与打包

```bash
python3 -ISB -m unittest discover -s tests -v
python3 -ISB tools/pack.py dist
PKG="$PWD/dist"
```

现在 28 项应重新通过。`dist` 必须事先不存在；重新装配时选择新目录，不能默默覆盖已经审阅的成品。成品只包含原样复制的清单和 `modules/` 下的运行文件。不要把仓库根、测试数据或私有配置一起交付。

下一步可以[核对处理器边界](processor.md)或[让 Core 验收成品](testing.md)。交付给别人之前先[替换自己的包身份](versions.md#修改身份之前)。
