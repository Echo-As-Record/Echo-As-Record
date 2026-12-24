"""One explicit, bounded speech subprocess per attempt. No service URLs or retry fallback."""

import asyncio
import hashlib
import json
import os
import stat
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from audio_decoder import Segment
from speech_contract import FIXTURE, MAX_BATCH, MAX_ROWS, MODEL, candidate, validate


def pin(path: Path, model: str) -> dict[str, str]:
    info = path.lstat()
    if (
        model not in (MODEL, FIXTURE)
        or not path.is_absolute()
        or path.resolve() != path
        or not stat.S_ISREG(info.st_mode)
        or info.st_mode & 0o6022
        or not os.access(path, os.X_OK)
    ):
        raise ValueError("invalid trusted worker")
    with path.open("rb") as f:
        return {
            "path": str(path),
            "sha256": hashlib.file_digest(f, "sha256").hexdigest(),
            "model": model,
        }


def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError
    return value


async def receive(reader: asyncio.StreamReader) -> dict[str, Any]:
    line = await reader.readline()
    if len(line) > MAX_BATCH or not line.endswith(b"\n") or b"\r" in line:
        raise ValueError
    value = json.loads(line.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise TypeError
    return cast(dict[str, Any], value)


async def stop(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    if process.stdin:
        process.stdin.close()
    # Drain unread buffered output after killing the single trusted child; never retain it.
    if process.stdout:
        while await process.stdout.read(65536):
            pass
    await process.wait()


async def transcribe(
    worker: dict[str, str],
    scratch: Path,
    parts: list[Segment],
    start: datetime,
    admit: Callable[[int, bool], Awaitable[None]],
) -> list[dict[str, Any]]:
    model = worker["model"]
    path = Path(worker["path"])
    if await asyncio.to_thread(pin, path, model) != worker:
        raise ValueError("worker identity changed")
    rows: list[dict[str, Any]] = []
    voiced: list[bool] = []
    spawn = asyncio.create_task(
        asyncio.create_subprocess_exec(
            str(path),
            cwd=scratch,
            env={},
            close_fds=True,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=MAX_BATCH,
        )
    )
    try:
        await asyncio.wait((spawn,))
    except asyncio.CancelledError:
        await stop(await spawn)
        raise
    process = spawn.result()
    try:
        reader = process.stdout
        writer = process.stdin
        assert reader and writer
        async with asyncio.timeout(60):
            hello = await receive(reader)
            if hello.get("model") != model or hello.get("ready") is not True:
                raise ValueError
        peer_index = 0
        for index, part in enumerate(parts):
            frames = part.after_frame - part.first_frame
            if len(part.pcm_s16le) != 2 * frames:
                raise ValueError
            active = bool(part.pcm_s16le.strip(b"\0"))
            await admit(index, active)
            voiced.append(active)
            if not active:
                continue
            async with asyncio.timeout(60):
                writer.write(
                    json.dumps({"index": peer_index, "frames": frames}).encode() + b"\n"
                )
                writer.write(part.pcm_s16le)
                await writer.drain()
                response = await receive(reader)
            if (
                type(response.get("index")) is not int
                or response["index"] != peer_index
                or response.get("status") != "complete"
                or not isinstance(response.get("segments"), list)
            ):
                raise ValueError("incomplete speech reply")
            turns = cast(list[dict[str, Any]], response["segments"])
            if not turns or len(rows) + len(turns) > MAX_ROWS:
                raise ValueError
            for turn in turns:
                rows.append(
                    candidate(
                        start, model, index, (part.first_frame, part.after_frame), turn
                    )
                )
            peer_index += 1
        async with asyncio.timeout(8):
            writer.close()
            if await reader.read(1) or await process.wait() != 0:
                raise ValueError("unclean speech exit")
        validate(rows, start, model, parts[-1].after_frame, voiced)
        return rows
    finally:
        await stop(process)
