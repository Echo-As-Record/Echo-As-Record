---
audience: ai
doc-type: guide
based-on: deploy/compose.yaml、deploy/compose.mvp-workers.yaml、deploy/.env.example、deploy/runtime.py、ear_storage 的 CLI、健康探针与初始化代码；tools/storage_backup.py 及隔离部署、备份和 core 初始化测试
---

# 存储切片：隔离部署、初始化与健康检查

只部署存储切片（`postgres`、`nats`、`storage`、`relay`、`manage-worker`），**不是** Ear 全部模块，不启动预处理、归属、活动提取、依赖分析、API、模型网关。本文是工程操作说明，不是生产运行手册：

- 基础 Compose 使用通用登记与身份初始化（第 2 节）；严格调度的 `mvp-core-v1` 是新空库专用的另一条初始化路径（第 9 节）。可选 worker 覆盖文件只启动已配置的进程，不执行初始化。
- 以下命令仅供操作者在自己的隔离环境中执行。生产升级、管理员凭据交付及生产验收不在本文范围内。

## 0. 隔离验证覆盖

| 检查 | 验证范围 |
|---|---|
| [部署](../tests/test_deployment.py)与[加固](../tests/test_deployment_hardening.py) | 显式初始化、身份不重签、健康检查失败关闭、隔离网络与持久卷 |
| [备份恢复](../../../../tests/test_storage_backup_real.py) | 临时 Compose 项目里的三卷往返和同名冲突；不等于生产恢复验收 |
| [插件链](../tests/test_plugin_chain_e2e.py)与[实时调度](../tests/test_dependency_runtime.py) | 前者使用固定依赖分析测试驱动；后者经真实回环存储及临时 PostgreSQL/NATS 覆盖严格调度，不证明历史调度已接入 |

## 1. 不变量

- **普通启动不迁移**：`up` 只启动五个运行服务；`migrate`、`bootstrap`、`init-identities` 只在 `init` profile 中、由操作者显式执行。`serve` 不自动迁移；schema 不匹配时 `/health/ready` 返回通用 503，不自动升级。
- **凭据不打印、不入库**：密钥只在 `deploy/.env`（不进仓库、0600），经 Compose secrets 挂入容器；[`deploy/runtime.py`](../../../../deploy/runtime.py) 在容器内组装 DSN，失败只输出 `storage container configuration unavailable`；CLI 异常只输出类型与帧位置，不含消息。身份 token 只在 `identities` 卷的 `/run/secrets/ear/identities.env`（0600），`init-identities` 拒绝向 stdout 交付。
- 禁止：不带 `--quiet` 的 `docker compose config`、`config --environment`；`cat`/`docker cp` 身份文件或 `deploy/.env` 到终端；把 token 放进命令行参数、日志、issue、PR 或仓库。
- **`deploy/.env` 只许新建**：本文命令一律在 `noclobber` 下写入，文件已存在即失败并停止，不覆盖、不截断；本文不提供改写已有 `deploy/.env` 的命令。
- 只有 `storage` 发布 `127.0.0.1:${EAR_STORAGE_PORT}`；PostgreSQL、NATS 在 `internal` 网络，不映射主机端口。容器以 10001 运行、`cap_drop: [ALL]`、`no-new-privileges`。运行时 DB 角色 `ear_storage` 非超级用户，由 [`postgres-init.sh`](../../../../deploy/postgres-init.sh) **只在空卷上**创建。

## 2. 首次隔离部署（bash）

**2.1 隔离命名**。每套部署用唯一项目名（小写字母、数字、`-`、`_`），卷、网络、容器都以它为前缀；不要用默认项目名，不要与已有项目重名。

```bash
cd /path/to/Echo-As-Record
EAR_PROJECT=ear-storage-mytest            # 自选、唯一
dc() { docker compose -p "$EAR_PROJECT" --env-file deploy/.env -f deploy/compose.yaml "$@"; }
docker compose ls -a | grep -w "$EAR_PROJECT" && echo "项目名已存在，停止"
docker volume ls -q --filter "label=com.docker.compose.project=$EAR_PROJECT"   # 应为空
```

**2.2 私密生成 `deploy/.env`**。值经 bash 内建 `printf` 写入，不出现在进程参数或终端；镜像标签按项目区分，避免 `build` 覆盖其他部署的 `ear-storage:local`。同一检出只能有一个 `deploy/.env`；并行多套部署请用不同检出。**只许新建**：下面的命令在 `noclobber` 下写入，`deploy/.env` 已存在即失败、绝不覆盖或截断；不要改用 `>|`、`tee`、`cp`、`mv`、`sed -i` 或编辑器去改写已有文件。

