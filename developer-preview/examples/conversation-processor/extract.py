"""与 Tenon 无关的示例业务逻辑：一条可见消息对应一个时间点。"""

import re
from datetime import datetime


def extract(fragment: dict) -> list[dict]:
    fields = {"session_id", "agent", "started_at", "ended_at", "timezone", "messages"}
    if set(fragment) != fields or fragment["timezone"] not in (None, "UTC", "Asia/Shanghai"):
        raise ValueError("invalid fragment fields")
    for key in ("agent", "session_id"):
        if not isinstance(fragment[key], str) or not fragment[key].strip():
            raise ValueError("invalid fragment identity")
    start = datetime.fromisoformat(fragment["started_at"])
    end = datetime.fromisoformat(fragment["ended_at"])
    rows = fragment.get("messages")
    if not isinstance(rows, list) or len(rows) > 100:
        raise ValueError("invalid messages")
    labels = {"user": "用户", "assistant": "助手"}
    seen = set()
    items = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"id", "role", "timestamp", "content"}:
            raise ValueError("invalid message fields")
        if not all(isinstance(v, str) and v.strip() for v in row.values()):
            raise ValueError("invalid message text")
        if row["id"] in seen:
            raise ValueError("duplicate message id")
        seen.add(row["id"])
        stamp = row["timestamp"]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z", stamp):
            raise ValueError("expected UTC message time")
        if not start <= datetime.fromisoformat(stamp) < end:
            raise ValueError("message outside fragment")
        role = row["role"]
        if role == "tool":
            continue
        if role not in labels:
            raise ValueError("unsupported role")
        items.append(
            {
                "type": "conversation_message",
                "started_at": stamp,
                "ended_at": None,
                "content": f"{labels[role]}发言：{row['content']}",
                "evidence": "observed",
            }
        )
    return items
