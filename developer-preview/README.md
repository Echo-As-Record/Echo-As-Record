---
audience: human
doc-type: guide
status: proposed
---

# Ear Developer Preview 0.2 · 从合成数据到跨端编辑

**Python 3.11+，只用标准库。** 先进入 `developer-preview/`，执行 `python3 --version`（Windows 可用 `py -3.11`）。以下以 `python3` 为例。无需构建客户端、运行真实 Tenon、登录或提供个人材料。

## 0.2 · Desktop、Phone 与应用开发者

```sh
python3 preview.py ui-check
python3 preview.py ui-demo
python3 preview.py check
python3 preview.py serve --port 8092
```

前两条分别校验页面/清单/调用映射、用同一个参考客户端对两种不同业务执行新建、保存、重读和重排。第三条包括 0.1 与 0.2 的测试，短暂使用本机随机回环端口。最后一条仅按需启动 **127.0.0.1** 内存模拟服务，Ctrl+C 停止。全程只用合成数据；不要输入真实账号、草稿或令牌。

- 先看[两端联调指南](ui/local.md)，再对比[日报](ui/examples/report.page.json)与[排练曲单](ui/examples/rehearsal.page.json)。这里没有内置 React/Flutter 渲染器，输出是可比对的 JSON。
- [契约导读](ui/README.md) · [共享验收向量](ui/cases/README.md) · [未定假设与边界](ASSUMPTIONS.md)。它们不是线上接口，也不改变 `dev0-1`。

## 0.1 · 从 Agent 对话到记录

**这是开发预览，不是线上 API 或 Tenon SDK。** 不需要先确定最终 App 形态。先选一段已经结束的合成对话，写出独立的转换函数，再把结果交给模拟处理任务。这里不读取任何工具的本机会话目录。

### 先在本机跑一遍

下载后只需保留 `developer-preview/` 目录。使用 Python 3.11+ 标准库，不用 `pip`、Docker、Rust、账号或模型。进入该目录执行（Windows 可用 `py -3.11`，macOS/Linux 可用 `python3`）：

```bash
python preview.py check
python uploader.py
python preview.py demo
```

- `check` 发现并运行预览专项测试，正常结束时显示 `OK`。它不调用线上服务。
- `uploader.py` 默认不发送数据，输出[14 个采集字段](fixtures/basic.metadata.json)。不要用真实材料测试。
- `demo` 启动独立处理器，再启动最小 App。默认用户 `alpha` 能读 1 条基础记录和 4 条消息记录；`metadata` 和 `content` 显示 `unavailable` 是预期行为。改用 `python preview.py demo --profile full` 对照。

**建议第一处修改**：照[处理器指南](docs/processor.md)复制对话处理器，在副本里改 `extract`，让 4 条记录变成 2 条。若用其他语言，先让自己的程序输出符合[合成片段格式](schemas/example-conversation.schema.json)的单个 JSON，管道传给 `python preview.py process --synthetic-stdin`，不必先实现 Tenon。

## 按任务找入口

| 你想做什么 | 先看这里 |
|---|---|
| 决定哪些代码在电脑，哪些在服务器 | [架构、术语和权限矩阵](docs/architecture.md) |
| 计算元数据、了解账号绑定与重试 | [原始数据上传](docs/raw-data.md) · [预览元数据 Schema](schemas/raw-data.schema.json) |
| 对比两种提取粒度，查看多个片段 | [处理器开发练习](docs/processor.md) · [结果样例](fixtures/basic.records.json) |
| 用 Rust、TypeScript 等写独立进程 | [单次调用协议](docs/protocol.md) · [清单示例](examples/conversation-processor/package.toml) |
| 判断哪些可以复用，哪些不能固化 | [重要假设及已知限制](ASSUMPTIONS.md) |

仅运行你信任的包。`--package` 会按当前用户权限执行指定的本地程序，不是沙箱。只有上传示例的显式 `--upload` 分支会向外部服务器写入；需要单独取得测试授权。预览处理不会访问服务器，正式上传也不会触发本机处理器。

## 今天可以开始的工作

1. 打开[示例对话](fixtures/conversations/basic.json)，将你熟悉的工具的**合成导出**转换成同样的消息列表。不要粘贴真实聊天、凭据、隐藏推理、工作目录或工具参数。
2. 把每个已冻结片段当作不可变的原始数据（Raw Data）。本地采集程序不必是 Tenon 模块，不直接写 Record。源会话继续增长时生成新片段，不能用旧 ID 覆盖原文件。
3. 处理器（Processor）只负责解析本次输入。以每条用户或助手消息生成一条记录（Record）为练习；这是例子，不要求所有处理器采用相同粒度。
4. 应用（App）只在获得授权后读取记录，管理自己的结果。想做搜索、日报还是其他功能可以后决定。

## 边界

- [服务端重写分支的上传契约](https://github.com/Echo-As-Record/Echo-As-Record/blob/67e7841f3cfd9ed5a6c96b4894a6e8e5b0860f5d/API-Standard.md)是 `dev0-1` 参考，不是当前 `dev` 上旧系统的手机采集协议。上传回执不证明已生成记录。
- [记录创建路径](https://github.com/Echo-As-Record/Echo-As-Record/issues/114#issuecomment-7906376316)和[记录查询说明](https://github.com/Echo-As-Record/Echo-As-Record/issues/116#issuecomment-7921644453)为新版设计；[Tenon 协议](https://github.com/Echo-As-Record/tenon-host/blob/27ae1d718047539e8373c4947db04ebae56e07b9/docs/protocol/README.md)也是草案。
- **当前阶段**：独立开发预览，未纳入仓库默认 pytest 收集范围。请单独运行 `python preview.py check`。预览中的 `demo.*` 不是实际服务名，示例命令不提供后台常驻、真实会话采集或生产存储。

## 可选联调 · 在真实 Tenon 上运行只读应用

此项 Linux 实验独立于默认预览。先在 [Tenon M9 分支对应版本](https://github.com/Absolute-2ero/tenon-host/tree/a24de41688db8d3b978e3d5bbc461e16f68643d7) 执行 `cargo build --release --locked`。再进入本仓库的 `developer-preview/`，用 Python 3.11+ 指定刚构建的可执行文件。

```sh
python3 tenon/check.py /absolute/path/to/target/release/tenon
```

[联调脚本](tenon/check.py)为每组用例新建临时目录和独立宿主。它打包现有[只读应用](examples/minimal-app/main.py)与运行助手，另装[测试对端](tenon/package.toml)。驱动通过宿主调用应用的 inspect，应用再通过宿主查询合成服务。派生请求用 parent_id 关联原调用。等提供者就绪后才启用单次调用的应用，避免把可选依赖尚未就绪误判为未授权。

依次输出 PASS none、PASS records、PASS records,metadata,content。脚本逐项比对预置合成夹具。只授予 records 时可见一条基础记录与四条消息，元数据和原件都应返回 unavailable。三个测试均不上传、不连接生产服务。这里只验证可信本机模块的服务可见性与结果，不验证系统级文件隔离、真实业务账号权限、处理流水线或客户端展示。