```bash
git check-ignore -q deploy/.env || echo "deploy/.env 未被忽略，停止"
test -e deploy/.env && echo "已存在，先确认它属于哪套部署，停止"
(
  set -o noclobber                         # 只许新建：deploy/.env 已存在时重定向失败，不覆盖、不截断
  umask 077
  pg=$(openssl rand -hex 32); svc=$(openssl rand -hex 32); nt=n$(openssl rand -hex 32)
  printf 'EAR_POSTGRES_PASSWORD=%s\nEAR_SERVICE_DB_PASSWORD=%s\nEAR_NATS_TOKEN=%s\nEAR_STORAGE_IMAGE=ear-storage:%s\nEAR_STORAGE_PORT=18000\n' \
    "$pg" "$svc" "$nt" "$EAR_PROJECT" > deploy/.env
) || echo "未写入 deploy/.env（已存在或写入失败）：原文件保持不变，停止"
stat -c %a deploy/.env                     # 应为 600
ss -ltn | grep -q ':18000 ' && echo "端口占用，改 EAR_STORAGE_PORT"
```

NATS 2.11 的 token 须字母开头、其余为 URL 安全字符（上面用 `n` + hex）。PostgreSQL 卷初始化后再改 `EAR_SERVICE_DB_PASSWORD` 不会改库内角色密码（见第 4 节）。

**2.3 校验与构建**

```bash
dc config --quiet && dc build
```

**2.4 显式初始化（新卷上一次）**。`init-identities` 经 `depends_on` 依次执行 `migrate` → `bootstrap`（均须成功退出）→ 签发身份：

```bash
dc --profile init run --rm init-identities     # 只输出 {"status":"created"} 或 {"status":"unchanged"}
dc --profile init ps -a                        # migrate、bootstrap 应为 Exited (0)
```

- 重复执行对已有完整身份文件返回 `unchanged`，不替换、不重签、不轮换。
- `migrate` / `bootstrap` 的依赖容器以退出状态留在本项目中，可用 `dc --profile init rm -f migrate bootstrap` 清掉（不影响卷）。
- 签发两个身份：`EAR_ADMIN_TOKEN`（`api` 可信管理员，供API使用；基础 Compose 不启动 `api`）与 `EAR_MANAGEMENT_WORKER_TOKEN`（`manage-worker` 启动时由 `runtime.py` 从卷内读取）。把管理员 token 交付给操作者客户端的流程**本切片未定义、未验证**：不要读出；需要时按负责人兼 I 确定的方式经 stdin/环境传给客户端，不经命令行参数或日志。

**2.5 启动**

```bash
dc up -d          # 不含 init profile，不迁移、不签发
dc ps
```

## 3. 健康检查：API ready 与 worker 就绪不同

| 探针 | 200 的含义 | 不代表 |
|---|---|---|
| storage `GET /health/live` | 进程在响应 | 数据库、broker 可用 |
| storage `GET /health/ready` | 只读短事务内 schema revision 匹配、核心类型已登记（bootstrap 完成）、写入模块已存在；配置了 broker 时，**之后**（关闭 DB 连接后）broker 校验成功；失败统一 503，不给原因 | relay、manage-worker 或其他 Ear 模块在线 |
| manage-worker `GET /health/ready`（容器内 8001，未发布） | 最近 5 秒内有一次成功轮询，且管理 consumer `ready AND enabled` | 仅仅进程存在；`/health/live` 只表示 HTTP 线程在 |
| relay | 无 Compose healthcheck；`relay-health` 只读数据库（`broker_probed=false`） | broker 可达 |

worker 停止时 storage 的 ready 仍可能是 200（不代表 worker 在线）。判断“管理反馈能否被处理”看 worker 健康；管理动作 `status` 报告存储的生命周期状态，**不等于插件在线**。

```bash
PORT=$(sed -n 's/^EAR_STORAGE_PORT=//p' deploy/.env)       # 端口不是密钥
curl -fsS "http://127.0.0.1:$PORT/health/live"; echo
curl -sS -o /dev/null -w '%{http_code}\n' "http://127.0.0.1:$PORT/health/ready"
for s in postgres nats storage manage-worker; do
  docker inspect -f "$s {{.State.Health.Status}}" "$(dc ps -q "$s")"
done
dc ps relay
dc run --rm --no-deps relay relay-health      # 只读数据库，不探测 broker
```

## 4. 故障检查

