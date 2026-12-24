# Ear 术语入口

重写后的跨端契约以 [API 设计规范](../API-Standard.md) 和[架构决策](../DECISIONS.md)为准。旧文档里提到的 MVP 七模块术语表可在[重写前的固定修订](https://github.com/Echo-As-Record/Echo-As-Record/blob/26563fb584af16a3d98e507a71804cced6a80e8c/docs/glossary.md)查阅。历史提案不是当前 API，也不代表功能已经上线。

- **原始数据（Raw Data）**：不可变原件及其采集信息。原件仅指文件本身。
- **记录（Record）**：Core 创建的基础记录，或处理器围绕单一来源产生的记录。用户可以独立修订记录，不改写原件。见[记录契约](../API-Standard.md#记录)。
- **处理批次**：同一个 `processing_id` 下的一次处理及其结果。失败后显式重试和主动重新处理不是同一件事。见[任务契约](../API-Standard.md#处理任务)。
- **活动（Activity）**：应用可在私有数据中组织的业务概念，可跨多条记录，不等于基础记录或通用事件总线消息。

服务端支持、特定实例已安装和当前用户已授权是三种不同的状态。请以 `/info`、应用目录和实际授权为准。
