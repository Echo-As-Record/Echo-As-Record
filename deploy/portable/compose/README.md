---
audience: human
doc-type: guide
based-on: 根 Compose 发行入口、生产账号目录配置与现有 API 镜像
---

# Docker Compose：运行私有 Web 和账号目录

在仓库根目录使用[发行 Compose](../../../compose.yaml)。它启动可登录的 Web/API 和持久化账号目录，不要求宿主 Python、systemd、宿主建账号或挂载 Docker socket。它不是用于已有站点升级的安装器。账号目录不需要 PostgreSQL 或消息队列；本模式不虚设这些服务，也不提供个人 Storage、材料处理、录音派工、模型调用或设备交换。

## 首次启动

使用 Linux 容器、可信的本地 Docker Engine **28 或更新版本**（含回环端口发布隔离修复）、支持命名卷子路径 `volume.subpath` 的现代 Compose 插件（建议 2.35+）和 Buildx。初次构建需要能取得 API 镜像的基础镜像和锁定的 Python 依赖或具备对应缓存。以下是 POSIX shell 命令；Docker Desktop 也须具备这些引擎/插件能力，不能通过移除子路径隔离来兼容旧版。

```sh
# 在仓库根目录执行；新装先选从未使用过的项目名和未被占用的端口。
export COMPOSE_PROJECT_NAME=ear-private
export EAR_PORT=18186
docker compose config --quiet
docker compose up -d --wait
docker compose ps -a
```

不设置 `EAR_PORT` 时默认为 `18186`；选择十进制 1–65535，不写地址或范围。**记下项目名和端口**，后续执行命令时使用相同值。Compose 自动从本仓库构建，先让无网络的一次性 `bootstrap` 正常退出，再启动 `core`。后者仅发布宿主回环上的 `http://127.0.0.1:18186/`（端口按实际值替换）：请用 **127.0.0.1** 而非 `localhost`，请求 Host 须匹配配置来源。不要把它直接转发到公网，或改成监听宿主全部网卡。`healthy` 仅表示 Web/API 的 `/health/live` 有响应，**不是个人空间、外部模块或完整业务就绪**。

## 安全领取首次 owner 凭据

```sh
umask 077
handoff=$(mktemp -d "$HOME/ear-owner.XXXXXXXX")
docker compose cp bootstrap:/state/handoff/owner.json "$handoff/owner.json"
```

使用自己有权管理的本机私有目录和密码管理器读取该文件，用 `credential` 字段在网页登录。不要把文件放入 checkout、发送到聊天、粘贴进 URL，或将凭据写入 Compose 环境、命令行或日志。它不是无鉴权预览令牌。初始化时仅生成一次；重启、重建均不显示或轮换口令。`bootstrap` 能访问完整私有卷；业务容器仅挂载其中 `data`（读写）和 `config`（只读）两个子目录，不能访问 `handoff`；两种容器都以非 root 身份、只读根文件系统、零 Linux capabilities 运行。能控制 Docker daemon 的人仍能读取卷，需视为可信管理员；回环发布也不能替代应用认证。

## 重启与数据

```sh
docker compose stop
docker compose up -d --wait
# 若要移除容器而保留数据，使用 docker compose down，不加 -v。
```

账号目录、配置、初始化绑定标记和原始私密交接保存在项目命名卷 `<项目名>_state`，不在容器可写层。启动拒绝不完整或配置不匹配的代：保留现场，核对原项目名、端口及卷。不要删标记、改账号文件、执行 `down -v`、`volume prune` 或重新引导来修复登录。备份须在停止写入后保护**整卷**，包括文件权限与三个目录的绑定标记；单独的 owner 文件不能恢复账号库。更换项目名不是重启，会选择另一套资源。此发行不负责把此卷迁入[受管宿主安装](../../fresh-host/README.md)，也不能接管那种安装的状态。

## 验证范围

打开页面，用 owner 身份登录；未提供凭据的 `/v1/me` 必须拒绝。可在专用测试项目中创建合成账号，用 `down`（不带 `-v`）和相同参数 `up -d --wait` 重新建容器，再核对原 owner 和账号仍有效。不要在真实安装造测试账号。

仓库的[发行测试](../../../tests/test_portable_compose.py)默认只做静态接线检查。可在具备上述 Docker 条件的本地测试机执行 `EAR_RUN_PORTABLE_COMPOSE=1 uv run pytest -q tests/test_portable_compose.py`：验收会检查新的随机项目名、卷、镜像和可用回环端口，构建并运行专用项目，实际读取 owner 身份、确认匿名拒绝、写入合成账号、重建后再次核对，最后仅清理该次项目资源。可同时设置 `EAR_PORTABLE_CHROME` 为本地 Chromium 可执行文件的绝对路径（需 Node.js）；这时由[共用浏览器验收](../accept_browser.py)在网页实际创建普通账号、用它登录并确认个人初始化明确不可用，再用原 owner 核对同一账号在容器重建后保留。不以此代表账号 provisioning、设备或录音链路通过。
