# 编辑清单与读取记录

先问：数据是应用自己保存的，还是要从 Core 中读取？随手清单只编辑私有文档，不申请记录权限。每日记录统计虽然没有写按钮，却要申请读取记录的授权。两者都提供 `ear.app` 2.0。

## 保存一张清单

[取得模板](getting-started.md#取得模板)后，在模板根目录运行下面的代码。它直接调用随手清单的业务层，在内存中模拟两名编辑者，既不启动宿主，也不打开已有数据库。

```bash
python3 -ISB - <<'PY'
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path('modules/daylist').resolve()))
from daylist import Problem, execute, open_store


def uid(n):
    return f'019b0000-0000-7000-8000-{n:012d}'


with closing(open_store(':memory:')) as db:
    day = {'date': '2026-12-25'}
    first = dict(day, id=uid(1), base_revision=None, request_id=uid(2),
                 items=[{'id': uid(3), 'text': '纸笔'}])
    a = execute(db, 'alpha', 'save', first)
    update = dict(first, base_revision=a['revision'], request_id=uid(4),
                  items=[{'id': uid(3), 'text': '纸笔和地图'}])
    b = execute(db, 'alpha', 'save', update)
    assert execute(db, 'alpha', 'save', update) == b
    try:
        execute(db, 'alpha', 'save', dict(update, request_id=uid(5), items=[]))
    except Problem as exc:
        assert str(exc) == 'revision-conflict'
        print(exc)
    else:
        raise AssertionError('旧修订不应覆盖新文档')
    assert execute(db, 'beta', 'load', day) == {'sheet': None}
    print(execute(db, 'alpha', 'load', day)['sheet']['items'][0]['text'])
PY
```

应依次打印 `revision-conflict` 和 `纸笔和地图`。这里的 `alpha`、`beta` 和固定 UUID 只是本地测试向量。真实调用中由 Core 提供不透明的 `subject`，客户端为新文档、条目和独立写请求生成不同的 UUIDv7。不要让业务输入指定账号或分区。

## 从页面追到业务函数

[页面](https://github.com/Echo-As-Record/ear-package-template/blob/1dc0d49703f33da09ede2912b5fcf32066ef48de/modules/daylist/page.json)把操作槽映射到逻辑方法。[入口](https://github.com/Echo-As-Record/ear-package-template/blob/1dc0d49703f33da09ede2912b5fcf32066ef48de/modules/daylist/main.py)从这份映射构造 `exports`，核对调用者、方法与参数后，再把 `subject`、操作槽和 `input` 传给 [execute](https://github.com/Echo-As-Record/ear-package-template/blob/1dc0d49703f33da09ede2912b5fcf32066ef48de/modules/daylist/daylist.py)。下表是清单应用自己的约定，不是所有应用的通用数据结构。

| 页面槽 → 方法 | 输入 | 成功返回的业务对象 |
| --- | --- | --- |
| `index` → `days` | `start_date`、`end_date`，左闭右开，1–31 天 | `days` 为有文档的日期，升序且不重复 |
| `load` → `read` | `date` | `{"sheet":null}` 或 `sheet` 中的整张清单 |
| `save` → `put` | `date`、`id`、`base_revision`、`items`、`request_id` | 保存后的整张清单，不再包一层 `sheet` |
| `delete` → `remove` | 同上但不含 `items`，必须有已有修订 | `{"deleted":true}` |

清单以用户选定的日历日期为准。每次保存完整有序列表，最多 100 项，条目由唯一 `id` 和 1–512 个字符的非空白 `text` 组成。调整顺序不换条目 ID。空列表仍是一份文档，删除文档和停用应用也不是同一个操作。

## 旧修订、重放与未知结果

同一个分区内，清单把写入和回执放在同一 SQLite 事务中。先查请求回执，再比较文档修订。相同请求重放可还原当时的响应，不会把最新文档改回旧版。这是应用实现的保证，不是网关为所有模块提供的保证。

| 情况 | 下一步 |
| --- | --- |
| `409 revision-conflict` | 另一端可能已保存，保留草稿，读回最新内容后由用户决定 |
| `409 request-conflict` | 同一请求 ID 被用在不同参数上；核对原请求，不换号盲发 |
| 超时、断线、会话失效或换绑 | 未收到成功响应不等于未写入。核对身份、目录和授权，仍可访问时先读回 |
| 授权表单 `409 policy-conflict` | 重读对应策略，重新确认，不能当作清单修订冲突 |

当前 Core 不会因为交付后撤权而把已准入的普通保存改判为策略冲突。兼容旧网关时，写入后返回的同名错误要按结果未知处理。详见[应用调用及按需询问](../../API-Standard.md#应用调用及按需询问)。

## 按日统计本人记录

[统计应用](https://github.com/Echo-As-Record/ear-package-template/tree/1dc0d49703f33da09ede2912b5fcf32066ef48de/modules/record_count)还消费 `ear.context` 3.0。应用在 `requested_permissions` 列出 `records.read`，两个读取方法 `days`、`read` 分别在 `needs.permissions` 声明它。用户可以先不授予记录访问权限。`records.read` 覆盖本人全部记录及未来类型，不能将查询筛选条件描述成授权边界。

当方法已获准，Core 在本次 `call` 里附上 `user_context`。使用它调用 `read_records`，把当前 `tenon.invoke` 编号放在派生 `tenon.call` 的 `params.parent_id`，不要填业务 `request_id`。调用结束后不能复用句柄。与处理器接手后独立回调不同，普通应用要在父调用返回前完成查询。

模板按 UTC 日、`time_match=starts_in` 查询。一条 23:50 开始、次日 00:20 结束的记录只计入开始日。每页最多 20 条，保留原筛选条件并回传游标，直到 `next_cursor` 为 `null`。发生拒绝、坏页、游标循环或超时，不返回部分统计或伪造零条。每次受保护读取都重新核验资格。

[用个人设置切换明细](settings.md) · [声明式页面](ui.md) · [应用服务和回调契约](../development/apps.md)
