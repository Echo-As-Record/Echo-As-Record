---
audience: human
doc-type: proposal
status: proposed
based-on: 负责人确认的双发行目标；C32 账号生命周期、多用户物理隔离与现有 fresh-host 实现
---

# 两种发行方式，同一套账号功能

**候选版已能在网页开通个人空间，尚不适合正式发布。** 两种方式择一使用，不共用状态，不接管 [fresh-host](../../deploy/fresh-host/README.md)。

| | [Docker Compose](../../deploy/portable/compose/README.md) | [Linux 原生包](../../deploy/portable/native/README.md) |
|---|---|---|
| 首次启动 | 备好授权设备镜像和 HTTPS 来源后运行 `docker compose up`，无设备版用 `docker compose -f compose.yaml up` | 解压完整候选包，非 root 运行 `./ear start`（后台）或 `./ear run`（前台），启动时不下载依赖 |
| 账号进程隔离 | 单独的无网络监督容器，独立 UID/GID 和文件树；要求 Landlock ABI ≥ 6 | 包内 Bubblewrap、非特权用户命名空间、独立挂载和网络命名空间 |
| 持久化 | 保留同一项目的 `state`、`pool` 和 `link` 卷 | 保留同一用户的 XDG 配置、数据和交接目录 |

## 用户操作与就绪条件

1. 按所选指南取出首次 `owner` 凭据，打开 `http://127.0.0.1:18186/`。管理员在「设置 → 账号管理」创建普通账号，将只显示一次的新令牌私下交给本人。
2. 普通用户用本人令牌登录，在「设置 → 账号」点「初始化个人数据环境」。看到「正在初始化」说明已申请；可点「重新检查状态」，不需要管理员为每户运行命令。
3. [开通服务](../../deploy/portable/runtime.py)按认证主体和持久计划创建独立的 PostgreSQL 库与角色、文件区、JetStream 服务和凭据。核对 Storage 身份、Gateway、消息流和订阅后才发布绑定。看到「个人数据环境已就绪」后，可以修改本人的模块设置。**这不表示录音任务、模型调用、GPU 或推理已启用。** 默认不批准任何上游模型地址。

## 设备交换的安装与启用

