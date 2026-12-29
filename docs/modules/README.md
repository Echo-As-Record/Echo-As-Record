# 为 Eupho 开发功能模块

想给用户做一个可交互的页面，写一个 **App**。想在收到一份原件后生成记录，写一个**处理器**。两者都由 Tenon 启动，不需要改 Core、连接它的数据库或另开 HTTP 服务。

本教程配套 **Core 0.17.0 开发分支**，使用 HTTP `dev0-3` 和 `eupho.app` 3.0。WebView 的客户端运行环境与 JavaScript Bridge 仍是候选契约，不能据此认定已上线或已通过 Desktop、Phone 真机验证。先核对[配套版本](versions.md)，只在隔离环境使用合成数据。

## 先选一种任务

| 想做什么 | 从哪里开始 | 预期结果 |
| --- | --- | --- |
| 确认新 App 能启动 | [取得空模板](getting-started.md#取得模板) | `example.blank.main` 交付一个空页面，不调用业务方法 |
| 阅读本人记录 | [追踪一次查询](app.md) · [WebView 页面和 Bridge](ui.md) | `eupho.records.main` 获准后按日期浏览、翻页和展开长文 |
| 从原件生成记录 | [修改文本计数](getting-started.md#修改文本计数) · [处理器开发](processor.md) | 用单独的历史处理器练习计算字符数和字节数 |

官方模板只提供一个空 App。**Eupho Records 是独立仓库中的唯一 WebView 业务示例**，不是模板里的第二个模块。处理器练习不需要安装任何 App。一个模块只承担一种 Eupho 角色；既要处理原件又要展示记录时，将两者分开。`eupho.collector` 当前仅识别角色，尚无开放的采集写入通道。

## 一份笔记经过了什么

Core 保存收到的笔记原件并创建基础记录。如果当时已有匹配且获准的处理器，它还可以为这份笔记生成一条字符统计，由 Core 发布。此时账号里可能有 **1 份原件、2 条记录**。Records 只读用户已授权的记录，不接收原件，不要求原来的处理器仍然在线。

## 模块怎样接入

1. **Tenon 管理程序。** 在 `package.toml` 声明模块身份、启动命令、提供和消费的服务。管理员审核源码与指纹，安装、授予服务许可并启用模块。服务许可不能隔离同一系统账号下执行的代码。
2. **Core 识别业务。** 模块就绪后，Core 通过获准绑定调用 `describe({})`。处理器声明输入和输出；App 声明前端归档和导出方法，由 Core 获取并检查归档。通过准入后模块才出现在在线目录。
3. **用户决定数据范围。** 启用 App 不等于授权读取记录。处理器需要用户确认输入条件。设置偏好也不能替代数据授权。

先做[源码包检查](testing.md)，再由客户端加载页面。只有通过 Tenon 运行的 Core 才能发现功能模块；模块就绪、目录准入、页面可交互和用户同意是不同的检查点。

## 按问题查阅

- 声明业务能力：[角色与准入](../protocol/services.md) · [个人设置](settings.md)
- 实现处理器：[描述和接手](../protocol/processor.md) · [任务回调](../protocol/task-context.md)
- 实现应用：[前端和调用](../protocol/app.md) · [业务上下文](../protocol/context.md)
- 安装与联调：[安装 Tenon](../guide/install.md) · [装配和授权](../guide/modules.md) · [集成验证](../verification.md) · [客户端 HTTP 契约](../api/README.md)
