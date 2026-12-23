"""G2 共享的采样时钟与记录布局；不依赖 FFmpeg、数据库或模型。"""

from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any

RATE = 16_000
STEP = 30 * RATE
MAX_SECONDS = 31 * 60
MAX_INPUT = 128 * 1024 * 1024
FORMAT = "demo.audio_layout.v1"
TEMPLATE = "音频解码完成：{frames} 帧，{segment_count} 段（16 kHz 单声道）。"


def duration(frames: int) -> timedelta:
    # 一帧 62.5 微秒。从原点换算每个边界，半微秒取最近偶数，不累加舍入误差。
    return timedelta(microseconds=round(frames * 62.5))


def instant(value: datetime) -> str:
    return (
        value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    )


def ranges(frames: int) -> list[tuple[int, int]]:
    if type(frames) is not int or not RATE <= frames <= MAX_SECONDS * RATE:
        raise ValueError("invalid audio length")
    cuts = [*range(0, frames, STEP), frames]
    if len(cuts) > 2 and cuts[-1] - cuts[-2] < RATE:
        cuts[-2] = frames - RATE
    return list(pairwise(cuts))


def layout(start: datetime, frames: int) -> dict[str, Any]:
    windows = ranges(frames)
    return {
        "frames": frames,
        "sample_rate_hz": RATE,
        "channels": 1,
        "encoding": "s16le",
        "segment_count": len(windows),
        "segments": [
            {
                "first_frame": lo,
                "after_frame": hi,
                "started_at": instant(start + duration(lo)),
                "ended_at": instant(start + duration(hi)),
            }
            for lo, hi in windows
        ],
    }


def schema() -> dict[str, Any]:
    def obj(fields: dict[str, Any]) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": fields,
            "required": list(fields),
            "additionalProperties": False,
        }

    def integer(lo: int, hi: int) -> dict[str, Any]:
        return {"type": "integer", "minimum": lo, "maximum": hi}

    limit = MAX_SECONDS * RATE
    stamp = {"type": "string", "minLength": 27, "maxLength": 27}
    return obj(
        {
            "frames": integer(RATE, limit),
            "sample_rate_hz": integer(RATE, RATE),
            "channels": integer(1, 1),
            "encoding": {"type": "string", "enum": ["s16le"]},
            "segment_count": integer(1, MAX_SECONDS // 30),
            "segments": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_SECONDS // 30,
                "items": obj(
                    {
                        "first_frame": integer(0, limit - 1),
                        "after_frame": integer(1, limit),
                        "started_at": stamp,
                        "ended_at": stamp,
                    }
                ),
            },
        }
    )
