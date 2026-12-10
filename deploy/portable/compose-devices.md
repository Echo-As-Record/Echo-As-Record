---
audience: human
doc-type: guide
based-on: 便携 Compose 可选覆盖、锁定的受权设备镜像和按户收件管理协议
---

# Docker Compose：可选设备交换模块

默认的[便携部署](compose/README.md)不需要 EarLink，也不启动设备容器。已具备外部 HTTPS 入口并批准设备网络出站时，才叠加[设备覆盖文件](../../compose.devices.yaml)。使用同一版本的代码和经核验的设备镜像；本方案不接管旧接收器、其他部署的配对关系或销户数据。

## 使用已交付镜像

安装方不需要 EarLink 源码或 Git 凭据。先从可信发行方取得本版的**便携设备镜像**（不是未带管理循环的旧工作镜像）、归档校验值和完整镜像 ID，另行核对后用 `docker image load -i /private/portable-devices.tar` 导入本机。下列参数放在检出目录之外的私有站点环境文件中，示例地址和 ID 必须替换。新装选独立项目和空闲端口；已有项目正常停止并备份后，保留原项目名、端口和全部卷。

```dotenv
COMPOSE_PROJECT_NAME=ear-private
EAR_PORT=18186
EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN=https://ear.example.test
EAR_PORTABLE_DEVICE_IMAGE=sha256:<核验过的完整本地镜像ID>
```

在仓库根使用同一环境文件和两个 Compose 文件；不要让同名 shell 变量覆盖站点值。

```sh
ear_compose() {
  docker compose --env-file /private/ear/site.env -f compose.yaml -f compose.devices.yaml "$@"
}
ear_compose config --quiet
ear_compose up --build -d --wait
ear_compose ps -a
```

`devices` 不拉取远端镜像。`bootstrap` 无网络，先按原流程安装或核验，再准备子目录。`core` 可独立启动；健康后 `devices` 的管理循环才启动。**容器运行不代表已开放配对**：新装默认停用，管理员通过已配置的 HTTPS 域名进入「设置 → 多端同步」，启用后等宿主回执，再重新读取设置并检查连接。普通账号完成初始化后在「我的设备」生成邀请。不要在日志、截图或命令行中暴露邀请、凭据或个人资料。

- `devices` 采用独立桥接网络，不发布主机端口，不挂载 Docker 套接字。桥接不等于出站白名单。HTTPS 仅用于网页和邀请兑换，不能代替 EarLink 传输路径；根据站点条件另行批准可达的直连或中继。具体见[设备交换协议与网络条件](../../docs/modules/device-exchange.md)。
- 容器以 UID 10001 运行，只读挂载 `data/identity`、`data/devices/control`，只写入 `data/devices` 下的 `rpc`、`state`、`materials`。不挂载管理员交接、个人数据库、账号服务卷或宿主目录。模块停用或重启不删除密钥、信任关系和已收材料；停写备份时按敏感数据保护整个卷组。
- 停用时先在网页核对模块停止。移除覆盖前用 `ear_compose down` 正常停止并移除该项目的容器，**不要加 `-v`**。然后按原项目名、端口和卷使用基础部署。只省略第二个 `-f` 可能留下旧容器。以后再次叠加会沿用保存的配置。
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

[专属测试](../../tests/test_portable_compose_devices.py)默认只验配置、受限构建和初始化。显式启用后使用随机项目、回环端口和独立卷，将设备网络额外设为内部网络，验证非 root 挂载、管理回执、真实私有 RPC、核心进程停止与恢复、模块停用，并清理测试项目。不访问外部中继、不配对真机，不证明公网、移动端或完整材料链路已通过。

要同时验证材料交接，在运行专属测试前另设 `EAR_PORTABLE_DEVICE_CLIENT_PYTHON` 为含锁定 SDK 的测试解释器绝对路径，`EAR_PORTABLE_CHROME` 为 Chromium 可执行文件绝对路径，主机需有 Node 和访问本机 Docker 内部网桥的能力。测试从本次临时内部网络读取私有地址，只向该容器配对，通过真实网页建号、初始化、邀请、撤销，并由 SDK 客户端验证合成音频和 Context 的持久回执与重放。设备容器绑定动态端口，重启恢复由上述控制测试独立覆盖，不验证换端口后的手机重连。
