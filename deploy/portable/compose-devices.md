---
audience: human
doc-type: guide
based-on: 便携 Compose 默认设备覆盖、锁定的受权设备镜像和按户收件管理协议
---

# Docker Compose：默认设备交换模块

[便携发行](compose/README.md)默认启动 `devices` 管理容器，**不会自动允许设备配对**。需要可用的外部 HTTPS 入口、获准的设备网络出站和同版受权镜像；缺少来源或镜像参数时配置解析失败，不自动降级。无需设备时显式使用 `docker compose -f compose.yaml …`，包括公开 CI。不要让此项目接管旧接收器、其他部署的配对关系或销户数据。

## 使用已交付镜像

安装方不需要 EarLink 源码或 Git 凭据。先从可信发行方取得本版的**便携设备镜像**（不是未带管理循环的旧工作镜像）、归档校验值和完整镜像 ID，另行核对后用 `docker image load -i /private/portable-devices.tar` 导入本机。下列参数放在检出目录之外的私有站点环境文件中，示例地址和 ID 必须替换。新装选独立项目和空闲端口；已有项目正常停止并备份后，保留原项目名、端口和全部卷。

```dotenv
COMPOSE_PROJECT_NAME=ear-private
EAR_PORT=18186
EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN=https://ear.example.test
EAR_PORTABLE_DEVICE_IMAGE=sha256:<核验过的完整本地镜像ID>
```

在仓库根使用同一环境文件，不要让同名 shell 变量覆盖站点值。站点文件中不要设置 `COMPOSE_FILE`；默认发现会在[基础配置](../../compose.yaml)之上自动加载 [compose.override.yaml](../../compose.override.yaml)，它是[原设备覆盖文件](../../compose.devices.yaml)的相对符号链接。请使用完整的 Linux 检出并保留该链接。

```sh
unset COMPOSE_FILE
ear_compose() { docker compose --env-file /private/ear/site.env "$@"; }
ear_compose config --services  # 检查 bootstrap、jail、core、devices 四项
ear_compose up --build -d --wait
ear_compose ps -a
```

已有脚本的 `-f compose.yaml -f compose.devices.yaml` 仍等价。显式 `-f` 或 `COMPOSE_FILE` 不会再自动加载默认覆盖。需要自定义额外覆盖时先明确列出这两个文件，再追加站点文件；不要把两个设备别名都列入同一个命令。

`devices` 不拉取远端镜像。`bootstrap` 无网络，先按原流程安装或核验，再准备子目录。`core` 可独立启动；健康后 `devices` 的管理循环才启动。**容器运行不代表已开放配对**：新装默认停用，管理员通过已配置的 HTTPS 域名进入「设置 → 多端同步」，启用后等宿主回执，再重新读取设置并检查连接。普通账号完成初始化后在「我的设备」生成邀请。不要在日志、截图或命令行中暴露邀请、凭据或个人资料。

- `devices` 采用独立桥接网络，不发布主机端口，不挂载 Docker 套接字。桥接不等于出站白名单。HTTPS 仅用于网页和邀请兑换，不能代替 EarLink 传输路径；根据站点条件另行批准可达的直连或中继。具体见[设备交换协议与网络条件](../../docs/modules/device-exchange.md)。
- 容器以 UID 10001 运行，只读挂载 `data/identity`、`data/devices/control`，只写入 `data/devices` 下的 `rpc`、`state`、`materials`。不挂载管理员交接、个人数据库、账号服务卷或宿主目录。模块停用或重启不删除密钥、信任关系和已收材料；停写备份时按敏感数据保护整个卷组。
- 切换组合前先用原版本和原文件组合正常停写并备份。设备版切回三容器时，先在网页停用并核对宿主回执，再用原设备版命令 `ear_compose down` 移除该项目的容器，**不要加 `-v`**。保留项目名、端口和卷，在所有后续命令显式使用 `docker compose --env-file /private/ear/site.env -f compose.yaml …`。只改文件列表可能留下旧容器。三容器站点要加入设备时，也要先按原组合停机备份，再使用上面的默认入口；曾启用过的站点会沿用保存的设备配置。
- 若 Web 正常但模块不可用，先核对 HTTPS 来源、镜像 ID 与版本、管理循环状态及模块回执。不要删卷或重置配对。收到材料回执不表示转写或提取已完成。

## 维护者构建和复验

仅在可信、获授权的本地构建机上操作。使用干净的同版检出、Python 3.12、Buildx 和本地 Unix Docker 端点。SDK 检出和私有临时目录都应在仓库外。构建器复用[既有导出器](../fresh-host/build_device_image.py)及[受权镜像配方](../Dockerfile.device-exchange)，校验锁定的 Git 子树、对象和归档摘要，使用 BuildKit secret 而非构建参数传递临时归档。成品含运行 SDK，仅限获准范围内交付，保护本地构建缓存；不要公开镜像或推送私有源码。

```sh
umask 077
export TMPDIR=$(mktemp -d /var/tmp/ear-devices.XXXXXXXX)
export DOCKER_HOST=unix:///var/run/docker.sock
python3.12 -IB deploy/portable/compose_devices.py \
  --docker-host "$DOCKER_HOST" --earlink-checkout /private/authorized/EarLink \
  --iidfile "$TMPDIR/device.id"
export EAR_PORTABLE_DEVICE_IMAGE=$(cat "$TMPDIR/device.id")
EAR_RUN_PORTABLE_COMPOSE_DEVICES=1 uv run --locked pytest -q tests/test_portable_compose_devices.py
```

[专属测试](../../tests/test_portable_compose_devices.py)默认只验配置、受限构建参数和初始化。可用 `EAR_COMPOSE_BIN=/absolute/path/to/docker-compose` 指定独立 Compose 二进制，运行不启动容器的配置解析测试；没有 CLI 时该项跳过。显式启用后使用随机项目、回环端口和独立卷，将设备网络额外设为内部网络，验证非 root 挂载、管理回执、真实私有 RPC、核心进程停止与恢复、模块停用，并清理测试项目。不访问外部中继、不配对真机，不证明公网、移动端或完整材料链路已通过。

要同时验证材料交接，在运行专属测试前另设 `EAR_PORTABLE_DEVICE_CLIENT_PYTHON` 为含锁定 SDK 的测试解释器绝对路径，`EAR_PORTABLE_CHROME` 为 Chromium 可执行文件绝对路径，主机需有 Node 和访问本机 Docker 内部网桥的能力。测试从本次临时内部网络读取私有地址，只向该容器配对，通过真实网页建号、初始化、邀请、撤销，并由 SDK 客户端验证合成音频和 Context 的持久回执与重放。设备容器绑定动态端口，重启恢复由上述控制测试独立覆盖，不验证换端口后的手机重连。
