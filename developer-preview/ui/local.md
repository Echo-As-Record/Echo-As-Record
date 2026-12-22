---
audience: human
doc-type: guide
status: proposed
based-on: D3 / D4 R1，Desktop 与 Phone 在 #116 的建议
---

# 两端联调 · Preview 0.2

想验证的不是某个日报界面长什么样，而是：**换成另一个服务和另一组字段，客户端能否不改代码就读、改、保存？** 本目录把一份设计拆成声明校验、可控的本地 HTTP 服务、无图形界面的参考客户端和可移植测试向量。只用 Python 3.11+ 标准库，命令从 `developer-preview/` 运行。Windows 可用 `py -3.11` 代替 `python3`。

## 第一次运行

```sh
python3 --version
python3 preview.py ui-check
python3 preview.py ui-demo
python3 preview.py check
python3 preview.py serve --port 8092
```

- `ui-check` 读取两套声明、清单、目录、九组方法信封。自定义副本可用 `ui-check --root path/to/ui`。它只读取副本里的 `examples`，使用预览自带的两份可信 Schema，绝不执行包内命令。每个示例包只含一个模块，页面资源必须是同目录的 JSON 文件，版本演示只覆盖 `x.y.z`。不是完整 Tenon 安装校验或通用 JSON Schema 引擎。
- `ui-demo` 直接调用进程内模拟网关，按部署好的描述构造两个条目、保存、重读、互换顺序并再次保存。输出应当有曲单和日报两份文档，第二条已经排在第一条前面。测试数据不写入之后启动的 HTTP 进程。
- `check` 包括 0.1 和 0.2 专项测试。用例需要可用的本机 IPv4 回环和临时文件夹，无需互联网。若系统默认 Python 太旧，请显式选择 3.11+。仓库根的默认 pytest 不会自动收集这些专项测试。
- `serve` 只监听 `127.0.0.1`，`--port 0` 自动分配，按 Ctrl+C 关闭。**每次进程启动都是新的空实例**，不会持久保存草稿、文档或回执。进程内模拟 `restart` 则保留文档。以下帮助不要求打开其他网络入口。

## 客户端入口

`GET /info` 不带账号，先确认 `mode=mock`、`api_versions` 包含 `preview-02`。其余调用在 `/api/preview-02` 下，带 `X-Preview-Account: alpha` 或 `beta`；写请求用 UTF-8 JSON 对象和 `Content-Length`，上限 256 KiB。成功直接返回 JSON，错误为 `application/problem+json`。**不发送真实 Bearer、Cookie 或真实业务数据。** 该端口不做认证，任何本机进程都可扮演演示用户并操作实验状态，不应对外转发。只收本机 `Host`（含端口），拒绝浏览器来源和跨域调用、分块传输及真实凭据头；不提供 TLS。Desktop 走宿主网络层，iOS 模拟器可试用回环，真机的回环不是开发机。

```sh
curl -sf http://127.0.0.1:8092/info
curl -sf -H 'X-Preview-Account: alpha' http://127.0.0.1:8092/api/preview-02/modules
```

**建议的客户端接入顺序**：从目录读取目标 `installation_id`、`app_revision`、能力和 `exports`，不可依赖数组下标。`alpha` 模拟用户已手动启用两应用，`beta` 模拟新账号，默认停用。均没有记录、外发或后台权限。手工保存不要求这些额外权限。申请设置使用完整权限集合和当前 `policy_revision`，不要硬编码示例中的 `p1`。

| 方法与相对路径 | 行为 |
|---|---|
| `GET /modules`、`GET /modules/{installation_id}` | 当前账号的完整清单或一项；`availability` 与 `enabled` 独立 |
| `GET /modules/{installation_id}/resources/{app_revision}/default` | 返回静态页面；两个样例只交付通用变体，无图标。过期修订返回 409 |
| `PUT /modules/{installation_id}/access` | 模拟启用、停用和授权；参照[写入与冲突](examples/access.json)。退出页面不等于停用 |
| `POST /app-calls` | 请求体是[样例](examples/calls.json)中的 `request` 部分，目标与方法须匹配当前安装、交付与导出。写操作带 UUIDv7 `request_id` |
| `POST /_preview/control` | **仅供测试驱动**控制在途任务和可用性，不是页面可调用的业务方法 |

[固定向量](examples/calls.json)中 `r1`、`r2` 代表已准备的状态，并不是启动后已有的文档。HTTP 服务初始为空；新建用 `base_revision:null` 和客户端新 ID。随后保存、生成或删除必须用真实返回的对象 ID 和修订。下面的 Python 示例在**刚启动的进程**上运行一次。它只连接固定本机端口，不从环境中读取凭据。