| 现象 | 可能原因 | 检查与处理 |
|---|---|---|
| 容器立即退出，日志只有 `storage container configuration unavailable` | secret 为空/缺失；`manage-worker` 读不到有效身份文件（未初始化、项目名错导致卷不同、卷丢失） | `dc ps -a`；按项目标签列卷。新部署补做 2.4；**已有数据的部署不要在新卷上重新初始化**，见第 5 节 |
| live 200、ready 503 | 数据库或 NATS 不健康；schema 与镜像不匹配；未 bootstrap | `dc ps`、`dc logs --tail=50 postgres nats`。依赖恢复后 ready 自行恢复。schema 不匹配是预期的失败关闭：对要保留的数据**不要**仅为消除 503 去迁移，升级迁移需可用备份与负责人确认，不在本文范围内 |
| storage 日志为 `{"error": ..., "frames": [...]}` | CLI 异常（只含类型与位置） | 在一次性隔离环境复现；不要为排障临时打印密钥或 DSN |
| 改了 `EAR_SERVICE_DB_PASSWORD` 后连接失败 | `postgres-init.sh` 只在空卷执行，库内角色密码未变 | 恢复原值；改角色密码是显式维护，本文不提供 |
| `init-identities` 报 `operator recovery required; refusing automatic reissue` | 库内已有身份但文件缺失/不一致、文件非 0600、授权漂移，或文件来自另一套数据库 | 停止，保留全部卷，不删 principal、不删文件、不换项目名重试；交负责人恢复（无自动轮换） |
| NATS 不启动或不健康 | token 为空或格式不符 | 按 2.2 的格式（`n` + hex）准备新值；**不得覆盖已有 `deploy/.env`**（2.2 的命令在 noclobber 下会拒绝），本文不提供改写已有文件的命令，确需更换由操作者另行手工处理并先确认它属于哪套部署；NATS 卷已有数据时换 token 后需同步重启依赖服务 |
| storage ready 而 worker `unhealthy` | worker 崩溃/停止、管理 consumer 未就绪或未启用、broker 问题 | `dc ps manage-worker`、`dc logs --tail=50 manage-worker`、`dc restart manage-worker` |
| Outbox 积压 | 流满拒收（无清理，已知限制）或 broker 故障 | `relay-health`；容量与保留策略待与 I 确定 |
| 端口冲突 | `EAR_STORAGE_PORT` 已占用 | 改端口后 `dc up -d` |

## 5. 三套卷：何时必须一起保留

卷名为 `<项目名>_postgres_data`、`<项目名>_nats_data`、`<项目名>_identities`，三者是一套一致状态：PostgreSQL 有身份摘要、principal、Outbox、Relay fence 与 consumer 投递状态；NATS 有 JetStream 流与 durable consumer；`identities` 有与库内摘要对应的明文 token。

- **只要还需要这套部署的数据或身份，就三套一起保留**：`stop`/`restart`、重建镜像后 `up -d`、不带 `-v` 的 `down` 都保留卷（重启不会重新签发 token）。
- 只丢 `identities`、保留数据库：worker 无法启动，`init-identities` 拒绝重签，需要人工恢复（本切片未提供流程）。
- 保留 `identities`、丢数据库：新库中找不到对应身份，`init-identities` 失败关闭。
- 只丢或回退 NATS 卷、或混用不同时点/不同项目的卷：与数据库中的投递状态不一致，**未验证、视为不支持**。
- 只有一次性测试部署才三套一起丢弃；不要按名称模式 `docker volume rm` / `prune`。

## 6. 停止与清理

停止并保留三套卷（可重复执行，之后 `dc up -d` 即可恢复）：

```bash
dc down                                          # 停止并移除容器，保留三套卷（不删卷）
```

**永久删除不提供可粘贴的命令块。** 删除卷、镜像或 `deploy/.env` 不可恢复，只适用于确认无需保留数据与身份的一次性测试部署，由操作者核对下列事项后**手工**选择并逐条自行输入，一次只做一条：

- `$EAR_PROJECT` 确是要销毁的那一套（用 `docker compose ls -a` 与按项目标签列卷核对）；三套卷一起处理，不按名称模式批量删除，不用 `prune`。
- 镜像 `ear-storage:<项目名>` 与 `deploy/.env` 只在对应卷已确认全部销毁、且不被其他部署使用之后才可手工删除。
- 有保留价值的部署（包括已做备份但尚未验证恢复的）一律不删。

## 7. 未做与待定

- 生产部署验收、升级迁移、管理员 token 交付及备份文件保留/删除流程不在本指南内。
- 运维仍需确定流容量与保留策略、幂等回执保留、退役 consumer 资源处理、NATS 按模块账户隔离。`snapshot-sweep` 是手动 CLI，没有内置定时调度。
- 第 9 节的初始化不配置 broker 资源、启动 worker 或修复旧库；[可选 worker Compose](../../../../deploy/compose.mvp-workers.yaml)要求操作者先准备身份、授权与受保护配置。

