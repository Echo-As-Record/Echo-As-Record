# 让用户决定是否显示统计明细

每日记录统计默认只显示总数。甲想展开每种记录的条数，乙只看合计。两人可以共用同一个模块进程，关键是将设置保存在**本次查询**里，而不是写入全局变量。

## 在能力描述里声明偏好

统计应用返回以下 `describe` 片段。这里写规则和默认值，不放某个用户的实际值。

```json
{
  "settings": {
    "type": "object",
    "properties": {
      "by_type": {"type":"boolean", "title":"显示每种记录的条数", "default":false}
    },
    "additionalProperties": false
  }
}
```

没有设置时省略 `settings`。不要传 `null`，也不要把部署路径、账号、令牌、授权开关或清单正文放进设置。可用类型、边界、枚举和大小限制见[设置声明参考](../development/role-services.md#个人业务设置声明)。

## 离线比较两个用户的结果

在[模板根目录](getting-started.md#取得模板)运行。下面只调用统计业务类，模拟同一页合成记录分别进入两次独立查询；没有真实授权，也不会读取账号数据。

```bash
python3 -ISB - <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, str(Path('modules/record_count').resolve()))
from counts import Counts

stamp = '2026-12-25'
page = {'items': [
    {'type': kind, 'started_at': stamp + 'T12:00:00Z'}
    for kind in ('base', 'character_count')
], 'next_cursor': None}
queries = [Counts('load', {'date': stamp}, {'by_type': flag}) for flag in (False, True)]
for query in queries:
    rows = query.consume(page)['sheet']['items']
    print([row['text'] for row in rows])
PY
```

预期结果：

```text
['记录总数：2']
['记录总数：2', 'base：1', 'character_count：1']
```

真实环境中，[入口](https://github.com/Echo-As-Record/ear-package-template/blob/1dc0d49703f33da09ede2912b5fcf32066ef48de/modules/record_count/main.py)将 `call` 顶层的 `settings` 交给 [Counts](https://github.com/Echo-As-Record/ear-package-template/blob/1dc0d49703f33da09ede2912b5fcf32066ef48de/modules/record_count/counts.py)。分页期间即使用户修改设置，这次查询也使用同一份快照。处理器则在任务领取时接收 `start.settings`，不是原件上传时。未声明的模块不接收这个字段。

## 设置与许可分开生效

- **部署配置**由管理员在 Tenon 中维护。**个人设置**由 Core 按实例、账号、模块保存。**业务文档**归应用自己维护。
- 用户可先配置 `by_type` 再启用应用。打开明细不是同意 `records.read`；没有读取资格时，统计操作仍会被拒绝。
- 客户端通过[模块个人设置接口](../../API-Standard.md#模块个人设置)读取最新声明、值和 `settings_revision`，再提交完整值与 `base_settings_revision`。`409 settings-conflict` 需重读后重新决定，不能用授权或文档修订代替。
- 停用、撤权、离线和同声明重启不会删除偏好。改变或撤下声明会使旧值整份失效，修改标题或默认值也算变化。设置不会触发历史重算。

[整包联调](testing.md#验证三个模块协作)还会验证同账号跨设备更改、另一账号保持默认值及撤权后保留偏好。
