# Ear Server

Ear 用于采集、保存和查看录音等个人原始数据。本仓库提供手机端和桌面端共用的服务端 API。

服务端正在重写。当前提供健康检查、服务信息和 API 文档，尚未开放注册、登录、上传和查询功能。

## 本地运行

准备好 [uv](https://docs.astral.sh/uv/getting-started/installation/) 和 Python 3.14 或更高版本。在仓库根目录首次启动前，复制[示例配置](config.example.toml)：

```sh
cp -n config.example.toml config.toml
```

如有需要，修改复制后的 `config.toml`，然后启动服务：

```sh
uv run --locked --no-dev python main.py
```

首次运行时，uv 会自动创建虚拟环境并按锁文件安装运行依赖。默认仅监听本机 `127.0.0.1:8001`。按 `Ctrl+C` 停止。

下文的访问地址均以默认配置为例。

## 验证服务

`GET /health/live` 无需认证或参数。在浏览器打开[健康检查](http://127.0.0.1:8001/health/live)，或在另一个终端执行：

```sh
curl -i http://127.0.0.1:8001/health/live
```

收到 HTTP `200` 和 `{"status":"ok"}`，表示服务可以响应 HTTP 请求。此检查不访问数据库或其他外部依赖。

打开[服务信息](http://127.0.0.1:8001/info)可查看软件版本、协议版本和运行模式。当前为 `mock`，各部署共用占位实例 ID，仅用合成数据联调，不要发送真实凭据或录音。

## 参与开发

查阅 API 文档、配置开发环境或提交代码，请看[贡献指南](CONTRIBUTING.md)。
