"""G3 的识别窗口与记录协议。只传范围与文本；窗口间不推断声纹或固定说话人身份。"""

import hashlib
import json
import re
from datetime import datetime
from typing import Any

if __package__:
    from .audio_layout import RATE, duration, instant, ranges
else:  # Tenon 独立交付包保留原有扁平布局。
    from audio_layout import RATE, duration, instant, ranges

MODEL = "moss-e8681d68-bf16-asr-v1"
FIXTURE = "synthetic-protocol-only"
FORMAT = "demo.speech.v1"
MAX_FRAMES = 60 * RATE
MAX_ROWS = 100
MAX_BATCH = 256 * 1024
RESIDENT = "resident-v1"


def proof_suffix(model: str, mode: str | None, digest: str | None) -> str:
    """Keep the original one-shot delivery proof byte-for-byte compatible."""
    if model not in (MODEL, FIXTURE):
        raise ValueError("unexpected model")
    if mode is None and digest is None:
        return ":" + model
    if (
        mode != RESIDENT
        or not isinstance(digest, str)
        or not re.fullmatch("[a-f0-9]{64}", digest)
    ):
        raise ValueError("invalid resident delivery")
    return f":{model}:{RESIDENT}:{digest}"


def execution_proof(proof: str, peer: dict[str, str]) -> str:
    """登记和运行时使用同一交付身份；不把模型或驻留协议发给 Task Context。"""
    if not re.fullmatch("[a-f0-9]{64}", proof):
        raise ValueError("invalid speech proof")
    mode = peer.get("mode")
    suffix = proof_suffix(
        peer["model"], mode, peer["sha256"] if mode is not None else None
    )
    digest = peer["sha256"]
    if not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("invalid peer digest")
    if mode is None:
        suffix += ":" + digest
    return hashlib.sha256((proof + suffix).encode()).hexdigest()


def schema() -> dict[str, Any]:
    fields = {
        "text": {"type": "string", "minLength": 1, "maxLength": 16384},
        "speaker": {"type": "string", "minLength": 2, "maxLength": 5},
        "model": {"type": "string", "enum": [MODEL, FIXTURE]},
        "window": {"type": "integer", "minimum": 0, "maximum": 1},
        "first_frame": {"type": "integer", "minimum": 0, "maximum": MAX_FRAMES - 1},
        "after_frame": {"type": "integer", "minimum": 1, "maximum": MAX_FRAMES},
    }
    return {
        "type": "object",
        "required": list(fields),
        "properties": fields,
        "additionalProperties": False,
    }


def candidate(
    start: datetime,
    model: str,
    index: int,
    bounds: tuple[int, int],
    segment: dict[str, Any],
) -> dict[str, Any]:
    """识别对端交付相对帧，写入记录的是原件内绝对帧和 UTC。"""
    lo, hi = bounds
    if set(segment) != {"first_frame", "after_frame", "speaker", "text"}:
        raise ValueError
    first, after = segment["first_frame"], segment["after_frame"]
    text, speaker = segment["text"], segment["speaker"]
    if (
        type(first) is not int
        or type(after) is not int
        or not 0 <= first < after <= hi - lo
        or not isinstance(text, str)
        or not text.strip()
        or "\0" in text
        or len(text) > 16384
        or len(text.encode()) > 65536
        or not isinstance(speaker, str)
        or not re.fullmatch("S[0-9]{1,4}", speaker)
        or model not in (MODEL, FIXTURE)
    ):
        raise ValueError
    return {
        "type": "speech",
        "format": FORMAT,
        "evidence": "inferred",
        "started_at": instant(start + duration(lo + first)),
        "ended_at": instant(start + duration(lo + after)),
        "data": {
            "text": text,
            "speaker": speaker,
            "model": model,
            "window": index,
            "first_frame": lo + first,
            "after_frame": lo + after,
        },
    }


def validate(
    rows: list[dict[str, Any]],
    start: datetime,
    model: str,
    frames: int,
    voiced: list[bool],
) -> None:
    if type(frames) is not int or frames > MAX_FRAMES or len(rows) > MAX_ROWS:
        raise ValueError
    windows = ranges(frames)
    if (
        len(windows) != len(voiced)
        or len(json.dumps(rows, ensure_ascii=False, allow_nan=False).encode())
        > MAX_BATCH
    ):
        raise ValueError
    seen: set[tuple[int, int, str]] = set()
    coverage = [False] * len(windows)
    previous = -1
    for row in rows:
        data: dict[str, Any] = row["data"]
        index = data["window"]
        if type(index) is not int or not 0 <= index < len(windows):
            raise ValueError
        lo, _ = windows[index]
        first, after = data["first_frame"], data["after_frame"]
        if type(first) is not int or type(after) is not int or first < previous:
            raise ValueError
        expected = candidate(
            start,
            model,
            index,
            windows[index],
            {
                "first_frame": first - lo,
                "after_frame": after - lo,
                "speaker": data["speaker"],
                "text": data["text"],
            },
        )
        key = (first, after, data["speaker"])
        if row != expected or key in seen:
            raise ValueError
        seen.add(key)
        coverage[index] = True
        previous = first
    if coverage != voiced:
        raise ValueError