```python
import json
from http.client import HTTPConnection
from ui.bindings import Editor


def send(method, path, body=None):
    conn = HTTPConnection("127.0.0.1", 8092, timeout=5)
    try:
        conn.request(
            method,
            "/api/preview-02" + path,
            None if body is None else json.dumps(body).encode(),
            {"X-Preview-Account": "alpha", "Content-Type": "application/json"},
        )
        res = conn.getresponse()
        value = json.loads(res.read())
        assert res.status in (200, 202), value
        return value
    finally:
        conn.close()


for module in send("GET", "/modules")["modules"]:
    path = "/modules/{installation_id}/resources/{app_revision}/default".format(**module)
    page = send("GET", path)
    editor = Editor(module, page, "2026-12-21")
    seq, read = editor.begin_read()
    editor.receive(seq, send("POST", "/app-calls", read))
    if editor.loaded[editor.doc] is None:
        from ui.ids import new_id

        row = {f["bind"].split(".")[1]: f["label"] for f in editor.layout["edit"]}
        editor.edit().append({editor.key: new_id(), **row})
        write = editor.request("save")
        saved = send("POST", "/app-calls", write)
        assert send("POST", "/app-calls", write) == saved
        editor.ack(write, saved)
    print(page["title"], send("POST", "/app-calls", read))
```

## 怎样稳定复现难测的状态

1. **冲突**：两个窗口都用 alpha 打开同一天，各保留一份原修订。修改第一份并保存；第二份使用独立 `request_id` 和旧修订，预期 `409 revision-conflict`，保留草稿。同一请求重试须沿用原参数及请求 ID；同号改参返回 `request-id-conflict`。
2. **生成中**：用[权限请求](examples/access.json)的第一项申请演示目标和三项授权。若已改过权限，先更新基准。`generate` 返回 202，当前没有日报时 `id`、`base_revision` 均传 null；`get` 返回 `generation.status=running` 和模拟专用 `task_id`。任务**不会自动完成**。通过下述控制口结束它。手工确认的生成不额外要求无人值守后台权；所有模型结果都是本地构造的固定合成内容。
3. **迟到任务**：生成期间允许手工保存或删除；带旧任务号的完成请求只返回当前状态，不得写回或终止另一个新任务。模拟撤回记录读取、模型或外发许可会中止相应在途任务。相同生成请求的重放只返回当初受理回执，不再次执行，用 `get` 查现在的状态。
4. **断网与恢复**：`offline` 模拟提供者不可用（503），不是网络物理断开；实际丢包请在客户端测试驱动中丢弃响应。`upgrade` 后旧请求与旧 UI 地址均返回 409。重新读取目录和页面，不用新修订重放旧请求。

控制请求体示意（使用刚获取的动态值而非尖括号）：

```json
{"installation_id":"<安装 ID>","action":"finish","date":"2026-12-21","task_id":"<原任务 ID>"}
```

`finish` / `fail` 只影响所选账号的指定任务。`offline` / `online` / `restart` / `upgrade` 仅传 `installation_id` 与 `action`，模拟该安装对**所有演示账号**的运行变化。后两项中断进行中的生成，保留业务文档；`upgrade` 还更换交付修订。完全退出再启动 `serve` 才重置全部数据。

## 从哪里改，哪里还没有实现

| 入口 | 边界 |
|---|---|
| [validate.py](validate.py) | 两份受限 Schema、语义映射、示例目录和导出校验。仅验证随包 R1 子集，不执行服务 |
| [bindings.py](bindings.py) | 不区分业务名称的参考编辑器：移交请求快照、迟到读、保存应答、冲突和草稿隔离。调用前由客户端核实身份与授权；生产客户端还须自行实现 `when`、确认、存储、渲染和无障碍 |
| [gateway.py](gateway.py) / [server.py](server.py) | 受限目标、授权模拟、回环 JSON；不发真实 User Context、不做网络鉴权，也不启动应用程序 |
| [engine.py](engine.py) | 两个特定应用的内存业务、批次令牌和 24 小时去重。没有真实 LLM、持久任务或定时调度。它与 0.1 的子进程模拟分离 |
| [共享向量](cases/README.md) | 22 个拒绝层级有独立测试；其他向量是跨端用例，不代表都已由 Python 执行。Markdown 树、无障碍、草稿受保护落盘、模拟器和真实客户端仍须两端实测 |

本预览不提供通用脚本解释器或生产级数据安全保证。参与者应只互传最小可复现的**合成**输入、所用提交及预期与实际行为，不要附真实对话、账号或日志。
