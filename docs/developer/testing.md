# 用 Core 检查源码包

先明确要验证什么。离线测试检查业务逻辑和协议适配；静态检查列出角色与交付指纹；动态检查会安装并启动程序。**`tools.eupho_check app` 只验准入和前端归档，不执行页面，不探测任何业务方法。** 要验证 Records 的 `browse`、授权和撤权，另做[页面与授权验收](#验证页面与授权)。

## 准备配套工具

用非 root 的 Linux 开发账号，准备 Git、rustup、C 链接器、uv 和 Python 3.14.8；动态验收另需[私有数据库的运行依赖](../development/tenon.md#首次启动与预热)。下面用 Bash，假定 Cargo 使用默认输出目录。在新练习目录准备配套 Server 和 Tenon；`EUPHO_REV` 取[版本表](versions.md)中与教程对应、已审阅的完整提交号。

```bash
set -eu
git clone https://github.com/eupho-project/eupho-server.git core
git -C core fetch origin "${EUPHO_REV:?请设置配套的 Eupho Server 完整提交}"
git -C core checkout --detach "$EUPHO_REV"
cd core
EUPHO="$PWD"
TENON_REV=$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["tool"]["uv"]["sources"]["tenon-module-sdk"]["rev"])')
git clone https://github.com/eupho-project/tenon-host.git ../host
git -C ../host checkout --detach "$TENON_REV"
(cd ../host && cargo build --release --locked)
TENON="$(cd ../host && pwd)/target/release/tenon"
uv sync --locked --python 3.14.8
```

已有受信检出时，直接设置 `EUPHO` 和 `TENON` 的绝对路径，在 Core 根同步锁定依赖。检查器需要开发依赖，不要加 `--no-dev`。`PKG` 必须指向含 `package.toml` 的待验源码根，不是软链接、ZIP、预览 HTML 或部署目录。使用 Git 来源时先检出待验提交；工具不代替宿主的[来源管理](../development/tenon.md#源码安装与更新)。

## 静态检查与人工核对

在同一终端把 `PKG` 设成[空模板](getting-started.md#取得模板)、[Records](app.md#取得-records)或你自己包的源码根绝对路径。每次只检查一个包。先执行：

```bash
cd "$EUPHO"
uv run --locked python -m tools.eupho_check package "${PKG:?请设置待验包根}" --tenon "$TENON"
```

空模板应只列出 `example.blank.main app`，Records 应只列出 `eupho.records.main app`。两者各有自己的 `fingerprint=sha256-v1:…`。这一步不启动模块。核对交付清单、启动器、锁定依赖、实际文件和服务许可；指纹只能锁定内容，不能证明代码可信。

## 选一个模块动态验收

检查器以本机用户执行代码，**不是安全沙箱**。它创建临时 Tenon 根、私有 PostgreSQL、回环 HTTP 和合成账号，从源码安装 Core 与待验包，只启用 Core 和目标模块。Core 预热和模块首次启动可能联网。不要连接个人实例或使用真实样本。

独立审阅后，在同一终端手动粘贴当前包 `fingerprint=` 右侧的完整值。**换包或改过交付文件必须重新执行静态检查、审核并输入新指纹。**

```bash
read -r -p '已审阅的完整指纹：' APPROVED
check() {
  uv run --locked python -m tools.eupho_check "$1" "$PKG" \
    --tenon "$TENON" --approve "${APPROVED:?}" --module "$2" "${@:3}"
}
```

只执行与当前 `PKG` 对应的一行。派生项目要替换完整 Module ID。

```bash
# 空模板，不授予任何数据权限
check app example.blank.main
```

```bash
# Records；仅在临时账号显式授予 records.read
check app eupho.records.main --allow-records
```

工具检查每个声明入口的归档长度和摘要。`--allow-records` 不能授予模块未声明的权限，也不能让检查器尝试读取记录。没有授予 `records.read` 时仍能验收已启用应用的静态资源；这不能证明业务读取已经获准。

## 验证空模板的完整安装

对未改动的配套空模板，可另用 [Server 联调入口](../../tests/integration/template.py)执行模板自己的 `tests/live.py`。它还会运行交付白名单之外的测试代码，应先审核**整个检出**。`TEMPLATE` 指向空模板根，不能换成 Records 或历史快照。

```bash
cd "$EUPHO"
uv run --locked python -B -m tests.integration.template --trusted-template "${TEMPLATE:?}" --tenon "$TENON"
```

核对只有一个空应用、未启用时不能下载、空权限启用后得到预期归档、未导出调用被拒绝、停用后不能再下载。拒绝探针由测试发送，不是页面功能，也不是检查器的默认行为。

## 验证页面与授权

要单独验证 Server 与 Records，在 Core 源码根执行下面的[隔离联调](../../tests/integration/records.py)。`RECORDS` 必须是已审阅的配套源码根，测试会实际安装、预热并执行该包。它在临时实例用两个合成账号检查启用和拒绝、下载归档、旧版收件、分页、账号隔离及撤权；不执行 WebView。

```bash
cd "${EUPHO:?}"
uv run --locked python -B -m tests.integration.records --tenon "${TENON:?}" --trusted-records "${RECORDS:?}"
```

在独立的 Records 源码根准备本地 Chromium 和 Node.js。首次取得浏览器测试依赖可能联网，后续可离线运行：

```bash
cd "${RECORDS:?请设置 Records 源码根}"
npm install --no-save --no-package-lock playwright-core@1.66.1
python3 -B preview/build.py
CHROMIUM="${CHROMIUM:?请设置 Chromium 可执行文件路径}" node tests/reader.cjs
```

离线预览和模拟 Bridge 用来验证排版、日期、长文、分页、迟到响应及清屏。进一步用[独立安装](../development/tenon.md)的 Core、Records 和候选客户端逐项检查：

1. 两个合成账号分别启用 Records，先不给读取权限。页面可加载，但 `browse` 被拒绝，不显示模拟数据。
2. 只授权甲。用跨日、长文和超过一页的合成记录核对甲的倒序、日期、翻页和刷新；乙仍被拒绝。再授权乙，确认两边只显示各自记录。
3. 在加载下一页时撤权或切号。旧内容立即清空，迟到页不能恢复旧记录；重新授权后手动刷新，不自动重发。
4. 两端分别核对选中入口的摘要、`ready()`、主题和退出。交叉测试系统与宿主的深浅色，切换后保留已加载的记录和展开状态；在 320px 宽、正文 26px 时确认时间和星期放大、无横向溢出，检查「环境声音」「随记」「位置」的文字对比度。记录实际设备与构建版本；模拟浏览器不能代替 Desktop 或 Phone 真机验收。

## 检查处理器

如果从[历史文本计数练习](getting-started.md#修改文本计数)继续，在独立练习副本中只保留 `text_count` 的 `[[modules]]` 及其 `provides`、`requires`。将清单中的 `"modules/"` 收窄为 `"modules/text_count/"`，保留原启动器、依赖组和其余运行文件。不要直接拿历史整包检查：检查器先验证整份清单，指定 `--module` 不能跳过不兼容的旧 App。发布前另行[更换身份](versions.md#修改身份之前)。

将 `PKG` 指向整理好的包，回到 Core 根，按上文重新检查、审阅指纹并定义 `check`。下面沿用练习的处理器 ID。合成样本放在包外：

```bash
cd "$EUPHO"
SAMPLE=$(mktemp)
printf '你好，Eupho' > "$SAMPLE"
check processor example.samples.text_count --input "$SAMPLE" --type text_note --media-type text/plain
```

预期任务成功并返回一条记录；工具不判断正文是否正确。不带 `--input` 时只验准入。样本上限为 16 MiB，不代表算法上限。还可指定 `--format`、`--duration-ms`。任务检查默认等待 60 秒，`--timeout` 最多 1800 秒，不延长任务本身的期限。用完核对并清理自己创建的临时样本。

## 排查顺序

| 现象 | 先核对 |
| --- | --- |
| 静态检查失败 | 是否指向源码根？整份清单的角色、服务主版本、Pipe 和入口权限是否匹配？ |
| 进程 Ready 但不在目录 | Core 是否通过 Tenon 运行？服务许可、`describe` 和归档是否通过[准入](../development/role-services.md)？ |
| 归档通过但看不到页面 | 空模板本来就没有业务内容。其他页面检查相对路径、宿主注入、运行时版本和 `ready()` |
| Records 读取被拒绝 | 核对方法权限、用户授权、`eupho.context` 绑定、父编号及本次上下文，不能自动补授 |
| 处理器没有预期结果 | 区分仅验准入、未匹配、成功零条、部分成功、打回和失败；合成任务检查要求完整成功；已有 ID 重传不会自动补算 |
