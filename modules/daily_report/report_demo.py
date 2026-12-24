"""只把演示驱动实际读回的合成日报排为离线页面。不是通用 Markdown 渲染器。"""

import re
from html import escape

from src.tenon_rpc import Frame

_STYLE = """
:root{color-scheme:light;--ink:#172d2b;--green:#11675b;--muted:#516563;--rule:#c8d6cf}
*{box-sizing:border-box}
body{margin:0;background:#f5f6f0;color:var(--ink);font:18px/1.75 system-ui,'PingFang SC','Microsoft YaHei',sans-serif}
main{max-width:940px;margin:auto;padding:44px clamp(18px,5vw,64px)}
header,footer{border-top:3px solid var(--ink);padding-top:16px}
.kicker{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;color:var(--green);font-weight:700;letter-spacing:.05em}
h1{font:700 clamp(36px,6vw,55px)/1.24 Georgia,'Songti SC',serif;margin:28px 0 12px}
.lead{margin:0;color:var(--muted)}
.stats{display:grid;grid-template-columns:repeat(3,1fr);margin:28px 0 36px;background:var(--ink);border-radius:14px;color:white;overflow:hidden}
.stats div{text-align:center;padding:18px 4px;border-right:1px solid #59716b;font-size:16px}
.stats b{display:block;font:600 34px/1.2 system-ui;color:#c0eed2}
article{display:grid;grid-template-columns:90px 1fr;border-top:1px solid var(--rule);padding:24px 0;break-inside:avoid}
time{font:600 18px/1.7 ui-monospace,monospace;color:var(--green)}
h2{font-size:21px;line-height:1.5;margin:0 0 9px;overflow-wrap:anywhere}
article p{margin:6px 0 0;color:#354b48;white-space:pre-wrap;overflow-wrap:anywhere}
footer{font-size:16px;color:var(--muted);margin-top:14px}
@media(max-width:590px){article{display:block}time{display:block;margin-bottom:6px}.stats div{font-size:14px}}
@media print{body{background:white;font-size:12pt}main{padding:0}.stats{background:white;color:var(--ink);border:1px solid var(--rule)}.stats b{color:var(--green)}article{padding:12px 0}h2{font-size:14pt}}
"""


def render(report: Frame, inputs: int, records: int) -> str:
    cards: list[str] = []
    for item in report["items"]:
        clock, separator, title = item["title"].partition(" · ")
        if not separator:
            title, clock = clock, ""
        # 只还原本机摘录器对标点的转义。正文按纯文本显示，不解释标签或加载链接。
        body = re.sub(r"\\([\\`*_{}\[\]()<>#+.!|~\-])", r"\1", item["content"])
        cards.append(
            f"<article><time>{escape(clock)}</time><div><h2>{escape(title)}</h2><p>{escape(body)}</p></div></article>"
        )
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Ear · 个人日报演示</title>
<style>{_STYLE}</style></head><body><main>
<header><div class="kicker"><span>EAR　/　个人日报</span><span>合成数据 · 本地验收</span></div>
<h1>{escape(report["date"])}</h1><p class="lead">来自当天的对话记录，按北京时间排列。内容为规则摘录，未调用外部模型。</p></header>
<div class="stats"><div><b>{inputs}</b>原始对话</div><div><b>{records}</b>持久记录</div><div><b>{len(cards)}</b>日报条目</div></div>
{"".join(cards)}
<footer>本页由联调程序在宿主重启后核对的日报生成，非客户端截图。原始数据经 Core 收件，由独立处理器生成记录；日报在授权后读取记录，文档由应用自行保存。</footer>
</main></body></html>"""
