---
audience: ai
doc-type: guide
based-on: 负责人已确认的现有 EarLink SDK 两两通信、设备自助配对与统一材料收件设计；基础提交 5993144，SDK 2ebfac12
---

# 设备交换实现与核对边界

- [设备交换服务](../src/ear_device_exchange/service.py) 管单个实例、设备登记、短时邀请、临时文件准入和操作回执。配对必须由锁定 SDK 回调给出匹配认证的 EndpointId；设备身份不能从命令参数自报。SDK 仅有一个邀请槽，服务明确串行兑换，忙时不覆盖。
- [SDK 适配器](../src/ear_device_exchange/sdk.py) 隔离私有 SDK 接口，仅替换预写入收件点及注册两条材料命令。升级固定 SDK 时先复跑真实回环测试；普通环境不导入它。
- [API 接线](../../api/src/ear_api/device_config.py) 绑定受管账号和经授权的物理收件目录。仅在保护配置明确启用时组合。最终收件在账号共享准入锁内执行；关闭账号或撤销设备不删除既有收件。
- [材料归档](../../materials/src/ear_materials/inbox.py) 在该账号 Inbox 保留通过有界 gzip/JSONL 校验的 Context 原始字节；归档 `dispatched` 不表示产生时序记录。音频交给原有材料消费者，收件不表示业务队列已消化。暂存是传输态，实例重启会清理未持久交接的 SDK 断点，手机必须保留原始材料直到业务回执。

## 验证入口

```sh
uv sync --locked --all-packages --extra device-exchange
uv run --no-sync pytest -q modules/core/device_exchange/tests modules/core/materials/tests \
  modules/core/api/tests/test_device_http.py modules/core/api/tests/test_external_https_origin.py
node --test modules/core/api/tests/ui/results-settings.test.js
```

[真实 Iroh 回环用例](../tests/test_exchange.py)使用合成文件和私有目录，覆盖配对、未授权文件拒绝、双材料传输、部分上传续传、持久重放、撤销。API 测试另验 Origin、账号权限与可选启动，Web 测试不代替浏览器/手机真机。生产图形入口、公网中继、真机后台和实际转写不由这些本机测试证明。
