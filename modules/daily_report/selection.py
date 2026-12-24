"""不依赖外部模型的可替换摘录策略。只使用已获授权的记录文本，不补写事实。"""

import re
from datetime import UTC, date, datetime, time, timedelta
from uuid import uuid7
from zoneinfo import ZoneInfo

from src.tenon_rpc import Frame


def window(stamp: date, zone: ZoneInfo) -> tuple[str, str]:
    start = datetime.combine(stamp, time.min, zone).astimezone(UTC)
    end = datetime.combine(stamp + timedelta(days=1), time.min, zone).astimezone(UTC)
    if start >= end:
        raise ValueError("empty calendar day")
    return start.isoformat(), end.isoformat()


def _quote(text: str) -> str:
    # 外部文本中的链接、HTML 和控制符号只是引文，不是额外的 Markdown 指令。
    text = " ".join(text.split())
    if len(text) > 600:
        text = text[:599] + "…"
    return re.sub(r"([\\`*_{}\[\]()<>#+.!|~\-])", r"\\\1", text)


def select_items(records: list[Frame], zone: ZoneInfo) -> list[Frame]:
    """优先用户陈述和有正文的衍生记录；同一来源的一组发言合成一个摘录。"""
    groups: dict[tuple[str, str], list[Frame]] = {}
    derived = {r["raw_data_id"] for r in records if r["type"] != "base"}
    seen: set[str] = set()
    for r in sorted(
        records,
        key=lambda x: (
            x["evidence"] != "user_stated",
            x["type"] == "base",
            x["started_at"],
            x["id"],
        ),
    ):
        if (
            r["type"] == "base"
            and r["raw_data_id"] in derived
            and r["evidence"] != "user_stated"
        ):
            continue
        key = " ".join(r["content"].split()).casefold()
        if not key or key in seen:
            continue
        seen.add(key)
        groups.setdefault((r["type"], r["raw_data_id"]), []).append(r)
    # 先从不同类型取样，再按同类中本次已选数量排序，无需凑满八项。
    counts: dict[str, int] = {}
    ranked: list[tuple[int, int, str, list[Frame]]] = []
    for (kind, _), group in groups.items():
        rank = counts.get(kind, 0)
        counts[kind] = rank + 1
        priority = (
            0 if group[0]["evidence"] == "user_stated" else 2 if kind == "base" else 1
        )
        ranked.append((rank, priority, group[0]["started_at"], group))
    selected = sorted(ranked, key=lambda x: x[:3])[:8]
    result: list[Frame] = []
    for _, _, _, group in sorted(selected, key=lambda x: x[2]):
        chosen = sorted(group[:4], key=lambda r: (r["started_at"], r["id"]))
        first = chosen[0]
        when = datetime.fromisoformat(first["started_at"]).astimezone(zone)
        preview = " ".join(first["content"].split())
        if first["evidence"] == "inferred":
            preview = "推断：" + preview
        title = f"{when:%H:%M} · {preview[:48]}" + ("…" if len(preview) > 48 else "")
        if (
            len(preview) <= 48
            and len(chosen) > 1
            and first["type"] == "conversation_message"
        ):
            # 短的首条发言已经完整展示在标题里，正文不重复抄写。
            chosen = chosen[1:]
        lines = [
            ("推断：" if r["evidence"] == "inferred" else "") + _quote(r["content"])
            for r in chosen
        ]
        result.append(
            {"id": str(uuid7()), "title": title, "content": "\n\n".join(lines)}
        )
    return result
