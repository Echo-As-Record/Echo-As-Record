# 在一次调用中使用个人设置

**空模板和 Records 都不声明设置。** 不要为运行示例额外传 `settings`。如果自己的模块需要按用户保存偏好，下面用独立的离线练习说明快照如何工作，不需要安装第三个应用。

## 在能力描述里声明偏好

假设你希望用户决定文本是否自动换行。将下面的 `settings` 字段放入自己模块的 `describe` 结果，不要把这段片段当成完整返回值。这里写规则和默认值，不写任何个人值。

```json
{
  "settings": {
    "type": "object",
    "properties": {
      "wrap_text": {"type": "boolean", "title": "自动换行", "default": true}
    },
    "additionalProperties": false
  }
}
```

没有设置时省略整个字段，不传 `null`。不要把部署路径、账号、凭据、权限开关或业务正文放入设置。可用类型、枚举和大小限制见[设置声明参考](../development/role-services.md#个人业务设置声明)。

## 离线比较两个用户的结果

直接运行下面的 Python 片段。两个合成请求共用同一业务函数，但只读取各自外层的设置。第二个请求在业务参数中放入了一个同名对象，不能用它覆盖设置快照。

```bash
python3 -ISB - <<'PY'
def wrap(call):
    return call['settings']['wrap_text']

first = {'settings': {'wrap_text': True}, 'input': {}}
second = {'settings': {'wrap_text': False}, 'input': {'settings': {'wrap_text': True}}}
assert wrap(first) is True
assert wrap(second) is False
assert wrap(first) is True
print('两份快照互不覆盖')
PY
```

真实 App 从本次 `call` 顶层取 `settings`，不要把它写入全局变量或日志。一次调用内的多次回调使用同一份快照；下一次翻页如果是新的 `call`，可能已拿到新值。处理器在领取任务时接收 `start.settings`，不是在原件上传时。未声明设置的模块不接收这个字段。

## 设置与许可分开生效

- 管理员在 Tenon 中维护部署配置。Core 按实例、账号、模块保存个人设置。应用自己的业务文档由应用管理。
- 用户可以先设置偏好再启用应用。任何偏好都不授予 `records.read`。客户端宿主管理设置表单，不给 Web 页面通用 HTTP 接口。
- 通过[模块个人设置接口](../../API-Standard.md#模块个人设置)读取最新声明、值和 `settings_revision`，再提交完整值与 `base_settings_revision`。遇到 `409 settings-conflict` 先重读再决定，不能用授权或文档修订代替。
- 停用、撤权、离线和同声明重启不会删除偏好。改变或撤下声明会使旧值整份失效，修改标题或默认值也算变化。设置不会触发历史重算。

给自己的模块增加设置后，用两个合成账号及同一账号的两个会话分别检查默认值、冲突、撤权后的保留和下一次调用的快照。[源码包检查](testing.md)不能代替这些断言。
