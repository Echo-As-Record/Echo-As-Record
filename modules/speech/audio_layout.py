"""音频解码与转写共享的采样时钟和窗口边界；不依赖 FFmpeg、数据库或模型。"""

from datetime import UTC, datetime, timedelta
from itertools import pairwise

RATE = 16_000
STEP = 30 * RATE
MAX_SECONDS = 31 * 60
MAX_INPUT = 128 * 1024 * 1024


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
