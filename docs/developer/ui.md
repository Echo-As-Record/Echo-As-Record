# 声明式页面：从日期到保存

应用交付 JSON，客户端渲染内置组件。页面声明可用操作和数据来源，不能运行应用下发的脚本。以[随手清单的完整页面](https://github.com/Echo-As-Record/ear-package-template/blob/1dc0d49703f33da09ede2912b5fcf32066ef48de/modules/daylist/page.json)为例，先沿着一次保存追踪数据，再看只读统计为什么不需要草稿。

## 读懂一个页面

`describe` 返回的 `pages.default` 是完整页面对象，不是文件名。当前模板使用 `schema_version: 1` 和 `type: "Page"`。入口把页面中的 `calls` 汇总为 `exports`，Core 同时校验页面结构和方法映射。

| 部分 | 清单中的例子 | 容易混淆的地方 |
| --- | --- | --- |
| `filters` | `DatePicker` 绑定 `view.date` | `data.index.days` 是有内容的日期标记，不是当前选择 |
| `document` | `source = data.load.sheet`、`list_field = items` | `load` 的业务对象必须能按这一层级取值 |
| `content` | `Section` 放一个 `List`，每项以 `id` 为键 | 列表顺序会变化，不能把下标当成条目身份 |
| `read` / `edit` | `Text` 和 `TextField` 都绑定 `item.text` | 读写字段要配对；条目 ID 不能当成可编辑字段 |
| `actions` | `edit`、`discard`、`save`、`delete` | 编辑和放弃是本地动作，不需要同名 RPC |
| `calls` | `index`、`load`、`save`、`delete` | 槽位名由页面协议约定，业务方法名由应用定义 |

## 为什么有 `draft.items` 和 `draft.list` 两种写法

客户端读取 `sheet`，进入编辑时建立草稿。列表绑定 `draft.items`，其中 `items` 对应 `document.list_field`。下面是清单的 `calls.save` 片段：

```json
{
  "service": "example.daylist", "version": "1.0", "method": "put",
  "arguments": {
    "date": "view.date", "id": "draft.id",
    "base_revision": "draft.base_revision", "items": "draft.list"
  }
}
```

`draft.list` 是保存参数时使用的固定来源名，左侧的 `items` 才是业务字段名。删除使用已加载数据的 `data.id` 和 `data.revision`。`request_id` 由客户端为独立写请求生成，不写进页面的参数映射。`subject`、`settings`、`user_context` 也不是页面可指定的参数。

## 做一次小改动

在模板根打开 `modules/daylist/page.json`，把 `Section.title` 从“这一天的事”改为“今天的练习”，把 `TextField.label` 从“事项”改为“练习内容”。保留 `id`、绑定、路由和动作意图。运行：

```bash
python3 -ISB -m unittest discover -s tests -p test_daylist.py -v
python3 -ISB tools/pack.py dist-ui
```

这是一次展示改动，不需要改 SQLite。页面内容变化仍会改变 `app_revision`，需要重新读取目录和资源。用[检查工具](testing.md)把 `PKG` 指向 `dist-ui`，用新指纹验收清单。验证的是声明能被接纳和调用，不是实际终端排版。

## 只读不是把保存按钮藏起来

对照[统计应用的完整页面](https://github.com/Echo-As-Record/ear-package-template/blob/1dc0d49703f33da09ede2912b5fcf32066ef48de/modules/record_count/page.json)：

| | 随手清单 | 每日记录统计 |
| --- | --- | --- |
| `requires` | `dated_list`、`editable_list`、`protected_draft` | `dated_list`、`readonly_list` |
| `List.bind` | `draft.items` | `data.load.sheet.items` |
| `List.operations` | `add`、`remove`、`move` | 空数组 |
| `List.edit` 和页面 `actions` | 有编辑字段和操作 | 两者均为空数组 |
| `calls` 与导出 | 读取、保存、删除 | 只有 `index` 和 `load` |

这些能力集合对应两个纯文本模板。若读取字段使用 Markdown 或应用声明异步生成，还要满足对应的能力和语义约束。客户端不支持 `readonly_list` 时不能把统计页降级成编辑页。只读描述也不会授予读取记录的权限。

## 交付前核对

先提供 `default`，确有布局差异时再给 `desktop` 或 `phone`。平台版不得改变页面 ID、调用和文档绑定、编辑约束、动作条件或危险性等业务语义。以[页面 Schema](../../contracts/ui/page.schema.json)和[跨字段校验](../../src/ear_core/gateway/ui.py)为准；合法 JSON 不一定是可用页面。
