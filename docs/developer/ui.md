# WebView 页面与 JavaScript Bridge

这篇教程从页面作者的角度解释如何使用 `window.eupho`。**客户端契约仍是候选**：以下代码对应配套开发分支和离线模拟环境，不表示已在 Desktop、Phone 上线或完成真机验证。服务端准入成功也不等于页面已渲染。

## 先看真实界面

在[Records 源码根](app.md#取得-records)执行：

```bash
python3 -B preview/build.py
```

用浏览器打开 `dist/Eupho-Records.html`，试试「今天」、选择日期、展开全文、加载更早的记录和刷新。它把真实页面和 12 条合成记录打成单文件，**只用于预览**。对照打开 `web/index.html`，在没有宿主的浏览器里应提示从 Eupho 打开，不应显示示例记录或尝试联网。

## 交付一个入口

[空模板](getting-started.md)的 `web/index.html` 用相对路径引入 `./boot.js`，脚本只有一行：

```javascript
window.eupho.ready();
```

宿主应在应用脚本之前注入 Bridge。页面完成必要初始化后通知可交互；不要等待第一批业务数据才通知。Tenon 的 `tenon.ready` 只表示服务端模块就绪。空应用没有业务方法，不能为了检查可用性试调 `hello`、`index` 或 `load`。

Records 使用同一个 `default` 入口，通过 CSS 适配宽窄屏。前端 ZIP 根目录是 `index.html`，旁边是 `reader.css`、`reader.js` 和 `shore.svg`，**没有 `web/` 前缀**。不要打包 `preview/`、测试、凭据、后端或用户数据，也不要从 CDN 加载脚本和字体。若新增脚本，要同时确认它在安装白名单和 ZIP 中，且入口使用包内相对路径。

## 请求某一天的两页记录

在页面脚本中只调用当前应用导出的方法。以下函数展示参数和结果，实际按钮、加载状态及错误处理见 Records 的 `web/reader.js`：

```javascript
async function firstTwoPages(day) {
  const start = new Date(day + 'T00:00:00');
  const end = new Date(day + 'T12:00:00');
  end.setDate(end.getDate() + 1);
  end.setHours(0, 0, 0, 0);
  const range = {start: start.toISOString(), end: end.toISOString()};
  const first = await window.eupho.call('browse', range);
  if (first.next_cursor === null) return first.items;
  const next = await window.eupho.call('browse', {...range, cursor: first.next_cursor});
  return [...first.items, ...next.items];
}
```

`day` 是设备日历中选中的日期，如 `2026-03-08`。按当地连续两个零点构造左闭右开区间，不给起点直接加 24 小时。记录按开始时间倒序，跨午夜只在开始日出现。全部记录传 `{}`；翻页保留筛选条件，只加 `cursor`，不传 `limit`。这些是 **Records 的业务约定**，不是所有 App 的通用分页协议。实际界面按用户操作逐页加载，校验响应、检测重复游标并按记录 ID 去重。

## 撤权后不让旧请求恢复内容

页面可以同时存在上一次筛选和当前筛选的请求。下面用一个递增编号演示思路；`feed` 是列表容器，`status` 是状态元素。将事件订阅放在首次调用之前：

```javascript
const feed = document.getElementById('feed');
const status = document.getElementById('status');
let generation = 0;
function clearRecords() {
  generation++;
  feed.replaceChildren();
  status.textContent = '请刷新记录';
}
window.eupho.addEventListener('permissionchange', clearRecords);
window.eupho.addEventListener('beforeclose', clearRecords);
window.addEventListener('pagehide', clearRecords);

async function refresh() {
  clearRecords();
  const current = generation;
  status.textContent = '正在读取…';
  try {
    const page = await window.eupho.call('browse', {});
    if (current !== generation) return;
    for (const row of page.items) {
      const p = document.createElement('p');
      p.textContent = row.content;
      feed.append(p);
    }
    status.textContent = page.items.length ? '' : '还没有记录';
  } catch (error) {
    if (current !== generation) return;
    clearRecords();
    status.textContent = error?.code === 'permission-denied' ? '请检查读取权限' : '暂时无法读取';
  }
}
```

生产页面还要清理游标、去重集合和观察器。权限事件是失效提示，不是授权凭据；不要自动申请权限或重发请求。换号和销毁时宿主也必须废止原 Bridge。记录正文用 `textContent` 展示，不让用户内容变成可执行 HTML。页面不持有登录令牌，不自行访问 Core 或其他应用。

## 让主题变化不打断阅读

背景、正文和辅助文字使用同一套宿主变量。系统深色而宿主浅色时，单独用 `prefers-color-scheme` 选标签色容易出现浅底浅字。按 [W6 评审稿](../proposals/webview.md#w6-主题与样式)，自定义颜色跟随宿主设置的 `color-scheme`，旧内核回退到正文色。独立预览可在 HTML 中声明 `<meta name="color-scheme" content="light dark">`。

```css
:root {
  color: var(--eupho-color-text, CanvasText);
  background: var(--eupho-color-background, Canvas);
  font-size: var(--eupho-font-size-body, 16px);
}
time, h2 small {
  font-size: .8125rem;
  color: var(--eupho-color-text-secondary, inherit);
}
.record-label {
  color: var(--eupho-color-text, CanvasText);
  color: light-dark(#99491f, #f8bc92);
}
```

普通 DOM 会随变量变化重新排版。若有自己绘制的内容，可在 `themechange` 后重新读取变量，不必重载页面或重新查询业务。分别检查窄屏、大字、键盘焦点和深浅主题下的对比度。

[离线与真机验收](testing.md#验证页面与授权) · [App 服务与归档要求](../development/apps.md) · [客户端 HTTP 接口](../../API-Standard.md#功能模块与应用)