## 8. 运维交接：备份与恢复（隔离环境验证，非生产手册）

工具入口为 [`tools/storage_backup.py`](../../../../tools/storage_backup.py)。参数以 `--help` 为准，本节不提供逐步命令；隔离往返和同名竞争覆盖见[测试](../../../../tests/test_storage_backup_real.py)。

- **备份**：必须 `--project <源项目>` 加 `--allow-downtime`，会停止源的应用与 NATS；加 `--resume` 才在持久化后重启原先运行的服务。`--bundle` 须是尚不存在的绝对路径，`--env-file` 须 0600；bundle 含真实身份密钥，按机密保管，不入仓库。
- **恢复**：只进入独立的新项目：`--new-project` 须是未使用的名字（无同名容器、卷、网络），`--confirm-new-project` 须与之完全相同。备份必须可信：须显式 `--trust-backup`（归档可执行 SQL，信任的是产出者而不是哈希）；manifest 的 SHA-256 经**独立渠道**取得并传给 `--trusted-manifest-sha256`，不从 bundle 里读，也不与 bundle 走同一渠道。
- **成功判定与启动**：成功必须读取命令输出的 JSON `.project`，并**手动**以该项目名启动 NATS 与应用（启动前自行核对所用 compose 与 env 文件）；`--start` 不接受。**不在原目标项目执行 `up`**。失败或中断时只保留本工具创建的资源、不触碰其他项目的资源，由操作者检查后处理。
- **`deploy/.env`**：任何写入都只许新建（noclobber），已存在即停止；不要为备份或恢复覆盖已有文件。

## 9. MVP core 轮廓初始化（opt-in，仅新空库）

`bootstrap-core` 和 `init-core-identities` 实现在 [`core_deployment.py`](../src/ear_storage/core_deployment.py)。它们没有接入基础 `deploy/compose.yaml` 的初始化 profile；第 2 节走的是通用登记。它们不启动服务，不自动迁移、接管或修复已有数据库。

**9.1 core 轮廓与 strict 调度模式**

- 轮廓名 `mvp-core-v1`，由 `core_mvp_registry()` 生成：`DEFAULT_REGISTRY` 的副本，把 `attribution`、`artifact` 打开重判与强制依赖，再加入可信 core 类型 `attribution_state`、`attribution_feedback_result`、`rule_selection`（`PROFILE_TYPES`，定义在 [`scheduler_access.py`](../src/ear_storage/scheduler_access.py)）。`DEFAULT_REGISTRY`、`contracts/registry/data-types.json`、`schema.py` 都没有改；它是显式部署轮廓，不是通用登记的新缺省。
- **strict 模式是 opt-in**：只有完整的可信 core 轮廓才会选择它，并对该库里**所有** `dependency` 身份生效。请求参数、自报的模块名或管理员头、插件注册、授权多少都不能打开或关闭它。旧库和任何部分轮廓保持原有的“按授权过滤读取、旧 Publish 语义”，`GET /v1/scheduler/state` 对它们一律拒绝。strict 下的覆盖要求与失败关闭行为见[存储接口说明](interface.md)和本模块 `src/ear_storage/scheduler_access.py`。

**9.2 `bootstrap-core`**

- 前置：显式给出 `EAR_STORAGE_DSN`（不读 `.env`）；库已用既有 `migrate` 显式迁移，并且**是空的**：没有任何登记、模块、发布者、主体、身份、处理记录、consumer、outbox、幂等回执，`commit_seq` 为 0。
- 行为：在一个写事务里按 `mvp-core-v1` 建模块与登记，输出 `{"status":"created"}`；库里已是完全相同的轮廓时只验证，输出 `{"status":"unchanged"}`。
- **拒绝**：非空旧库、默认登记表、部分轮廓、schema 不符或规格/模块映射与轮廓不一致，一律统一报 `core initialization refused; preserve all recovery materials; operator recovery required`。不迁移、不补齐、不接管。
- 与通用 `bootstrap` 互斥（见 `schema.py`、`core_deployment.py`）：通用 `bootstrap` 遇到已存在但规格不同的类型（core 轮廓里的 `attribution`、`artifact`）会以 `registry bootstrap conflict` 失败；反过来，先跑过通用 `bootstrap` 的库会被 `bootstrap-core` 拒绝。所以第 2.4 节 `init` profile 里依赖通用 `bootstrap` 的链条**不能**用于 core 轮廓。

