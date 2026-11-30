---
audience: human
doc-type: guide
---

# macOS 常驻模板

先在独立克隆运行 `uv sync --frozen`，再把占位模板 `adapter.plist` 中的仓库、配置和日志路径改为部署目录的绝对路径。私有 JSON 配置权限设为 0600，内容为环境变量名到字符串的映射，键限 `EAR_ADAPTER_` 前缀。将配置保存在仓库外。

必需配置：`EAR_ADAPTER_EAR_URL`、`EAR_ADAPTER_DATA_ROOT`、`EAR_ADAPTER_STORAGE_URL`；凭据可直接设 `EAR_ADAPTER_EAR_TOKEN`、`EAR_ADAPTER_STORAGE_TOKEN`，也可通过 `EAR_ADAPTER_GATEWAY_FILE`（读取 `service_tokens.adapter`）和 `EAR_ADAPTER_STORAGE_TOKEN_FILE` 读取独立文件。迟到 Context 使用 `EAR_ADAPTER_DELIVERY_DB`。使用仓库内的 `deploy/adapter.py`，显式配置部署目录、端口及凭据。

先执行 `uv run python deploy/adapter.py --config /PRIVATE/CONFIG/adapter.json once`，核对存储中的结果后，再由部署者安装模板并管理服务的启停。常驻间隔在模板参数中设置。生产切换须让接收端、识别端和预处理指向同一 inbox。

`deploy/legacy_ear.py --config <已有模型配置> --service-dir <目标服务数据目录>` 准备兼容识别实例。目标必须与外部旧 Ear 的 `OCTOPUS_DATA_HOME/local/service/<该源码的服务身份>` 一致；服务身份以旧 Ear 自身源码为准。兼容实例保留至自有识别替代，移除日期待定。
