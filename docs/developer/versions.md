# 配套版本与模块身份

下面是本组教程使用的开发快照，不是稳定版声明或在线实例的版本。站点上 `dev` 属于正在阅读的软件项目。Tenon 的文档可以先于 Eupho 更新；复现时以对应 Core 的实际依赖为准。

| 项目 | 本组练习基线 | 用来做什么 |
| --- | --- | --- |
| [Eupho Core](../../package.toml) | 0.15.0 · 与本文同一提交 | 模块准入、任务与应用调用，HTTP `dev0-2` |
| [Tenon Host](https://github.com/eupho-project/tenon-host) | 取下方 SDK 的锁定提交 | 清单格式 1，进程协议 1.0，支持 Pipe 1.0、源码白名单、模块启动时限和 Git 来源 |
| [官方模板](https://github.com/eupho-project/eupho-package-template/tree/dev) | `example.samples` 0.3.0 | 文本处理器 0.4.0 使用 Tenon Python SDK 和任务回调 4.0；两个应用不依赖 Pipe，递归交付 `modules/`，从两个源码根联调 |

[Core 的依赖声明](../../pyproject.toml)中 `tool.uv.sources.tenon-module-sdk.rev` 是构建宿主时使用的完整修订。[验收步骤](testing.md#准备配套工具)直接读取这个值。复现时核对模板清单中的包、模块和服务版本，将 `TEMPLATE_REV` 设为已审阅的完整提交号，不要直接使用分支名或旧的 0.2.0 包。下文指向 `dev` 的代码链接只用于导航，应在本地核对同一修订。模块作者可以直接实现协议，不必安装 SDK，也不必使用 Python。

## 不要混用版本号

以随手清单为例：

| 名称 | 值 | 用途 |
| --- | --- | --- |
| 完整 Module ID | `example.samples.daylist` | 选择要启用、授权和调用的模块 |
| 模块软件版本 | `0.2.0` | 标识实现；与包版本独立维护 |
| 进程协议 | `1.0` | Tenon 怎样与进程收发消息 |
| Eupho 服务 | `eupho.app` 2.0 | Core 怎样调用应用的 `describe` 和 `call` |
| 页面业务路由 | `example.daylist` 1.0 | 将页面操作映射到应用的具体业务方法 |

同一个 HTTP 前缀不代表进程协议、业务契约或存储兼容。联调使用[独立的 Eupho v2 测试实例](../../README.md#启用真实账号和存储)，分别核对[应用的回调依赖](../development/apps.md#先判断应用是否需要回调)和[处理器的切换要求](../development/live-tasks.md#切换和验证)。

## 修改身份之前

`example.daylist.main` 与 `example.samples.daylist` 属于不同的包，不是同一个模块的两种拼法。即使两个模块使用相同的页面，私有文档、授权和旧草稿也不能自动继承。发布自己的功能时，在根清单中选择自己的命名空间、包名和局部模块 ID，并同步审查入口、测试和 `files` 白名单。不要用教学身份覆盖现有安装。
