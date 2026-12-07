"""Shared operator CLI argument and logging helpers."""

import argparse
import json
import math


def polling_interval(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or not 1 <= seconds <= 86400:
        raise argparse.ArgumentTypeError("interval 必须在 1–86400 秒之间")
    return seconds


def emit_event(module: str, message: str, **fields: object) -> None:
    print(
        json.dumps(
            dict(
                module=module,
                event_id=None,
                root_feedback_id="system",
                depth=0,
                message=message,
                **fields,
            ),
            ensure_ascii=False,
        ),
        flush=True,
    )
