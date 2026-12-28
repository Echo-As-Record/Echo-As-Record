# 配套版本与模块身份

以下是本教程使用的开发快照，不是稳定版本或已部署实例的承诺。客户端先从 `/info` 核对实例和共同支持的 HTTP 版本；不要从程序版本猜测客户端是否支持 WebView。

| 项目 | 练习基线 | 用途 |
| --- | --- | --- |
| [Eupho Core](../../package.toml) | 0.16.0，与本文同一提交 | HTTP `dev0-3`，消费 `eupho.app` 3.0 和 `eupho.processor` 2.0 |
| [Tenon Host 与 Python SDK](https://github.com/eupho-project/tenon-host/tree/96370915c357f82a95ceff36e7044dec2296bc99) | [Core 锁定的修订](../../pyproject.toml) | 清单格式 1、进程协议 1.0、Pipe 1.0、源码白名单、模块缓存和启动时限 |
| [官方空模板](https://github.com/eupho-project/eupho-package-template/tree/f8b65c38f4e530fb156626bc14a00a37c8c62521) | `example.blank.main` | 一个 `default` 入口，`exports` 为空，无反向依赖和数据权限 |
| [Eupho Records](https://github.com/eupho-project/eupho-records/tree/4337995c2a36fc5beda624fff8da92ab522969a9) | `eupho.records.main` | 唯一 WebView 业务示例；`browse` 依赖 `eupho.context` 3.0 和 `records.read` |

复现时分别设置 `EUPHO_REV`、`TEMPLATE_REV`、`RECORDS_REV` 为本次审阅的 Server、空模板和 Records **完整提交号**。上表链接用于定位源码；分支可能移动，不能拿分支名代替审批。构建宿主时从 `tool.uv.sources.tenon-module-sdk.rev` 读取完整修订，见[准备配套工具](testing.md#准备配套工具)。模块作者可以直接实现公开协议，不必使用 Python、指定 SDK 或示例目录结构。

[文本计数练习](getting-started.md#修改文本计数)单独使用[历史 Processor 快照](https://github.com/eupho-project/eupho-package-template/tree/db409b1af1ca0f43c61317741db582f3a5c0a7dc/modules/text_count)。只复用该处理器的源码及离线测试。该快照的两个旧 App 使用 `eupho.app` 2.0，不能用于本分支；不要用旧整包运行当前检查或联调。

## 不要混用版本号

以 Records 为例：

| 名称 | 从哪里看 | 用途 |
| --- | --- | --- |
| 完整 Module ID | `eupho.records.main` | 指定要启用、授权和调用的模块 |
| 模块软件版本 | 清单的 `[[modules]].version` | 标识实现，与包版本独立维护 |
| 进程协议和 Pipe | `protocol = "1.0"`、`pipe = true` | Tenon 消息和二进制端点交付 |
| 标准服务 | `eupho.app` 3.0 | Core 调用 `describe`、`get_frontend`、`call` |
| WebView Runtime | `frontend.default.runtime` 为 `1.0` | 客户端核对前端运行环境；Bridge 仍待两端验证 |

`app_revision` 是 Core 计算的应用契约修订，包含模块身份、软件版本和声明。单份 ZIP 的 `sha256` 只校验归档字节；Tenon 的包指纹则锁定整份交付内容。三者都不是用户授权。更新应用时重新核对目录，不用旧修订或旧页面继续调用。

## 修改身份之前

发布自己的功能时，选择自己的命名空间、包名和局部模块 ID，同步修改入口、交付白名单、离线测试及联调断言。不要用教学身份覆盖现有安装。不同身份不能自动继承私有数据、用户授权、个人设置或旧草稿。联调使用[独立测试实例](../../README.md#启用真实账号和存储)，不要把 HTTP 版本兼容当作存储兼容。
