"""参考处理器：只接收一个已核验的对照片段，不接触路径、账号或数据库。"""

import json
import re
from datetime import datetime
from typing import Any

MAX_INPUT = 128 * 1024

type Value = str | int | float | None | list[Value] | dict[str, Value]


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _utc(value: object) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z",
        value,
    ):
        raise ValueError
    return datetime.fromisoformat(value)


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError
    value.encode("utf-8")
    return value


def _parse(fragment: dict[str, Value]) -> list[dict[str, object]]:
    if set(fragment) != {
        "session_id",
        "agent",
        "started_at",
        "ended_at",
        "timezone",
        "messages",
    }:
        raise ValueError
    _text(fragment["session_id"])
    _text(fragment["agent"])
    if fragment["timezone"] not in (None, "UTC", "Asia/Shanghai"):
        raise ValueError
    start, end = _utc(fragment["started_at"]), _utc(fragment["ended_at"])
    rows = fragment["messages"]
    if start >= end or not isinstance(rows, list) or len(rows) > 100:
        raise ValueError
    labels = {"user": "用户", "assistant": "助手"}
    seen: set[str] = set()
    items: list[dict[str, object]] = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {
            "id",
            "role",
            "timestamp",
            "content",
        }:
            raise ValueError
        identifier, role, text = (
            _text(row["id"]),
            _text(row["role"]),
            _text(row["content"]),
        )
        if identifier in seen or not start <= _utc(row["timestamp"]) < end:
            raise ValueError
        seen.add(identifier)
        if role == "tool":
            continue
        if role not in labels:
            raise ValueError
        items.append(
            {
                "type": "conversation_message",
                "started_at": row["timestamp"],
                "ended_at": None,
                "content": f"{labels[role]}发言：{text}",
                "evidence": "observed",
            }
        )
    return items


def extract(source: bytes) -> list[dict[str, object]]:
    try:
        if len(source) > MAX_INPUT:
            raise ValueError
        fragment: Value = json.loads(source.decode("utf-8"), object_pairs_hook=_unique)
        if isinstance(fragment, dict):
            return _parse(fragment)
    except ValueError, RecursionError:
        pass
    raise ValueError("对照片段不符合 demo.conversation.v1")
