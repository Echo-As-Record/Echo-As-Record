---
audience: ai
doc-type: status
based-on: 源材料收件基线 10f8d0d 及审阅分支的分类模块拆分、代码和测试入口
---

# 当前实现与设计差距

**源码范围：服务端重构及审阅分支的模块拆分。** 详细用法见[模块入口](../docs/README.md#按模块阅读)；部署状态按实例核对。

| 范围 | 当前实现 | 待办或运行条件 |
|---|---|---|
| 采集与核心收件 | [LibreChat 采集](../modules/collection/librechat/README.md)、[旧 Ear 采集](../modules/collection/legacy_ear/README.md)和业务记录转换分别维护。[核心收件](../modules/core/materials/README.md)持久保存材料及去向后回执；默认关闭，可显式开启配对设备直连或加密中继。 | iOS 联调、客户端第三方采集插件的安装与运行机制待完成。旧手机、网页和拉取命令保留各自的默认路径。 |
| 预处理 | 录音转写、环境音、声纹、位置转换与归属；LibreChat 单轮和指定旧 Ear Evidence 可选持久分派。见[录音](../modules/preprocessing/recording/README.md)、[位置](../modules/preprocessing/location/README.md)和 [LibreChat](../modules/preprocessing/librechat/README.md)。 | 收件、投递、业务入库各有状态；旧 Ear 路径转换既有识别结果。 |
| 存储与事件 | 内存与 PostgreSQL 后端、远程 SDK、Outbox/Relay、持久订阅、类型级权限、管理反馈、凭据及存储侧历史恢复。见[存储接口](../modules/core/storage/ai-docs/interface.md)。 | 新空库可显式初始化 core 轮廓；旧库沿用原轮廓。备份回环在隔离环境验证。 |
| 归属与调度 | 声纹和 GPS 分别处理，复用归属写入方；可信 core 轮廓与持久 journal 提供远程调度。见[归属](../libs/ear_attribution/README.md)和[依赖分析](../modules/core/dependency/README.md)。 | `reevaluate_related` 消费与历史任务分配待接线。 |
| 活动提取与模型网关 | 提取模块处理活动划分、选规则、纯 Markdown 和建议；模型经网关调用，有 Octopus 与兼容 New API 的入口。见[提取](../modules/extraction/activity/README.md)和[网关](../modules/core/llm_gateway/README.md)。 | 真实识别、模型效果和真实外部动作各自验收；未知结果走显式恢复流程。 |
| API、Web 与外部动作 | Web 宿主挂载「活动与笔记」和「时序记录」，API 提供收件、业务反馈和管理入口。见[API](../modules/core/api/README.md)。 | action-v2 由宿主显式接入可信适配器；运维分别检查管理状态和进程就绪状态。 |
| 多用户 | [双账号隔离预览](../docs/design/multiuser.md)：独立数据库与业务读取；清单生成个人设置和任务表单，worker 按账号和模块领取并回交。[账号运行配置](../deploy/account-runtime/README.md)复用既有模块命令，隔离网络、文件卷与凭据；隔离验收已从网页录音上传经真实存储、总线与手动提取跑到 Chromium 活动／笔记展示，模型用替身。 | 双账号预览已接通固定合成录音到笔记；未开放真实上传。正式账号生命周期、真实渠道、定时提取、常驻共享推理及生产多用户上线待完成。 |
| 第三方模块 | [统一清单与 SDK](../docs/modules/third-party-module.md)、受信外部包目录、权限状态和运行心跳；模块中心按清单分类。 | 进程由部署方管理；客户端第三方插件运行与安装待设计。隔离验收使用仓库外的合成模块。 |
| MCP 与实验功能 | [MCP 入口](../modules/core/api/README.md#mcpcodex-与-claude-code)提供证据／人物查询和归属纠正；[人物记忆](../modules/applications/habit/README.md)为实验功能。 | [只读优先 MCP](../docs/proposals/mcp-interface.md)待评审。 |

## 待对齐事项从哪里查

- **设计是否已确认**：以[决策索引](../docs/decisions/mvp-confirmed-decisions.md)和[现行设计](../docs/design/design-v1.2.md)为准；候选设计走[提案索引](../docs/proposals/README.md)。
- **接口与权限**：用 `contracts/`、模块测试及当前源码核对。调度接口、历史分配和插件动作交接有单独边界；字段冻结、权限扩大或产品行为改变按仓库规范审核。
- **是否验证过**：用[验证与验收指南](verification.md)确定口径。小样本、隔离容器、真实模型和连续运行分别取证。
