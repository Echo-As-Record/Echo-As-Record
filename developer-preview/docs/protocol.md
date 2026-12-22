---
audience: human
doc-type: reference
based-on: Tenon Protocol 1.0 草案、模块描述示例与本目录模拟宿主
---

# 单模块预览协议

[模拟宿主](../runtime.py)只用于本地测试**可信代码和合成数据**。它直接以当前用户权限运行程序，继承环境，不是沙箱。清单检查和模拟绑定不提供账号认证、数据权限或文件隔离。不要提供凭据、真实数据或生产服务。这里实现的是 [Tenon 1.0 草案](https://github.com/Echo-As-Record/tenon-host/blob/27ae1d718047539e8373c4947db04ebae56e07b9/docs/protocol/README.md)的单次调用子集，不是正式宿主或 SDK。

## 写一个包

在同一目录放 `package.toml` 和入口程序。下面的包提供 `demo.task`，必需依赖 `demo.input`，可选依赖 `demo.log`。这些是演示名称，不是 Ear 业务服务约定。

```toml
manifest_version = 1

[package]
namespace = "demo"
id = "example"
version = "0.1.0"

[[modules]]
id = "worker"
version = "0.2.0"
protocol = "1.0"
command = ["./main.py"]

[modules.provides]
"demo.task" = ["1.0"]

[[modules.requires]]
service = "demo.input"
version = "1.0"

[[modules.requires]]
service = "demo.log"
version = "1.0"
optional = true
```

- 只允许一个 `[[modules]]`。模块全名为 `namespace.包ID.模块ID`，此例为 `demo.example.worker`。服务名为两段，如 `demo.input`。每段长 1–64，须匹配 `[a-z][a-z0-9]*(?:_[a-z0-9]+)*`。包版本和模块版本独立；协议与服务只支持 `1.0`。`modules.extensions` 由业务层解释，模拟宿主不据此绑定服务。
- `command` 是字符串数组，第一项须用 `./` 显式指向包内文件。`.py` 自动使用当前 `sys.executable`，也可用 `./bin/worker` 等可直接执行的程序；不启动 shell，不搜索 PATH，不接受 `.cmd` 或 `.bat`。后续参数原样传入，工作目录是包根。
- 调用前检查目标是否在 `provides` 以及必需依赖是否可用。只绑定 `requires` 中声明且由测试方传入的服务，每项最多一个绑定。缺失的可选依赖得到空绑定列表，不会自动选用其他服务。

## 用 Python 试一次

以 Python 3.11+ 运行。下面假设示例包放在 `developer-preview/example/`，入口 `main.py` 将预览目录加入自己的导入路径；其他位置相应调整。

```python
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runtime


def handler(method, arguments, call):
    if method != "run":
        raise ValueError("unknown method")
    source = call("demo.input", "read", arguments)
    return {"length": len(source["text"])}


runtime.serve(handler)
```

从预览目录运行以下测试端代码。无需传入提供者、绑定编号或权限参数。

```python
from pathlib import Path
import runtime


def read(method, arguments):
    if method != "read":
        raise ValueError("unknown method")
    return {"text": "合成示例"}


result = runtime.run_module(Path("example"), "demo.task", "run", {}, {"demo.input": read})
assert result == {"length": 4}
```

参数和返回值均为 JSON 对象。`handler` 或服务回调抛 `ValueError` 表示业务拒绝。模块内的 `call(service_id, method, args)` 在没有绑定或对端拒绝时抛 `ValueError`，可由模块处理或继续上抛。测试端捕获 `runtime.PreviewError` 查看拒绝、清单错误、进程异常或协议错误。服务回调在通信线程中串行运行，应迅速返回，不依赖调用方线程状态。

## 其他语言如何对接

stdin 接收、stdout 发送，每帧是一个 UTF-8 JSON-RPC 2.0 对象加 LF（合计最多 1 MiB），每次写完立即刷新。日志只写 stderr，失败时宿主会附带最多末尾 4 KiB，务必预先脱敏。请求带 `jsonrpc: "2.0"`、正整数 `id`（至多 `2^53-1`，同方向不复用）、`method` 和对象 `params`；响应带同版本、相同 `id` 和 `result` 或 `error` 二者之一。两个方向的编号独立。

1. 宿主发送 `tenon.initialize`，包含 `protocol`、`module`、模拟 `instance`、空 `config`、`resources.package` 和 `dependencies`。每个依赖有 `service`、`version`、`revision: 1` 和 `bindings`，每个绑定有 `id`、模拟 `provider` 和 `version`。模块答复 `result: {}`。
2. **模块发请求** `tenon.ready`，`params: {}`。收到宿主的 `result: {}` 后，模块接收一次 `tenon.invoke`，读取 `service`、`version`、`method`、`arguments`、模拟 `caller` 和剩余 `timeout_ms`。
3. 等待初始化、就绪或业务答复时，宿主可处理反向 `tenon.call`。模块根据 `service` 查初始化快照，使用对应的 `binding` 编号调用，不能用服务名绕过绑定。以下示例假设实际分配的是 `b1`，第二行是宿主的响应：

   ```jsonl
   {"jsonrpc":"2.0","id":2,"method":"tenon.call","params":{"binding":"b1","method":"read","arguments":{},"timeout_ms":4000}}
   {"jsonrpc":"2.0","id":2,"result":{"text":"合成示例"}}
   ```

4. 模块用 `invoke` 的编号答复对象结果或错误。无效绑定返回 `-32002`，预览业务拒绝使用 `-32020`、`error.data.type: "preview.rejected"`。宿主发送 `tenon.shutdown`；模块应答复 `{}` 结果并正常退出，不能只答复不退出。

`timeout` 默认为 5 秒，是整轮共享预算，包括阻塞写、读取、回调等待、关闭和等待退出。超时会终止并回收直接子进程；不管理孙进程，也不能中断已执行的 Python 回调。超时或断连不表示业务未执行，宿主不重试。这里没有独立的下游超时调度、并发调用、动态发现、取消、部署或持久化。协议异常可直接结束进程，不保证收到关闭请求。

在预览目录运行 `python -m unittest discover -s tests`。其中[协议测试](../tests/test_runtime.py)会自建临时包，不依赖示例包或外部服务。

## 双向通信示例：空片段不是错误

各行均为独立帧，顺序为 **宿主→模块、模块→宿主、模块→宿主、宿主→模块、宿主→模块、模块→宿主、宿主→模块、模块→宿主、宿主→模块、模块→宿主**。实例、目录、剩余预算和编号为合成示意。两个方向分别使用 1、2，因此第 6 行并不是第 5 行的答复。`b1` 必须取自本次初始化的 `demo.input` 快照，不能写死。

```jsonl
{"jsonrpc":"2.0","id":1,"method":"tenon.initialize","params":{"protocol":"1.0","module":{"id":"demo.conversation.main","version":"0.1.0"},"instance":"demo-r1","config":{},"resources":{"package":"/example"},"dependencies":[{"service":"demo.input","version":"1.0","revision":1,"bindings":[{"id":"b1","provider":"preview.host.services","version":"1.0"}]}]}}
{"jsonrpc":"2.0","id":1,"result":{}}
{"jsonrpc":"2.0","id":1,"method":"tenon.ready","params":{}}
{"jsonrpc":"2.0","id":1,"result":{}}
{"jsonrpc":"2.0","id":2,"method":"tenon.invoke","params":{"service":"demo.processor","version":"1.0","method":"process","arguments":{"task_id":"t1"},"caller":{"module":"preview.host.driver","instance":"driver"},"timeout_ms":4000}}
{"jsonrpc":"2.0","id":2,"method":"tenon.call","params":{"binding":"b1","method":"read","arguments":{"task_id":"t1"},"timeout_ms":3900}}
{"jsonrpc":"2.0","id":2,"result":{"agent":"demo","session_id":"empty","started_at":"2026-12-21T01:00:00Z","ended_at":"2026-12-21T01:00:01Z","timezone":"UTC","messages":[]}}
{"jsonrpc":"2.0","id":2,"result":{"items":[]}}
{"jsonrpc":"2.0","id":3,"method":"tenon.shutdown","params":{"reason":"disabled","timeout_ms":3000}}
{"jsonrpc":"2.0","id":3,"result":{}}
```

第 8 行的空结果对应 `no_results`。业务失败时改为同编号的 `error`，例如 `{"jsonrpc":"2.0","id":2,"error":{"code":-32020,"message":"invalid input","data":{"type":"preview.rejected"}}}`；不同时返回 `result`。这些帧只对应 0.1 模拟宿主，不承诺与后续 Tenon Draft 的派生调用预算字段完全一致。