**9.3 `init-core-identities`**

- 顺序：新空库 `migrate` → `bootstrap-core` →（需要管理页时）既有 `init-identities` → `init-core-identities --output /绝对路径/新私有目录/identities.json`。既有 `init-identities` 须在本命令**之前**：它在 `api` 用户已存在后拒绝签发管理员，本工具不绕开，也不签发、替换或授权任何管理身份。
- 输出路径：绝对路径、`.json` 结尾；叶目录是工具新建的私有 0700 目录，祖先链逐级不跟随符号链接，属主须是 root 或当前用户且不可被组/其他人写（root 的 sticky 目录除外）；文件名不能是 `intent.json` 或身份角色名。
- 结果：六个非管理员身份和四个 consumer 名字预留。角色与读/订阅范围由 `core_identity_policies()` 固定写死，不是从实时插件登记推出：

| 角色 | 模块 | 读 | 订阅 | 预留 consumer |
|---|---|---|---|---|
| adapter | adapter | `RAW_TYPES` 的八类原始数据（含 `gps_geocode`） | 无 | 无 |
| attribution | attribution | 声纹、GPS、人物、地点、归属、反馈，及归属自有的状态、结果与完成类型 | 声纹、GPS、反馈、归属 | `attribution` |
| extraction | extraction | `RAW_TYPES` 的八类原始数据（含 `gps_geocode`）、人物、地点、归属、反馈、活动、规则、`rule_selection`、产物、建议、`extraction_run`、`extraction_completion` | 反馈、产物、`rule_selection` | `extraction.jobs`、`extraction.completion` |
| dependency | dependency | 全部会发事件的业务类型、全部重判结果类型、`propagation_record`、`attribution_feedback_result` | 全部会发事件的业务类型 | `dependency.changes` |
| api_user | api（存储身份，非管理员） | 业务类型、`extraction_run`、`attribution_feedback_result` | 无 | 无 |
| llm_gateway | llm_gateway | 业务类型与 `llm_call` | 无 | 无 |

- `extraction` 的存储凭据同时是 模型网关 的调用方凭据（不另造网关权限）；`llm_gateway` 是独立的 `llm_call` 写入身份；`api_user` 不生成API的公开 API 令牌绑定。
- 文件与恢复协议：先把 `intent.json` fsync 落盘，再逐个角色签发并 fsync 各自的回执文件（令牌只出现在 0600 文件里，不打印），再预留 consumer 名字，最后在数据库实时校验通过后才独占发布最终输出。文件发布与数据库事务**不是**分布式原子。用同一份完整材料重试只复核实时状态：主体、模块、非管理员、活跃、epoch、存储与有效授权完全一致，consumer 预留与实际登记的所有者、过滤、事件类型和历史策略一致，没有多余的 core 主体，严格调度覆盖与所属方 `can_receive` 成立。**不修复、不重签、不轮换、不覆盖、不删除。** 任何残缺、损坏或不安全的材料都失败关闭并原样保留，包括“数据库侧事务已完成但回执缺失”：签发响应丢失可能没有可恢复的令牌，只能由操作者依据 intent 与数据库人工处置，不会自动重签。
- 不是什么：预留不等于 JetStream consumer 就绪或 worker 在线；不生成 worker 配置、不创建 broker 资源；仅限本地 POSIX 文件系统，不抵抗恶意 root 或同 UID 进程，不覆盖 NFS、断电和 OS 强杀；初始化期间保持 worker 与管理操作停止。

**9.4 测试与边界**

[`test_core_deployment.py`](../tests/test_core_deployment.py) 使用临时 PostgreSQL，覆盖初始化与重复核验、旧库拒绝、严格调度权限、consumer 预留、文件安全和失败恢复材料；不等同于 Compose 部署。初始化不验证断电、OS 强杀、NFS 或分布式锁，不生成API公开绑定或模型网关 provider 配置。worker 的配置入口见[宿主](../../../../tools/mvp_worker.py)和[覆盖文件](../../../../deploy/compose.mvp-workers.yaml)，须在初始化之外显式配置。

相关：[SDK 与接口](interface.md)、[模块入口](../README.md)、[Compose](../../../../deploy/compose.yaml)、[环境模板](../../../../deploy/.env.example)、[健康探针](../src/ear_storage/health.py)、[身份初始化](../src/ear_storage/deployment.py)、[core 轮廓初始化](../src/ear_storage/core_deployment.py)、[调度读授权](../src/ear_storage/scheduler_access.py)、[CLI](../src/ear_storage/cli.py)。
