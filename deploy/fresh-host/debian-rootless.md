---
audience: human
doc-type: guide
---

# 新独立 Debian 主机：rootless Docker 前置检查与用户服务

[doctor / bootstrap](debian_rootless.py) 专用于**新建、专用、Debian 13 (trixie) amd64 + systemd/cgroup v2** 主机。不升级或接管已有 Docker、containerd、VM 或其它用户的实例。`requirements` 只查询，另用一个随即退出的私有 namespace 核对映射；`doctor` 仅核对本工具的 user unit 和本地 rootless socket，不 pull/build/create/start。只有明确执行 `bootstrap` 才创建并启用**一个本用户的 daemon**，不同时安装 Ear、修改 root nftables 或开启 mapped worker。

**先确认版本缺口。** 不能把“系统有 docker 命令”当就绪证明。[Debian trixie 的 docker.io](https://packages.debian.org/trixie/docker.io) 发布页列出的 26.1.5 不具备完整 fresh 动态账号网络接口；[当前后端](../account-runtime/provision_local.py)显式创建 `--ipv4=true`、`--ipv6=false` 的 bridge 并要求 `EnableIPv4=true` 回读。较老 CLI/daemon 缺字段时必须停止，不猜默认值。`apt install docker.io` 还会带来[系统级 Docker unit 和 socket](https://packages.debian.org/trixie/amd64/docker.io/filelist)。本流程**不执行**这条命令，亦不添加 docker 用户组、不安装 system containerd unit。不要在现有机器停/禁/移除这些服务来通过检查。

## 1. 准备可信的空基础机

由系统管理员在**新的基础镜像构建阶段**使用受支持的、已认证的 Debian trixie/main 与对应 security 源、`debian-archive-keyring`、有效的 Release 签名和有效期；生产构建保留 exact package/version/architecture/SHA-256 锁。无需在运行中编辑 apt 配置。示例包清单（不含 Docker daemon 或 containerd）：

```sh
apt-get update
apt-get --no-install-recommends install uidmap rootlesskit slirp4netns dbus-user-session \
  iptables nftables iproute2 util-linux acl ca-certificates python3 sudo
```

基础机必须已有唯一的宿主 `1000:1000` 普通专用账号、可信 home 与真正的 systemd user session。UID/GID 的映射来源必须是本地 files，两份 subordinate 分配都**恰为** `100000:65536`，其它用户不重叠，宿主本地账号/组也不能使用该范围。管理员须已给该用户启用 linger（新机授权后可 `loginctl enable-linger <专用用户名>`），并向 `user@1000.service` 实际委托 `cpu memory pids` 控制器；缺任一项时本工具不会修改 subuid、subgid、NSS、sysctl、cgroup 全局配置、登录策略或防火墙。若平台模板不能保证这些前提，先改**新的主机镜像**而不是修补现有多用途服务器。`requirements` 会用真实的 uidmap helper 建立临时 user/net/mount/PID namespace，核对 0→1000 与 1→100000 的两张表。

## 2. 提供已审核的引擎二进制（不安装系统 daemon）

系统工具来自 Debian 官方签名包。对较新的 docker CLI/engine、rootless launcher、containerd/runc，采用**另行获批且兼容 Debian 13 的签名 deb 包集**。若只准用发行版当前稳定套件而其中没有兼容版本，此步骤是明确阻塞，不从 sid 混装，不加第三方 key，不用 curl|sh 或通用安装脚本。上游 Docker 的 Debian 签名源不是 Debian 官方源；只有管理员已单独信任其专用 signed-by key 和版本时才可采用。不得使用未核对来源的本地 Docker 二进制或从运行机自报的哈希作为独立授权。

在可信的离线镜像构建/审阅环境中，用已审核 APT 仓库下载**确切版本**的 deb 而不是运行 dpkg -i；例如对已配置的、获批的 Docker 上游签名源，版本值来自独立锁，按源实际的完整带 epoch 版本填入：

```sh
set -eu
: "${CE_VERSION:?}" "${CLI_VERSION:?}" "${EXTRAS_VERSION:?}" "${CONTAINERD_VERSION:?}"
work=$(mktemp -d); mkdir "$work/debs" "$work/unpacked"
(cd "$work/debs" && apt-get download "docker-ce:amd64=$CE_VERSION" \
  "docker-ce-cli:amd64=$CLI_VERSION" "docker-ce-rootless-extras:amd64=$EXTRAS_VERSION" \
  "containerd.io:amd64=$CONTAINERD_VERSION" && sha256sum -c "${APPROVED_DEB_LOCK:?}")
for deb in "$work"/debs/*.deb; do dpkg-deb -x "$deb" "$work/unpacked" || exit 1; done
python3 -I deploy/fresh-host/debian_rootless.py stage-engine "$work/unpacked" "$work/bin"
```

上面应在 `set -e` 的新构建 shell 执行；锁为独立审核的**完整** deb 文件名/哈希清单（绝对路径），只使用刚建的空下载目录。若某个已认证包布局不同、文件不全、系统库/rootlesskit 不兼容，必须拒绝此套件，不能用不明同名文件补齐。`stage-engine` 只从明确的二进制目录复制八个常规文件到**新目录**，不运行包脚本、daemon 或模型。管理员验证该 staging 对应的独立 `engine-digest`，将审核后的它部署到**新镜像**的固定 `/opt/ear-rootless/bin`，不要从用户可改的目录朝现有机器 root 安装，同样不覆盖已部署引擎。

```sh
set -eu
# 镜像构建的 root 阶段；/root/reviewed/bin 是已收件且不可被部署用户写的副本。
: "${REVIEWED_ENGINE_SHA256:?}"
test "$(python3 -I deploy/fresh-host/debian_rootless.py engine-digest /root/reviewed/bin)" = "$REVIEWED_ENGINE_SHA256"
mkdir -m 0755 /opt/ear-rootless && mkdir -m 0755 /opt/ear-rootless/bin
install -o root -g root -m 0755 /root/reviewed/bin/* /opt/ear-rootless/bin/
test "$(python3 -I deploy/fresh-host/debian_rootless.py engine-digest /opt/ear-rootless/bin)" = "$REVIEWED_ENGINE_SHA256"
```

单一摘要绑定角色名和全部八个文件的 SHA-256；它不是供应商签名，也不替代依赖/漏洞审阅。摘要从独立获批包锁和镜像构建发布，不能直接在待验证主机上“计算然后自动接受”。可执行路径及其所有祖先须 root 所有、无组/其它写入；daemon 的其余系统依赖由上述签名的基础镜像提供。

## 3. 在新主机以专用普通用户执行

```sh
set -e
python3 -I deploy/fresh-host/debian_rootless.py requirements
python3 -I deploy/fresh-host/debian_rootless.py bootstrap \
  --engine-sha256 "$REVIEWED_ENGINE_SHA256" --confirm-host "${APPROVED_DEDICATED_HOSTNAME:?}"
python3 -I deploy/fresh-host/debian_rootless.py doctor --engine-sha256 "$REVIEWED_ENGINE_SHA256"
```

没有手工 unit/JSON 编辑。bootstrap 只在无冲突时创建 `~/.local/share/ear-rootless/` 和 `~/.config/systemd/user/ear-rootless-docker.service`，复核 systemd 实际加载的 fragment 和 drop-in 后 `systemctl --user enable --now`。每次启动先用 `ExecStartPre` 核对本次审核锁定的八个引擎文件的 SHA-256，字节漂移则不启动。已有 system Docker/containerd 定义、其它用户 Docker 定义、相关 socket、私有状态或默认 Docker 数据目录均不接管。中断可能留下部分私有状态（包括已启用或运行的**这个**专用服务）：后续只尝试 doctor/人工核对，不自动删除、停止、覆盖或重新初始化。环境清空，daemon 只指定 `unix:///run/user/1000/docker.sock`，独立 data-root、exec-root，RootlessKit 在自己的网络 namespace 工作；不发布 TCP Docker API。

health check 通过固定客户端和私有 socket，核验 socket 权限/身份、daemon 主机名、`name=rootless`、systemd/cgroup v2、受限资源支持、专用 data-root、API 版本以及真实默认 bridge IPv4 回读。会拒绝身份漂移和被 drop-in 改写的 unit。后续 Ear 安装显式传入 `--docker /opt/ear-rootless/bin/docker --docker-socket /run/user/1000/docker.sock`。专用工具集**不含 buildx 插件**。默认从源码构建 API 另需独立批准、版本兼容的 BuildKit/buildx，doctor 通过不代表能构建；已导入同源码版本、独立核验的本地不可变 API 镜像时，可为 Ear 安装器传 `--api-image sha256:<完整实际镜像 ID>` 走离线路径，无需 buildx。不要退回 rootful Docker 或自动安装插件。doctor 不验收实际容器创建、数据迁移、API 端口切换、nft 策略或 GPU；不同 Debian 版本、非标准 UID/range、已有 rootless context、其它发行版及 Docker Desktop 均不在此 bootstrap 支持范围。
