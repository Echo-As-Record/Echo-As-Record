# Eupho Server

Eupho（Euphonium）用来采集、保存和查看录音等个人数据。本仓库提供 Eupho Desktop 和 Phone 共用的服务端模块 **Eupho Core**。

上传一份文件后，Core 会保存原件并创建一条可以独立编辑或删除的基础记录。需要更多功能时，你可以安装处理器生成转写等记录，或使用应用浏览自己的记录。处理器和应用需要相应的用户授权。

## 安装与运行

Core 通过 [Tenon](https://github.com/eupho-project/tenon-host) 运行，支持 Linux x86_64 和 ARM64。无须单独安装 PostgreSQL、Python 或 uv。首次启动可能需要联网。

1. 按[安装指南](docs/guide/install.md)准备配套的 Tenon 和独立运行根 `$ROOT`，检查并安装本地或 Git 源码包。
2. 新实例按[配置说明](docs/guide/configuration.md)创建初始管理员。**已有数据请先阅读[备份与恢复](docs/guide/backup.md)**，不要重新初始化。
3. 在运行账号的终端启用并启动 Core：

```bash
tenon --root "${ROOT:?}" enable eupho.core.main
tenon --root "$ROOT" run
```

输入 `status`，等 `eupho.core.main` 就绪后移除配置中的 `[initial_admin]`。在本机访问 [服务信息](http://127.0.0.1:8001/info)，确认实例身份和 `normal` 模式。输入 `stop` 停止宿主。

## 了解更多

- [认识 Eupho Core](docs/guide/README.md) · [在线文档](https://eupho-project.github.io/docs/eupho/)
- [开发功能模块](docs/modules/README.md) · [接入 HTTP API](docs/api/README.md) · [参与 Core 开发](docs/CONTRIBUTING.md)