新装默认包含 EarLink，默认不启用。[原生设备包](../../deploy/portable/native/README.md#可选多端同步)和 [Compose 默认覆盖](../../deploy/portable/compose-devices.md)共用[宿主租约](../../deploy/portable/devices.py)和[模块运行入口](../../modules/core/device_exchange/src/ear_device_exchange/runtime.py)。安装与允许网络、管理员启用、当前进程就绪、账号设备配对、材料持久回执是五项独立检查。每次核心启动更换 RPC 凭据，单独加锁的配置文件代表本次核心运行；监督进程失去租约便停止设备工作进程。设备进程只读账号目录和控制指令，回执分目录保存；停用不清除配对或历史。账号隔离工作进程保持无网络。

使用[设备交换协议](../modules/device-exchange.md)，不接管旧配对或销户。设备收件本身不会启动录音处理。公开 CI 不需要私有 SDK；[真实设备链路驱动](../../deploy/portable/accept_devices.py)需要另行在受权环境用合成客户端运行，不能以接口测试代替真机和公网验收。

## 模块安装与运行授权

**先区分安装、授权和执行。** 非编辑安装 `ear-api` 只含核心、SDK 和共享数据契约；`ear-api[stock]` 另装[官方视图包](../../modules/core/stock_web/pyproject.toml)、录音、时序投影与设备收件适配器。设备私有 SDK 只在独立设备运行环境。开发检出仍直接读取源码资源，不能用它证明基础发行独立。原生 `--core-only --without-earlink` 和 Compose 单独选择基础文件并指定构建参数 `EAR_MODULES=core` 才是最小发行验收对象。已部署账号需停机、备份后切换同一后端的发行包；升级期间保持原身份、目录、属主、扩展属性及卷。首次后装只在恢复阶段初始化授权过的空资源，不在网页请求中修复或补建旧库。

1. **安装普通扩展。** 以下路径相对实例私有 `data` 目录（原生为 XDG 数据根下 `ear-portable/data`，Compose 为 `/state/data`）。停机后把已审阅的同源应用放在 `extensions/r1/<模块 ID>/`，包含 `manifest.json` 和声明的资产。目录为运行用户所有、`0700`，文件为 `0600`，不用链接。独立写 `module-installations.json`：`{"version":1,"release":"r1","grants":["sample_extension"]}`。启动时冻结版本和资产，不从清单执行 Python。管理员允许后，用户仍须在自己的应用管理中启用。升级使用另一个完整版本目录并切换 `release`；卸载用不含该模块的新目录，撤销对应授权。重启生效，保留旧结果和偏好，不再提供已卸载资产。不要把未经审核的 JavaScript 当作沙箱插件。
2. **受信运行入口。** 仅发行者锁定的 Python 包可以提供 `ear.builtin.v1`，由[宿主](../../deploy/portable/modules.py)绑定[单次调用上下文](../../modules/core/framework/sdk/src/ear_module_sdk/lifecycle.py)。入口本身不授予发布权限。工作模块提供 `run`，按需提供 `validate`、`activate`、`receive`；同步服务也可只提供服务处理入口；任务内部实现、模型、计算设备和执行方式由模块管理。专用发布身份由部署策略绑定而非从清单或用户表单取得。主机在准入前复核账号、开关、两级修订和停止状态；在途操作受排空租约保护。不再提供旧 Worker SDK、旧私有路由或旧配置键。受管扩展和预览客户端使用模块任务接口 `/v1/module-tasks/`，必须与 API 同步升级；便携发行的内置模块不依赖该接口。
3. **自足录音发行。** 原生 `--recording-runtime cpu` 或容器 `--build-arg EAR_RECORDING_RUNTIME=cpu` 将[完整运行环境](../../modules/preprocessing/recording/README.md#自足录音发行包)及新收件授权一并打入发行包，另有 `cuda` 选项。无需单独配置服务、下载模型或手写执行授权。无授权的精简包仍只收件；显式站点策略优先于发行默认值，包括拒绝全部的空名单。
4. **独立提供的执行环境（非自足包）。** 仅在部署者已经提供可信、离线隔离的识别和解码环境时，停机写入 `module-runtime.json`，`0600`，由服务所有者独占。下例只说明格式，路径和版本应由模块交付者提供，不能复制到未验证的主机。Compose 需要单独只读挂载可信启动器及必要的 Unix 套接字，路径为容器内路径。不要挂载宿主根目录、账号目录或容器引擎。账号模型调用仍默认禁用。

```json
{
  "version": 2,
  "modules": {
    "recording_upload": {
      "services": {"storage.recording_publish": 1, "material.recording_audio": 1},
      "accept_new": true,
      "materials": true,
      "options": {
        "offline_isolated": true,
        "adapter_version": "ear-native/0.1.0+verified-profile",
        "launcher_argv": ["/opt/offline/recognize", "--ear-task-settings"],
        "ffmpeg_path": "/opt/offline/ffmpeg",
        "ffprobe_path": "/opt/offline/ffprobe",
        "offline_sockets": {"decode":"/run/offline/decode.sock", "recognize":"/run/offline/recognize.sock"}
      }
    }
  }
}
```

`accept_new` 为显式的新任务授权。`materials` 缺省关闭，仅处理网页入口；设为真要求设备交换已部署并配置 HTTPS 来源，找不到来源不会回落到其他账号。首次授权且账号启用后，模块分别记录录音队列、设备材料库当前接收序号；后接入设备时单独设置第二个切点。以切点完成后**新收到**的材料做验证，不按采集时钟回填。重复启动不移动切点，暂停不是清空队列。切点和库身份使用 Linux `user.*` 扩展属性和 inode；文件复制式恢复可能需要人工核验，不删除标记来绕过检查。见[运行与模型边界](../../modules/preprocessing/recording/ai-docs/recording-preprocess.md#managed-single-pass)。

### 录音 → 提取 → 应用

完整录音包冻结 `recording_upload` 的专用发布能力和 `activity` 的 `storage.transcript_extraction@1`、`model.generate@1`。两者分别由用户启用。录音照常发布五类原生记录；提取只读所选区间完整的、具有获准录音版本的转写，并记录证据和规则的版本。发行授权的 `recording_profile` 是获准的来源版本，不是要求录音在线。站点 v2 运行授权是**完整替换**，可用只含 `activity` 的配置对已存转写工作。v1 站点文件仍只授权原录音路径，不给 v1 中以往无效的条目赋予新权限，不自动回扫历史。

1. 不用模型时无需配置。管理员在「设置 → 模型访问策略」保存站点允许的精确 HTTPS 基址，或显式允许用户自选公网 HTTPS 服务。策略在运行中生效，无需重启；旧空清单不会因升级而开放。每个用户在网页「个人模型网关」配置**自己的**目的地、模型和凭据，保存不会发起模型调用。策略选项与网络边界见[模型网关配置](../../modules/core/llm_gateway/README.md#portable默认无外发)。
2. 启用活动提取，显式同意模型调用并保存匹配的 UTC 区间（最长连续 24 小时，整天可一次提交），在该模块自己的设置中复核区间并确认「按已保存区间提取」，同一请求只提交一次。区间不是周期性计划，收件不代表成功；未经确认的超时任务不要换请求 ID 再发。转写不足或缺少授权不会回落读取原始音频、声纹或另一账号的数据。
3. 在「活动与笔记」浏览已保存的活动与产物；「时序记录」读已授权记录；「原始材料」只读本账号已有的材料回执元数据。读取这些页面既不触发提取，也不需要用户再给大模型外发授权。

只读投影默认采用经过审阅的三个应用的权限上限。需要替换时，在实例私有数据目录设置 `application-grants.json`，例如 `{"version":1,"applications":{"activity_notes":{"query.activity":1,"query.artifact":1,"query.coverage":1}}}`。这是完整替换，不是叠加；空 `applications` 禁止全部应用专属查询，但不撤销独立授权的核心 API。

参见[模块接入契约](../modules/third-party-module.md#版本化服务绑定谁提供谁使用谁授权)及[活动提取](../../modules/applications/activity_notes/activity/README.md)。

## 发行与站点配置分离

发行默认提供回环 HTTP 接口、认证和来源校验，不管理站点域名、DNS、证书签发续期、反向代理、宿主机服务或备份计划。将实际值和启动配置放在检出及发行目录之外；升级只替换程序，保留私有配置及原实例数据。不要把站点配置、凭据或代理路由放进构建上下文。

[原生管理命令](../../deploy/portable/native/README.md#状态重启与诊断)共用一份可选的[私有 TOML](../../deploy/portable/native/README.md#仓库外的站点配置)，不依赖宿主服务管理器。后台启动以本机 Web 探针、数据库与开通监督线程检查为准，不替代个人环境就绪判定。

两种发行均可通过 `EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN` 允许**一个** HTTPS 来源。填写规范小写域名，例如 `https://ear.example.test` 或 `https://ear.example.test:20001`，不带路径、尾斜线、通配符或用户信息。非标准端口为不带前导零的 1–65535，默认端口 443 必须省略。无效值拒绝启动。来源不写入账号绑定。Compose 变更后重建服务，映射仍仅回环；原生包还可[直接监听 HTTPS 或重载 Web](../../deploy/portable/native/README.md#自定义-web-入口)，直连时不接受内部回环 Host。

使用反代时，由站点代理终止 TLS，仅接受指定域名，其他 Host 拒绝；向回环上游传递匹配的原始 Host、浏览器 Origin 和认证头，不要替客户端补写 Origin。服务不从 `Forwarded` 或 `X-Forwarded-*` 推断信任。外部写请求必须有同源 Origin，访问仍需原凭据。保护上游端口，避免在代理日志中记录凭据或正文。设置来源并不创建 DNS、签发证书或开放监听。分开验收回环登录和实际 HTTPS 登录，不把模拟代理头测试当作真实域名验收。

## 状态兼容与限制

[启动引导](../../modules/core/api/src/ear_api/portable_bootstrap.py)仍保存仅含账号目录的基线配置。[运行时激活](../../deploy/portable/control.py)核对原实例标记后，在原数据目录内增设运行时回执和个人资源，不改写原配置或重新签发账号。这个自动扩展路径针对同种便携发行的旧账号目录；[原生旧版登录与开通](../../tests/test_portable_directory_upgrade.py)已用两个实际归档验证；[Compose 验收](../../tests/test_portable_compose.py)可用 `EAR_PORTABLE_LEGACY_COMPOSE` 指定可信旧检出的 Compose 文件，在空项目中验证旧卷升级。不要手改 `account_directory_only`、混用两种后端或用空目录覆盖失败现场。

正常重启要核对已开通账号的原绑定。Compose 更新账号服务程序时先核验旧树，保留旧程序和未完成切换的目标摘要，恢复时只完成同一目标。此路径不转换数据库格式。不要通过删回执或换卷规避校验。

## 本地验收与发布门槛

在 `86bb716` 的原生包和 Compose 项目中，[共用验收](../../tests/portable_browser_acceptance.py)已在本地用 Chromium 完成管理员建号、两名普通用户分别登录和初始化，并验证应用开关互不继承。另用各自凭据通过 HTTP 写入合成反馈：同一请求重放返回同一 ID；本人能查询状态，交叉查询均为 `404`。原生重启或同镜像 Compose 重建后再次核对读取和拒绝。反馈状态为 `pending`，证明持久收件，不证明规则已执行。

[离线验收](../../deploy/portable/native/accept_guest.sh)使用仅有回环网络的 Debian 客体运行原生包和浏览器，再在只读发行目录、无系统 Python 的环境中独立验证首次启动、管理员认证与停止。KVM、Docker、Node.js 和 Chromium 用于验收，不是原生包启动依赖。两种发行均已从 `007615f` 的目录版验证原凭据登录和网页开通；[镜像升级演练](../../deploy/portable/compose-isolation/prove_upgrade.py)还覆盖程序切换中断后的恢复。

这些结果不代表目标 VM 已验收、CI 已通过或已发布。发布前还需覆盖更多升级组合、异常中断、资源不足、单户数据清除与备份恢复，并在声明支持的目标平台验证隔离和离线条件。
