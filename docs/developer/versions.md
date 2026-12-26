# 配套版本与模块身份

下面是本组教程使用的开发快照，不是稳定版声明或在线实例的版本。站点上 `dev` 属于正在阅读的软件项目。Tenon 的文档可以先于 Ear 更新；复现时以对应 Core 的实际依赖为准。

| 项目 | 本组练习基线 | 用来做什么 |
| --- | --- | --- |
| [Ear Core](https://github.com/Echo-As-Record/Echo-As-Record/tree/2932cb316a3a4157d30d8066cd13e9b9d059af41) | 0.11.0 · `2932cb3` | 模块准入、任务与应用调用，HTTP `dev0-2` |
| [Tenon Host](https://github.com/Echo-As-Record/tenon-host/tree/f219643ad5ac42f9b418a0eafac7bf1f1f4b4157) | 0.1.0 · `f219643` | 清单格式 1，进程协议 1.0，提供与 Core 配套的宿主和模块 SDK |
| [官方模板](https://github.com/Echo-As-Record/ear-package-template/tree/1dc0d49703f33da09ede2912b5fcf32066ef48de) | `example.samples` 0.2.0 · `1dc0d49` | 三个仅使用 Python 标准库的模块 |

[Core 的依赖声明](../../pyproject.toml)中 `tool.uv.sources.tenon-module-sdk.rev` 是构建宿主时使用的完整修订。[验收步骤](testing.md#准备配套工具)直接读取这个值。模块作者可以直接实现协议，不必安装 SDK，也不必使用 Python。

## 不要混用版本号

以随手清单为例：

| 名称 | 值 | 用途 |
| --- | --- | --- |
| 完整 Module ID | `example.samples.daylist` | 选择要启用、授权和调用的模块 |
| 模块软件版本 | `0.2.0` | 标识实现；与包版本独立维护 |
| 进程协议 | `1.0` | Tenon 怎样与进程收发消息 |
| Ear 服务 | `ear.app` 2.0 | Core 怎样调用应用的 `describe` 和 `call` |
| 页面业务路由 | `example.daylist` 1.0 | 将页面操作映射到应用的具体业务方法 |

同一个 HTTP 前缀不代表进程协议和业务契约兼容。Core 0.9.0 的应用不能只改清单版本来接入 0.11.0。核对[应用调用的变化](../development/apps.md#先判断应用是否需要回调)和[处理器的切换要求](../development/live-tasks.md#切换和验证)。

## 修改身份之前

`example.daylist.main` 与 `example.samples.daylist` 属于不同的包，不是同一个模块的两种拼法。即使两个模块使用相同的页面，私有文档、授权和旧草稿也不能自动继承。发布自己的功能时，在根清单中选择自己的命名空间、包名和局部模块 ID，并同步审查入口、测试和装配白名单。不要用教学身份覆盖现有安装。
