---
audience: human
doc-type: guide
based-on: 根 Compose 发行入口、受信开通服务和隔离账号进程
---

# Docker Compose：启动并开通个人空间

这是本地试用的候选版，不是生产升级工具。请使用 Linux x86-64、本地 Docker Engine 28+、Buildx 和支持 `volume.subpath` 的 Compose 插件（建议 2.35+）。**运行容器的内核必须启用 Landlock 且 ABI ≥ 6**，支持 pidfd 和 seccomp。首次构建要能取得基础镜像、依赖、PostgreSQL 源码和 NATS 归档，或具备相应缓存。宿主不用安装 Ear 服务、Python、数据库或消息服务。

## 首次启动和登录

在对应提交的干净仓库根目录使用[发行入口](../../../compose.yaml)，不要使用开发栈。新装选择未使用过的项目名和空闲端口；以后保持相同设置。

```sh
export COMPOSE_PROJECT_NAME=ear-private
export EAR_PORT=18186
docker compose up -d --wait
docker compose ps -a
```

也可前台运行 `docker compose up`。一次性 `bootstrap` 正常退出是预期结果。`core` 负责 Web/API、开通与私有 PostgreSQL、逐户 JetStream；无网络的 `jail` 负责隔离账号服务。前两者以非 root 用户运行；只有[隔离监督器](../compose-isolation/README.md)保留切根和分配身份所需的四项能力。无特权容器，不挂宿主 Docker socket。能控制 Docker 的人必须是可信管理员。

在同一项目中，将首次交接文件复制到自己的私有目录：

```sh
umask 077
handoff=$(mktemp -d "$HOME/ear-owner.XXXXXXXX")
docker compose cp bootstrap:/state/handoff/owner.json "$handoff/owner.json"
```

1. 在可信本机私下读取 `credential`，用它登录 `http://127.0.0.1:18186/`。不要把令牌放在 URL、命令行、日志或仓库中。只有引导容器挂载完整的 `state` 卷，`core` 看不到 `handoff`。
2. 在「设置 → 账号管理」创建普通账号，立即保存只显示一次的新令牌，私下交给本人。
3. 在「设置 → 账号」退出并切换账号。用普通用户令牌登录，点「初始化个人数据环境」，等到「个人数据环境已就绪」。容器 `healthy` 不等于账号就绪。默认不执行录音任务、模型调用或 GPU 推理。模块安装、账号允许和识别环境授权是三件事。

## 最小发行与模块安装

在独立项目运行 `docker compose build --build-arg EAR_MODULES=core` 后用 `docker compose up --no-build -d --wait`；不要加设备覆盖。默认 `EAR_MODULES=stock`。仅录音使用 `EAR_MODULES=recording`。录音另接设备时选 `EAR_MODULES=recording-devices`，另按设备覆盖说明准备网络模块镜像。 最小发行可以独立建号、登录、开通个人空间和管理空清单。按[模块安装与运行授权](../../../docs/proposals/portable-distributions.md#模块安装与运行授权)安装额外应用或配置离线识别。只替换程序，不删除账号目录；启停模块不等于卸载数据。

## 仓库外的站点配置

在检出目录之外的私有环境文件中保存 `COMPOSE_PROJECT_NAME`、`EAR_PORT`，需要已有 TLS 代理时另加 `EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN=https://ear.example.test`。用 `docker compose --env-file /private/ear/site.env up -d --wait`；所有后续操作使用同一环境文件，避免 shell 中同名变量覆盖。保留原项目名和端口。只有 core 接收站点来源；映射仍仅绑定回环。参见[入口约束](../../../docs/proposals/portable-distributions.md#发行与站点配置分离)。

管理员可在「设置 → [模型访问策略](../../../modules/core/llm_gateway/README.md#portable默认无外发)」在线更新允许的模型服务，不需要重启容器。`core` 对 `config` 的挂载仍为只读。首次启动新版时，若 `state` 卷中尚无 `data/personal/model-access/`，会建立该私有目录，用旧 `config/model-policy.json` 初始化访问范围（缺省关闭）。之后只读写新目录中的 `model-policy.json`，不再读取旧配置；新文件缺失即关闭。备份保留整个目录，不要删除目录重新导入。降级前另核对旧清单，避免恢复已撤销的授权。

## 停止、重启与排查

- 运行 `docker compose stop` 停止服务，或 `docker compose down` 移除容器。用原项目名、端口和镜像执行 `docker compose up -d --no-build --wait` 重启。不要用 `down -v` 或 `volume prune`。停写后一起保护 `state`（身份、配置、交接、数据库和消息数据）、`pool`（逐户文件树与绑定）、`link`（私有通信）及原镜像。
- 从旧账号目录升级：正常停止旧项目，备份后保留项目名、端口和原卷，用新检出运行 `docker compose up --build -d --wait`。旧令牌仍用于网页登录和自助开通。**同镜像重建不等于换镜像升级**：已开通账号切换兼容镜像时会先验证旧程序、授权和日志，分阶段更新程序树，不移动个人状态。中断后用同一目标镜像重试。旧程序保留在受保护的 `pool` 卷内，需要预留空间。这不迁移数据库主版本、消息服务或权限模型。不要删回执、删卷或重新引导。
- 网页 `403`：用 `127.0.0.1`，不要换成 `localhost`；SSH 转发应在两端用配置的同一端口。端口只发布到回环，不要直接暴露公网。
- 启动失败或初始化一直未完成：先点「重新检查状态」，再查看 `docker compose ps -a` 和 `docker compose logs --tail=60 bootstrap jail core`。核对内核隔离能力、端口、磁盘空间、原卷和镜像是否匹配。保留现场，不关闭安全策略；只分享脱敏后的错误阶段。

## 复验

在独立的本地测试机准备 Node.js 和 Chromium，从仓库根运行：

```sh
EAR_RUN_PORTABLE_COMPOSE=1 EAR_PORTABLE_CHROME=/absolute/path/to/chromium \
  uv run --locked pytest -q tests/test_portable_compose.py
```

[发行测试](../../../tests/test_portable_compose.py)创建并清理随机项目，真实浏览器建号、初始化两户并修改各自开关；另用认证 HTTP 核对反馈写入、重放、交叉 ID 拒绝及重建后读取。未启用真实项目测试时不算通过。详见[验收范围](../../../docs/proposals/portable-distributions.md)。
