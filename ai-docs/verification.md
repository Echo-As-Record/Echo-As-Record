---
audience: ai
doc-type: guide
based-on: 已采纳 MVP 工作分解、README 提交前规范与服务端重构 10f8d0d 的 CI、隔离部署说明；增加 C31、多用户正式入口与账号设置的分层验收，不继承旧任务状态或授权
---

# 验证与验收指南

验收目标来自[工作分解](../docs/design/work-breakdown-v1.2.md)，能力清单见[当前实现](status.md)。测试报告或 PR 记录对应提交、命令、开关、日期、结果和限制。结论依据该次完整运行。

## 提交前检查

运行[根 README 的检查项](../README.md#本地开发与验证)，文档变更再用 `uv run python tools/check_docs.py --base origin/dev` 查看人工复核清单。另行核对标题锚点、外链和命令；业务变更走对应审核。

[CI](../.github/workflows/ci.yml) 另跑 Node Web 与导出器测试，并在临时容器中打开集成门控。门控为 `EAR_RUN_POSTGRES_TESTS`、`EAR_RUN_NATS_TESTS`、`EAR_RUN_BACKUP_TESTS`、`EAR_RUN_API_GATEWAY_DEPLOY_TESTS`。镜像标签和命令以 CI 为准；本机没打开开关，或仅通过合成测试时如实说明。测试夹具用专用临时数据库和总线。首次隔离环境看[部署指南](../modules/core/storage/ai-docs/deployment.md)。

### CI 全量 pytest 分片

计划 job 仍按根目录的默认 pytest 配置收集全部用例。[分片工具](../tools/ci_pytest_shard.py)按耗时分配用例，执行 job 重新收集并核对清单，仅运行所属分片，不按 PR 的文件路径跳过测试。通常同文件放在一片；重文件可按用例拆分，分片内保留原顺序。所有分片用独立 runner 和隔离夹具，统一开启上述四个 CI 集成门控；`check` 仍是分支规则要求的检查，只有计划、全部分片和静态检查成功才通过。

[耗时权重](../tools/ci_pytest_weights.json)只影响分配，不决定覆盖。排查长尾时查看每片 `--durations` 日志和 JUnit 工件；优先用成功完整运行的持续时间调权重。比较优化前后时，同时报告 workflow 从创建到 `check` 完成的墙钟时间、pytest 各分片从最早开始到最晚结束的墙钟时间，以及最长分片和用例状态；不要把并行用例的耗时相加当作 PR 等待时间。

### M0-02：模块边界与制品归属

在根目录的完整开发环境运行。以下检查随默认 pytest 分片执行，不需要安装私有 SDK、模型或启动服务：

```sh
uv run pytest -q tests/test_architecture_boundaries.py tests/test_portable_split_architecture.py \
  tests/test_portable_optional_accounts.py modules/core/api/tests/test_application_queries.py
```

- [依赖边界](../tests/test_architecture_boundaries.py)：按 uv 工作区成员的 `src` 目录识别导入根，检查框架、公共契约与其他业务单元指向业务实现的静态绝对导入（含局部导入和类型检查）。同一个业务目录下的子工具归同一单元；录音、位置的独立契约和录音接口不是处理器实现。另查 Portable 中非验收、非测试 Python 文件的同类导入。静态检查不覆盖动态加载、脚本字符串、未登记目录、前端及进程间通信。
- 对照的是「源文件 → 目标模块」和「声明包、必装或具体 extra → 目标发行包」，不是总数。现有例外限于上传状态投影、运维分派、兼容收件与 API 发行组合。删除或迁出旧边时同步删除对应例外；新边先核对能否改用已有契约或宿主注入，确需保留时在 PR 写明所属方、适用范围与退出条件，不重生成整份基线。测试例外不是运行授权。
- 对照本仓库清单、`ear.builtin.v1` 入口、官方查询上限和实际 `.earmod`。这些集合职责不同：位置页面无该入口；设备、活动内部工具不是独立应用。工作区入口与安装元数据不一致时先核对 `uv sync --locked`。另测[旧执行授权](../tests/test_portable_optional_accounts.py)不能触发新 worker 的提供者查找，[回执入口](../modules/core/api/tests/test_application_queries.py)拒绝外部冒名或其他辅助模块借用。
- [分离组合](../tests/test_portable_split_architecture.py)：时序记录、活动与笔记、录音三项开关共八种，检查源码与暂存 sdist 的打包结果、保留与移出资源不重叠且按字节还原完整集合。模拟依赖安装与录音 wheel 文件树，实际调用构建钩子、应用制包和处理器分离函数。另向宿主、账号及两棵设备树注入活动子工具残留，验证拒绝而非静默清理。
- [Portable CI](../.github/workflows/portable.yml) 的普通原生任务先在独立环境预热公开依赖，再用同一 uv 缓存[往返安装真实应用 wheel](../tests/test_restricted_reader_build.py)。修改制品输入或构建入口时同步检查工作流路径过滤。此项不替代下文的真实发行、受限实例、设备及推理验收；缺归档跳过不能算通过。

### M1-04：停机交接与回收

```sh
uv run pytest -q tests/test_portable_shutdown.py tests/test_restricted_shutdown.py \
  tests/test_restricted_supervision.py tests/test_portable_native_network.py \
  tests/test_portable_optional_accounts.py
```

- [受控停机测试](../tests/test_portable_shutdown.py)使用两个合成账号、真实监督和调度线程、临时 Unix 监听端点。策略和外部服务用替身。分别在策略读取、账号枚举、任务执行和关闭中暂停，检查整机停机不再准入、仅重载 Web 不误停、任务返回前资源未释放、结果不明不重放，以及关闭一户出错仍尝试关闭另一户。替换后的文件不属于原监听者。
- [账号监督](../deploy/portable/control.py)在 Web 运行循环退出、开始等待监督线程后，每 5 秒采样，仍在等待时每个阶段最多报告一次 `shutdown waiting`。`account-monitor` 是账号检查或开通尚未返回，`module-drain` 是等待模块线程，`account-close` 是关闭账号后端。`elapsed_ms` 从开始等待监督线程算起，不是单阶段时长。短阶段可能不出现；无日志不等于成功。此处不涵盖 Web 自身等待、后续数据库退出或外层进程回收。
- [受限入口](../deploy/portable/native/restricted.py)对每个已启动的直接子进程输出一条 `restricted shutdown`。`role` 依次为 `app`、`device`、`media`、`lanes`（可选项可能缺席），`elapsed_ms` 是该角色本次回收耗时。`stage=poll` 表示检查时已经退出或检查失败，`drain` 表示请求退出并等待，`force` 表示宽限期耗尽。`code` 为子进程返回码、负信号编号或 `unknown`，不是前台启动器的退出码。
- `reason=clean` 表示本项正常。`early-exit` 是私有服务在轮到它之前已返回 0；`nonzero`、`signal`、`timeout`、`unconfirmed` 分别表示非零退出、信号终止、超时、无法确认。即使超时后取到 0 也不算成功。某项失败后仍看后续各项；不能以最后一条 `clean` 或没有日志代替[启动器退出结果](../deploy/portable/native/README.md#已有-docker-容器内运行独立构建选项)。
- [外层回归](../tests/test_restricted_shutdown.py)向真实回收栈注入四个非特权 Python 子进程，握手后分别验证应用正常返回、非零、信号和忽略停止请求。仅在超时用例缩短等待；另用替身验证原有 120 秒参数、提前退出、多项失败和日志不可写。不执行特权启动，不证明孙进程、真实服务、超长推理或跨镜像升级已验收；不得按日志自动清理端点或重放任务。运行真实制品测试另见下文。

### M1-05：受限实例跨版本演练

先运行 `uv run pytest -q tests/test_portable_native_startup.py tests/test_portable_native_lifecycle.py tests/test_portable_native_network.py tests/test_portable_shutdown.py tests/test_restricted_shutdown.py`。[启动期信号回归](../tests/test_portable_native_startup.py)用真实信号、临时账号目录和服务替身，在数据库进入、首户与末户恢复、Web 交接和清理期间请求停止；验证不继续开下一户、不确认就绪、真实失败仍传播、处理器恢复以及停止优先于重载。

[跨版本验收程序](../deploy/portable/native/accept_restricted_upgrade.py)只在一次性、断网、无既有状态的 Linux 测试容器中运行。按[命名实例](../deploy/portable/native/README.md#同一容器中的命名实例)分别从两个可信提交构建公开捆绑包：`--restricted --instance next:1 --without-earlink`，不选模型、独立制品或私有 SDK。首组基线为 #98 `d599451` → #108 `31bfd2b`，两版账号镜像必须不同。核对两个包的 SHA-256 与完整源码提交；不要使用生产备份、凭据或真实材料。

每个场景使用全新容器，沿用[受限测试镜像](../deploy/portable/native/Dockerfile.restricted-test)的 Debian 基线和 `ear-next` 身份。使用 `--rm --init --network=none --security-opt=no-new-privileges`，仅保留该发行要求的容器能力。不得挂载宿主状态、Docker 套接字或可写源码。把两份归档各去掉顶层目录，保留权限，按旧、新依次解压到容器内 `/opt/ear-next`、`/opt/candidate`。在根用户控制的 `/driver` 下放置已审核的验收程序，另复制候选包的 `python` 目录到该目录，确保验收进程不依赖待切换的程序目录。在容器内执行一次：

```sh
# OLD_SHA、NEW_SHA 是各自完整的 Git 提交 ID；每次选择一个 MODE。
EAR_DISPOSABLE_CONTAINER=yes timeout 700 /driver/python/bin/python3.12 -IBSu \
  /driver/accept_restricted_upgrade.py "$OLD_SHA" "$NEW_SHA" "$MODE"
```

| MODE | 检查和判定 |
|---|---|
| `upgrade` | 五个合成账号各写一条反馈。旧版开始接收 WAV 后请求停机，等监听关闭再传完请求体，要求返回 202。核对旧进程退出、私有端点、保留身份下的进程和 `pg_controldata` 后才换包。先占用 Web 端口验证拒绝，再启动候选版并同版重启。 |
| `partial` | 在上述场景中另占用第二户的 NATS 端口。要求启动失败、仅一户切换镜像、资源正常释放。解除冲突后重试**同一候选版**，不回写旧快照。 |
| `interrupt-old` / `interrupt-new` | 分别在旧版重启或新版首次恢复时，等首个 Storage 端点出现、Web 尚未监听，只向本次启动器发 SIGTERM。最多再观察 3 秒；若仍有进程或端点则验收返回 2，不切换、不重试、不按 UID 清理，直接销毁测试容器。启动器自身的退出码与验收码分开记录；非零不是通过。 |

用 #98 → #108 对照时，两种中断场景均应复现残留。复测修复时保持同一个 #98 包和验收程序，仅替换候选包及其对应提交：`interrupt-old` 仍应暴露旧版缺陷，不能算作通过；`interrupt-new` 必须正常退出、没有残留且数据库控制状态为 `shut down`。中断场景不在原容器里试图恢复。

成功切换及重启须保留集群身份、管理员交接、原账号凭据、偏好、授权和状态目录，五户镜像一致且不同于旧版。逐户验证反馈读取及 20 种跨户拒绝，核对新旧查询入口、排队录音与重复上传的同一回执。这里验证的是**在途收件**，不是在途推理；也不验证旧程序读取新版写入或自动回滚。故障复现与下一步见[路线图](../docs/proposals/incremental-refactor.md#m1-05)。

## 官方应用独立安装

[设计](../docs/design/module-lifecycle.md)与[安装流程](../deploy/portable/native/README.md#最小发行与模块安装)。按[客户端兼容基线](earmod-client-compatibility.md)分别核对协议和设备持久状态。默认测试使用合成数据，[隔离 API 历史测试](../tests/test_earmod_history.py)验证从独立 wheel 加载、旧网址和转写修订。真实发布包另验：

```sh
EAR_PORTABLE_CORE_ARCHIVE=/absolute/path/to/core.tar.gz \
EAR_PORTABLE_CHROME=/absolute/path/to/chrome-headless-shell \
uv run pytest -q tests/test_earmod_release.py tests/test_portable_module_releases.py
```

选取同一源码快照构建的普通 `--core-only --without-earlink` 包，在可创建用户命名空间的非 root Linux 上运行。[独立制品测试](../tests/test_earmod_release.py)检查无内置实现、浏览器双账号、反馈记录隔离、在运行时拒绝变更、停机安装与重装、实例及账号独立启停、视图及两条查询路径和程序树摘要。未提供归档时跳过，不能据此报告已验证发行。真机网络、生产升级和其他发行路径分别验收。

受限发行另运行[制包选择测试](../tests/test_restricted_reader_build.py)，本地已有完整 uv 缓存时设 `EAR_TEST_OFFLINE_WHEELS=1` 复核同一缓存中的捆绑、分离和再捆绑。使用同一源码构建 `--restricted --instance next:1 --without-earlink --separate-reader` 的完整发行和 `reader.earmod`。只在**全新、无网络、无既有实例数据的一次性 Docker 容器**内，按[命名实例要求](../deploy/portable/native/README.md#同一容器中的命名实例)保留身份和权限，将发行解包至 `/opt/ear-next`、制品复制为 root 所有的 `/reader.earmod`（0400）。把[受限应用验收](../deploy/portable/native/accept_restricted_reader.py)与[通用容器验收](../deploy/portable/native/accept_restricted.py)同放在容器根目录，只执行前者：

```sh
EAR_DISPOSABLE_CONTAINER=yes /opt/ear-next/python/bin/python3.12 -BSu /accept_restricted_reader.py
```

检查五账号恢复、运行中和非管理员命令拒绝、篡改拒绝、实例和账号两级开关、卸载重装、旧查询与应用查询、程序树摘要。监管线程失败须停止服务，只保留首个故障位置，不记录异常正文，见[脱敏回归](../tests/test_restricted_supervision.py)。私有设备 SDK、实际上传、ARM64 设备与 NPU 负载必须分开验证。

### 活动与笔记：读写分离

[独立活动回归](../tests/test_earmod_activity.py)每次用新解释器从同一个临时安装目录启动。对照未安装、停用、只读、部分和完整运行授权，核对有内容的旧/新查询、活动历史版本、笔记、普通重启时同请求幂等、重新启用与重装时旧确认失效。使用密封包中的 worker、合成模型与内存 Storage 验证同窗旧请求不被认领、两账号隔离和笔记写入。[制品测试](../tests/test_earmod_installation.py)另核对工作清单、入口、授权、版本和 wheel 完整性。

- 普通精简包：上面的 `EAR_PORTABLE_CORE_ARCHIVE` 验收对两个应用分别运行。带写入端时另构建普通 `--separate-activity --without-earlink` 完整包，用 `EAR_PORTABLE_ACTIVITY_ARCHIVE=/absolute/path/to/host.tar.gz uv run pytest -q tests/test_earmod_release.py::test_standalone_activity_in_real_account_lanes` 验证。子进程隔离可编辑依赖，加载发行内 API 与已安装的两个 wheel，复用下节真实账号隔离场景和合成模型。只用可信的本地测试归档，不得传入已有实例。
- 受限双分离：在上述受限命名实例构建参数上加 `--separate-activity`，不加录音运行时。除时序记录外，按[制包说明](../deploy/portable/native/README.md#单独安装活动与笔记)生成 `activity_notes.earmod`，同样复制为容器内 root 所有的 0400 常规文件。验收命令末尾追加 `--activity /activity_notes.earmod`，核对空目录、分别与联合启用、不同账号偏好、停用重装、查询与资源、未授权时两个提取入口拒绝及槽代际。随后在同一测试容器写入仅含合成录音版本和两个执行端口的站点授权，提交一次手动请求。核对重启保留同一确认，卸载仍能查询原状态，重装不认领旧请求，回执文件不变。不配置模型、无转写，不验证实际生成。

## 录音预处理独立安装

先运行 `uv run pytest -q tests/test_native_processor*.py modules/preprocessing/recording/tests/test_runtime_detach.py modules/preprocessing/recording/tests/test_recording_receive_only.py`。核对制品字节、模式、完整目录、站点授权优先、历史版本和合成录音暂停恢复。另用干净的普通原生分离包及私有 XDG 目录验证[停机命令](../deploy/portable/native/README.md#单独安装录音预处理)。

受限实物验收沿用[受限应用的隔离前提](#官方应用独立安装)，构建 `--without-earlink --restricted --instance next:1 --separate-reader --separate-activity --separate-recording`，不选模型。容器内另备 root 所有的 `/recording.earpack`（0400）和[处理器验收程序](../deploy/portable/native/accept_restricted_processor.py)，保留 `/reader.earmod` 和两个验收辅助程序。只执行：

```sh
EAR_DISPOSABLE_CONTAINER=yes /opt/ear-next/python/bin/python3.12 -BSu /accept_restricted_processor.py
```

无模型验收会在临时程序模板中添加 1 MiB 惰性文件，停机时改动一个字节，触发五个已有账号的真实镜像切换，再做同版重启。可在上述一次性容器中设 `EAR_UPGRADE_IMAGE_MIB=144` 增大负载（范围 1–256，按户预留新旧两份空间）。核对逐户程序版本、状态和授权目录身份、原有凭据、排队录音、新旧回执、跨账号拒绝、重复上传、时序读取及移除临时文件后的程序树摘要。运行中拒绝变更、安装默认停用、首次启用和移除重装也必须通过。

[绑定调度回归](../tests/test_portable_binding.py)用同步点阻止绑定完成，同时验证已有租约仍可完成数据库、消息及模型流转发，检查排他、取消回收和停机；[账号退出回归](../tests/test_portable_service_exit.py)检查分类及脱敏。两者不依赖慢机器或真实超时。切换中断后的续跑另见[双账号跨容器演练](../deploy/portable/compose-isolation/README.md#服务模式与接入协议)。

独立制包另以已验证的同架构分离包为只读输入，核对原宿主不变、安装器不接受未审核的新摘要。仅在另一全新离线测试容器，使用[既有合成识别器](../deploy/portable/native/accept_guards.py)、实际隔离入口与配套测试策略构建处理器，设置 `EAR_SYNTHETIC_CPU=yes` 再运行上面的命令，检查代理篡改拒绝、两阶段调用及停用后的服务退出。不得在真实实例上运行或将合成策略用于正式包。真实模型、设备 SDK、昇腾与 CUDA 分别验证。

## 便携发行的账号能力绑定

先运行[陌生服务对与账号隔离](../tests/test_portable_optional_accounts.py)、[应用查询授权](../modules/core/api/tests/test_application_queries.py)、[显式手动请求](../modules/core/api/tests/test_manual_task.py)及[模型专用端口](../tests/test_portable_model_provider.py)。检查两个账号的独立私有目录、未授予/错误版本拒绝、撤权与任务结束后旧句柄失效，以及历史记录查询不触发生产者。

原生端到端另给 `EAR_TEST_ACCOUNT_BUNDLE` 指定**与检出匹配**的只读原生测试包目录（含 PostgreSQL、NATS、Bubblewrap、账号服务 rootfs）。以非 root 在可丢弃的 Linux 环境执行 `uv run pytest -q modules/core/storage/tests/test_portable_bound_flow.py`。测试仅在新临时目录创建账号、数据库与模型配置；录音输入是合成发布批次，上游模型使用 MockTransport。实际检查经私有套接字、真实网关 journal 和 Storage 提交笔记，交叉账号读取拒绝、停用生产者后结果仍可见。不要换成已有实例的数据目录；未提供测试包时的跳过不算通过。Compose 监督边界、真实模型质量、正式数据迁移单独验收。

## 正式多用户陌生扩展包

[独立安装验收](../tests/test_managed_extension_flow.py)使用三个合成模块包（[采集](../tests/managed_extension_fixtures/survey_capture/manifest.json)、[预处理](../tests/managed_extension_fixtures/survey_decoder/manifest.json)、[应用](../tests/managed_extension_fixtures/survey_view/manifest.json)）。不要用预览目录或手工 worker tick 代替：在隔离的 Linux 开发机用下列开关跑实际浏览器、PostgreSQL 和原 mapped 调度器的单次循环。需要 Docker、可用的 Chromium 和已配置的非特权用户命名空间及 subordinate UID，不使用生产账号或外部推理服务。

```sh
TMPDIR=/var/tmp EAR_RUN_POSTGRES_TESTS=1 EAR_RUN_MANAGED_EXTENSION_TESTS=1 EAR_WORKSPACE_BROWSER=1 uv run pytest -q tests/test_managed_extension_flow.py
```

验证新材料提交、按户参数、调度票据、独立进程、真实持久结果、各户浏览器读回、逐类卸载及重装不重放；存储的普通身份不为应用扩权。使用保留账号及测试的生命周期/空闲录音提取接线，不是生产 VM 挂载、自启动或推理质量测试。宿主证据边界和附加 Linux 权限用例见[扩展部署指南](../deploy/account-runtime/managed-module-extensions.md)，未知领取不应通过清锁恢复。

既有实例换版时，还需单独审查[三户启动、首写界限与回退验收](../deploy/account-runtime/managed-module-rollout.md)。隔离模块验收通过不替代主机停机许可。

## 四个证据维度

| 维度 | 分开记录 | 验证重点 |
|---|---|---|
| 输入 | 合成／真实 | 合成数据检查流程；真实采集另查时间对齐、数据量和长期可靠性。 |
| 模型 | 回放或合成替身／真实调用／不适用 | 回放检查流程与校验；真实调用检查效果、用量及兼容性。 |
| 外部适配器 | 假／真实／不适用 | 假日历检查审核、幂等与未知状态；真实日历验写入及查证。 |
| 平台 | 内存或协议替身／临时真实组件／隔离 Compose／线上 | 按目标分别检查逻辑、真实组件、部署和迁移恢复；报告所用环境。 |

仓库和 CI 使用合成材料与回放。真实录音、GPS、转写、声纹、用户标识和凭据仅留在受控环境。使用真实数据、向外部模型发数据、付费或写真实日历前，须确认当次范围。隔离测试使用独立项目和私有卷；上线单独审批。

## 跨模块验收门槛

| 检查 | 需要哪些证据 |
|---|---|
| G0：隔离环境可重复 | 从空环境按适用轮廓初始化，核对服务健康、身份及业务就绪，隔离重跑可复现；不改常驻实例。 |
| G1：入库与归属 | 验证录音／GPS 分路、时界、重复投递幂等、未知人物／地点和用户确认保护；真实输入另作私有抽验。 |
| G2：提取与可见 | 走活动划分、选规则、Markdown 和建议，确认 API 能读取结果；真实模型与回放分开记录。 |
| G3：纠正与传播 | 验证更正影响哪些输出、无变化是否释放等待、多起因与完成是否可查。未受影响且规则未变的产物保持原文。 |
| G4：审核和外部动作 | 成功、明确未执行、未知暂停、写回前中断、用户确认与显式风险重试分别验；真实外部写入另行确认。 |
| G5：动态插件与多层依赖 | 类型级授权、启停、换凭据、撤权、分叉汇合与拒绝成环；首次启用、主动停用恢复、意外断线分开验。 |
| G6：故障与恢复 | 重启、重复投递、Relay 或存储掉线、提交结果未知、模型结果未知；故障注入和真实服务验证有各自结论。 |
| G7：连续真实使用 | 代表性真实输入在受控环境连续运行一天，记录缺口、积压与恢复。识别准确率和真实外部动作另行验证。 |

G1–G4 对应 MVP 八步业务流；G5–G7 各自取证。对固定证据用提交、CI run 或 PR 链接追溯。

## 第三方模块接入

使用[隔离端到端测试](../modules/core/storage/tests/test_external_module_e2e.py)验收统一清单和 SDK。该测试在仓库外生成模块包，用独立进程和合成数据经真实 PostgreSQL、JetStream 和 HTTP 完成授权、消费与单写，核对模块中心分类、心跳及视图资源。使用 `EAR_RUN_POSTGRES_TESTS=1` 和 `EAR_RUN_NATS_TESTS=1` 定向运行该测试。浏览器的分类与状态另由 API 的 Web 测试覆盖。

## 既有模块的多用户隔离

- [配置生成器测试](../tests/test_account_runtime.py)验证同一镜像和入口复用、配置与挂载隔离及错误资源拒绝。
- [渠道与业务集成](../modules/core/api/tests/test_account_existing_modules.py)覆盖配对手机协议、通用材料收件、录音/GPS 分派、原生录音 worker、地理编码、归属与显式活动提取，并用 Web API 验证活动和笔记的来源与权限。该层使用内存 Storage/事件和识别、地图、生成替身。原 LibreChat 取材验收属于退役模块的历史记录。
- [事件集成](../modules/core/storage/tests/test_account_event_isolation.py)用同一个 PostgreSQL daemon 的两个数据库及分别带凭据的两个 JetStream 实例，验证相同记录 ID、请求 ID 和订阅名各自独立，凭据双向拒绝；同时启用 `EAR_RUN_POSTGRES_TESTS=1` `EAR_RUN_NATS_TESTS=1`。此项不证明两户已共用同一 JetStream 的认证域。

### 双账号从录音到笔记

[全链路验收](../modules/core/storage/tests/test_account_extraction_flow.py)使用 Linux 隔离夹具、一套真实 Web/API、同一 PostgreSQL 实例的两套库、两个独立 JetStream 实例。两户通过既有录音入口提交合成 WAV，由同一原生录音命令完成解码、转写及原子发布；两户发出同编号的手动提取请求，分别经 Outbox 和 JetStream 递交，原提取 worker 与模型网关产生各自的活动和 Markdown 笔记。测试从音频字节追溯到转写、活动和笔记；交叉访问回执及记录须返回 404。录音识别和生成模型使用固定替身；不启动定时提取或真实渠道。额外打开 `EAR_WORKSPACE_BROWSER=1` 时，真实 Chromium 登录两户，并核对「活动与笔记」渲染的是本轮生成的内容。

```sh
EAR_RUN_POSTGRES_TESTS=1 EAR_RUN_NATS_TESTS=1 EAR_WORKSPACE_BROWSER=1 uv run pytest -q \
  modules/core/api/tests/test_account_existing_modules.py \
  modules/core/storage/tests/test_account_extraction_flow.py \
  modules/core/storage/tests/test_account_configuration_flow.py
```

## 正式双账号端到端验收

[正式入口切换](../deploy/account-runtime/production-cutover.md)与[现有回读范围](status.md#多用户证据与限制)不是双账号录音验收。合成录音测试、预览任务、正式只读回执分开记录；端点可达或开关显示开启不算业务成功。

1. **先验配置边界。** 跑 [正式 API](../modules/core/api/tests/test_production_multiuser.py)、[账号控制](../modules/core/api/tests/test_account_module_controls.py)、[个人模型设置](../modules/core/api/tests/test_account_model_settings.py)、[网关 profile](../modules/core/llm_gateway/tests/test_account_profile.py)及 [Web 设置](../modules/core/api/tests/ui/workspace-flat-browser.test.js)回归。两户不同账号、单独运维身份：核对核心／提取不进入启停列表、个人默认关闭、全局上限不代开、账号修改不串户、过期修订被拒。验证管理员录音设备字段不可由普通账号读写、个人字段只在本户可见、保存不冒充已应用；验证上传准入、旧回执和应用可见性。个人模型验密钥不可读、同 URL 轮换、换 URL 重填、清除后新调用失败，以及未批准地址和未配置无回退。用 `EAR_RUN_POSTGRES_TESTS=1` 跑[隔离配置链路](../modules/core/storage/tests/test_account_configuration_flow.py)验证两个网关实际读取各户快照和审计归属；上游模型用替身，录音止于入队，不是识别或提取验收。
2. **再验受管运行与旧入口。** [单槽测试](../deploy/account-runtime/test_recording_slot.py)覆盖实际原生 CLI 的轮转、刷新失败、停止与未知回执；双账号合成链路把单槽、提取 CLI 和各户网关接在一起，使用识别和模型替身。正式实例仍须验证确切监督器、离线算力和接线。为第二户配独立录音准入、spool、发布凭据、Storage、队列与水位、事件消费、提取 worker 和模型网关；需要真实手机或其他渠道时另验设备及来源绑定。对两户分别验证开启后的实际准入与 worker 就绪、停领与排空、已领／未知任务保全、重启恢复、互拒。验证管理员选的 CPU／GPU 已实际应用，并单独确认共享推理的任务隔离；若替换旧调度，逐项清点旧触发器和新所有者，证明同一任务不会被两边领取，同时保留可回退证据。不要把旧 watcher 被屏蔽当作上述证明。自动排程若纳入验收，应另证明每户只有一个调度者、进度独立且重启不补跑未授权历史；手动提取通过不代替它。
3. **最后授权并跑真实录音。** 用各自普通账号各提交一段经授权的真实录音，分别等到独立的收件回执、识别发布、手动提取及活动／笔记显示；从该户结果追溯到该户录音并检查另一户不能读其业务记录、回执或文件。先在生产形状的隔离环境验证，同时复核原账号历史和水位未被改写；实际正式测试须另行授权，涉及真实模型、外发、付费和真实渠道的范围分别确认。不记正文、密钥、个人标识或录音路径。只记录版本、环境、处理阶段和脱敏结果。

## 自主初始化与第三账号验收

依据 [C32](../docs/design/multiuser.md#账号生命周期与自主初始化)，合成验收从网页上尚不存在的第三账号开始，不能拿提前配好资源的测试账号代替。

1. 管理员用同一个登录会话打开用户管理和系统设置，新建第三个账号；核对普通账号无法调用这些设置，并验证同一个账号升降权后下一次请求使用当前角色。只允许查看自己的个人资料和数据，不能通过管理员角色读取其他账号的录音、笔记或密钥。
2. 第三户登录后在自己的界面发起初始化、配置获准的个人模型、启用录音和笔记模块。验证状态从未就绪推进到可用；中断后继续或重复初始化不得创建重复数据库、凭据、队列或消费者，未就绪时拒绝用其他账号接管。不使用 SSH 手工为第三户创建资源。接入一种合成图片来源时，验证复用同一套收件和账号初始化机制，且无需按户单建队列服务。
3. 第三户上传合成录音，等到看到自己的回执和转写，手动发起提取并读回活动和笔记，验证证据归属和跨户拒绝。两个原有账号在过程中能继续工作。正式真实识别和模型另行确认范围并验收。
4. 停用第三户后，新访问和新领取被拒绝，在途按模块规则收尾，不能串户或重跑。旧登录凭据无效，恢复使用新凭据；移除登录账号不删历史文件。验证最后一位管理员不能被降权、停用或移除，并做一次失败恢复演练。


### C32 隔离验收证据

#### Catalog／bundle 本地修复验证（未提交、未部署）

**candidate NOT deployable。** 交接报告的默认全量 **6937 passed / 924 skipped / 29 subtests passed** 早于后来非空 stock 测试的 **194 targeted passed**；这两组历史数字不能表示本轮全部通过。下列结果仅对应本轮工作树和明确的验证范围。

- Catalog v2 省略完整资源路径，用完整 binding 指纹与逐资源／身份摘要保留变化检测；两户都保留。测试覆盖两户各 12 个资源、第二户补齐导致旧 full dump 超 8192、8191／8192（含换行）可接收与 8193 拒绝、超长单调扩展不推进旧快照、不改写已有效 manifest，以及 migration 在 staging 前拒绝。
- Builder 将两个 existing 脚本纳入 source hash、实际复制及封装清单；修改任一源码都会改变 hash。实际复制／封装测试使用合成 stdlib/依赖，不冒充完整 rootfs。尝试以本机 CPython 3.12 和已安装依赖、384 MiB 上限构建完整 bundle，因 `_crypt` 缺 `libcrypt.so.1` 在输出目录创建前失败；未下载、安装、放宽 ELF 或预算检查。目标 real-release exec 门控未开启。
- 定向回归：`PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q -p no:cacheprovider --basetemp=/var/tmp/c32fc deploy/account-runtime/test_existing_accounts.py deploy/account-runtime/test_octopus_existing_runtime.py deploy/account-runtime/test_build_mapped_bundle.py` → **128 passed, 1 skipped, 1 warning**（196.44s，退出码 0）。跳过的是 `EAR_MAPPED_EXEC_ROOT` 目标执行门控，未使用真实模型／音频。完整日志与退出码位于本机 `/var/tmp/c32-catalog-review/focused-confirmed.log`、`focused-confirmed.exit`。
- 本轮默认全量：`PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q -p no:cacheprovider --basetemp=/var/tmp/c32ff` → **7002 passed, 924 skipped, 2 warnings, 29 subtests passed**（906.57s，退出码 0）。未启用额外集成／目标执行门控；最终运行前后代码与测试文件 SHA-256 快照一致。日志和退出码为同目录 `full-final.log`、`full-final.exit`。此前测试夹具修正及中断运行不计为本轮通过证据；本结果不覆盖跳过的目标／集成验收。
- 全仓 `ruff check .`、`ruff format --check .`（617 文件）、`pyright` 均通过；另对两份 existing 实现显式运行 Pyright，0 errors。`tools/check_docs.py --base origin/dev` 通过（86 个 Markdown），相关标题锚点人工核对；检查不是人工批准。日志在同一目录；source hash 为 `d4dc688bf50113b09543a436cd1f5227db22ed19989655bd0ab3f4d7523b8530`（含两个 existing 脚本；不是 HEAD 或部署标识）。
- Gateway 私有 stop/drain ACK 与 launcher join 已有实现，不再把“无法停止”列为代码缺项；本轮未修改 Gateway 或 managed runtime。真实 stock 非空录音证据仅为 **local** 合成 WAV／loopback Storage／识别子进程。target 仍全 RO，缺原路径 RW spool/scratch/worker-policy、offline 挂载和旧队列执行权交接；原提取仍拒绝 enabled，enabled 真实链路未验。目标整栈、真实输入／模型／GPU、两旧户加第三户完整验收与部署均未完成。
- 不 stage、commit、push、改 PR 或操作生产；HEAD 与暂存内容保持不变。Gateway／managed runtime 实现的文件哈希未变；会话期间两份 Gateway 测试的非本次改动原样保留，最终测试启动后无代码／测试漂移。历史正常 secret 扫描曾因依赖下载失败而未完成，本轮没有重试网络，不能标记 secret 扫描通过。

#### 目标隔离证据与限制

2026-12-03 UTC，`vm-octopus` 额外执行四项 mapped kernel／offline 协议用例，均通过、无跳过。真实 user/mount/PID namespace、UID/GID 映射、目录绑定和降权检查参与；固定 offline wrappers 实际 exec，对合成 socket 对端发送协议帧，错误 UID/GID 在首字节发送前拒绝。launcher kernel fixture 的主要 Python `_exec` 仍有测试替身，因此不证明完整 release Python 入口可用。没有调用模型、处理真实音频或切换正式服务；API、Compose 与原录音服务前后指纹一致。首轮因 SSH soft FD limit 1024 无法构造高位 FD 样本，只有重跑测试 shell 临时提高限制，未改系统或服务配置。源码清单 SHA-256 为 `2e8267ae23b5450ec353d70c0556849b09c7a620f6243fae1b54524b1019a58e`；[固定 offline 封装](octopus-mapped-offline.md)与[完整发布缺项](../deploy/account-runtime/mapped_uid_handoff.md)分别说明边界。该证据不能替代两旧户原位保留与第三户网页完整验收。

在 `vm-octopus` 对本地模型路径做了额外合成演练（`656fc85`，2026-12-03 UTC）：43 项通过，包括 Chromium 第三户、真实 PostgreSQL／JetStream 初始化及恢复。临时测试副本只为隔离夹具适配 rootless Docker socket、NATS 容器 UID 和夹具所有权标签；正式服务及工作树未改。识别和生成使用替身，不接远端模型，也不证明原版宿主预置可直接运行在正式 rootless 拓扑。实际本地识别要复用正式 GPU 排他锁，使用合成录音与隔离 Storage 单独验收。

[`test_managed_account_flow.py`](../modules/core/storage/tests/test_managed_account_flow.py) 在两个独立 Chromium 环境中从零创建两个普通账号。管理员创建账号后，各户用自己的会话初始化、配置个人网关、启用录音与笔记，再上传不同的合成 WAV、查看转写、点「提取笔记」，并在重新登录后读回自己的活动和笔记。测试使用实际宿主初始化、独立 PostgreSQL 库、JetStream 和录音及提取处理路径，并检查各户输入、结果和模型凭据不串户。丢弃一次受理响应后，重试使用同一请求号；停用一户后旧令牌被拒、排队录音不领取，另一户仍可调度。识别和生成模型是替身，两个预绑测试账号保留；不代表正式实例上的真实模型或整机重启验收。

[`test_managed_runtime.py`](../deploy/account-runtime/test_managed_runtime.py) 用独立进程验证宿主重新接手、复用凭据与 JetStream 消费进度，不自动重建丢失的消费者。[图片材料测试](../deploy/account-runtime/test_provision_materials.py)用一份安装配置为两户初始化和派工，验证同一材料标识在各户互不干扰；未用真实手机入口或 OCR。

```sh
EAR_RUN_POSTGRES_TESTS=1 EAR_RUN_NATS_TESTS=1 EAR_WORKSPACE_BROWSER=1 uv run pytest -q \
  modules/core/storage/tests/test_managed_account_flow.py \
  deploy/account-runtime/test_provision_accounts.py \
  deploy/account-runtime/test_managed_runtime.py
```
