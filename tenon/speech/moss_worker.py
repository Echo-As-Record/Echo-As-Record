"""Single-tenant MOSS peer for a separately validated Ascend sandbox (Python 3.12+).

Run as the entry script *inside a dedicated test bundle* under the legacy restricted
launcher. Not installed by tenon_packages. The launcher supplies the pinned engine,
packages, model snapshot and isolated environment. Never change a deployed worker.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO, cast

MODEL = "moss-e8681d68-bf16-asr-v1"
RATE = 16000


def emit(output: BinaryIO, value: dict[str, Any]) -> None:
    encoded = (
        json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode()
        + b"\n"
    )
    if len(encoded) > 256 * 1024:
        raise ValueError
    output.write(encoded)
    output.flush()


def serve(output: BinaryIO) -> None:
    if (
        not sys.flags.isolated
        or not sys.flags.no_site
        or os.getuid() == 0
        or os.getgroups()
        or sys.argv[1:] != ["--npu"]
    ):
        raise RuntimeError
    started = time.monotonic()
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    importlib.import_module("platform_support").packages()
    engine = importlib.import_module("ascend_engine")
    rr = importlib.import_module("recognize")
    # No CPU peer: do not call the combined speech/embedding or ambient path.
    model = engine._Moss(None)
    npu = model.torch.npu
    emit(
        output,
        {
            "ready": True,
            "protocol": "resident-v1",
            "model": MODEL,
            "device": npu.get_device_name(0),
            "load_ms": round(1000 * (time.monotonic() - started)),
        },
    )
    handle(sys.stdin.buffer, output, model, rr)


def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate header field")
    return obj


def handle(source: BinaryIO, output: BinaryIO, model: Any, rr: Any) -> None:
    # One-shot and resident peers share the model only, never the per-window frame.
    batch: str | None = None
    resident: bool | None = None
    index = 0
    completed = 0
    while completed < 16:
        header = source.readline(129)
        if not header:
            if batch is not None:
                raise EOFError
            return
        if not header.endswith(b"\n") or len(header) > 128:
            raise ValueError
        if b"\r" in header:
            raise ValueError("unexpected line ending")
        decoded = json.loads(header.decode("ascii"), object_pairs_hook=unique)
        if type(decoded) is not dict:
            raise TypeError("invalid header")
        req = cast(dict[str, Any], decoded)
        if resident is None:
            resident = "batch" in req or "finish" in req
        if resident:
            token = req.get("batch", req.get("finish"))
            if not isinstance(token, str) or not re.fullmatch("[a-f0-9]{32}", token):
                raise ValueError
            if batch is None:
                batch = token
            if batch != token:
                raise ValueError
            if "finish" in req:
                seal = req.get("seal")
                if (
                    set(req) != {"finish", "count", "seal"}
                    or type(req["count"]) is not int
                    or req["count"] != index
                    or not isinstance(seal, str)
                    or not re.fullmatch("[a-f0-9]{32}", seal)
                ):
                    raise ValueError
                # infer() has returned and its locals are gone before the ack.
                emit(output, {"released": batch, "seal": seal})
                batch = None
                index = 0
                completed += 1
                continue
        if (
            set(req)
            != ({"batch", "index", "frames"} if resident else {"index", "frames"})
            or type(req["index"]) is not int
            or req["index"] != index
            or index >= 2
        ):
            raise ValueError
        result = infer(source, req, index, model, rr)
        if batch is not None:
            result["batch"] = batch
        emit(output, result)
        if result["status"] != "complete":
            return
        del result
        index += 1


def infer(
    source: BinaryIO, req: dict[str, Any], index: int, model: Any, rr: Any
) -> dict[str, Any]:
    origin = datetime(2000, 1, 1, tzinfo=UTC)
    npu = model.torch.npu
    frames = req["frames"]
    if type(frames) is not int or not RATE <= frames <= 30 * RATE:
        raise ValueError
    pcm = source.read(2 * frames)
    if len(pcm) != 2 * frames:
        raise EOFError
    audio = rr.Audio(pcm, origin, origin + timedelta(microseconds=round(frames * 62.5)))
    stats = rr._generation(audio, None)
    npu.synchronize()
    started = time.monotonic()
    try:
        turns = rr._speech(audio, model, stats)
        segments = [
            {
                "first_frame": round(t.start * RATE),
                "after_frame": min(frames, round(t.end * RATE)),
                "speaker": t.speaker,
                "text": t.text,
            }
            for t in turns
        ]
        status = "complete" if segments else "empty"
    except rr.Incomplete:
        status = "partial"
        segments = []
    npu.synchronize()
    return {
        "index": index,
        "status": status,
        "segments": segments,
        "inference_ms": round(1000 * (time.monotonic() - started)),
        "tokens": stats.tokens,
        "allocated_mib": int(npu.max_memory_allocated() / 2**20),
        "reserved_mib": int(npu.max_memory_reserved() / 2**20),
    }


if __name__ == "__main__":
    # Native runtime diagnostics must not become part of the protocol.
    with os.fdopen(os.dup(1), "wb") as channel:
        os.dup2(2, 1)
        serve(channel)
