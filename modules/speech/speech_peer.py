"""One bounded speech slot; private, opt-in reuse within a single policy generation. No service URLs or retry fallback."""

import asyncio
import hashlib
import json
import os
import re
import secrets
import stat
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any, cast

if __package__:
    from .audio_decoder import Segment
    from .speech_contract import (
        FIXTURE,
        MAX_BATCH,
        MAX_ROWS,
        MODEL,
        RESIDENT,
        candidate,
        validate,
    )
else:  # Tenon 独立交付包保留原有扁平布局。
    from audio_decoder import Segment
    from speech_contract import (
        FIXTURE,
        MAX_BATCH,
        MAX_ROWS,
        MODEL,
        RESIDENT,
        candidate,
        validate,
    )


def pin(path: Path, model: str, *, resident: bool = False) -> dict[str, str]:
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
            **({"mode": RESIDENT} if resident else {}),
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
    try:
        value = json.loads(line.decode("utf-8"), object_pairs_hook=unique)
    except RecursionError:
        raise ValueError("nested reply") from None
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


IDLE_SECONDS = 30.0
MAX_BATCHES = 16
READY_TIMEOUT = 60.0
WINDOW_TIMEOUT = 60.0
CLOSE_TIMEOUT = 8.0
Admit = Callable[[int, bool], Awaitable[None]]


async def launch(path: Path, scratch: Path) -> asyncio.subprocess.Process:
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
    return spawn.result()


class SpeechSlot:
    """Owned by one Tenon module. No model routing or retry inside an attempt."""

    def __init__(self, worker: dict[str, str], scratch: Path):
        self.worker = dict(worker)
        self.scratch = scratch
        self.resident = "mode" in worker
        self._process: asyncio.subprocess.Process | None = None
        self._scope: str | None = None
        self._batches = 0
        self._idle: asyncio.TimerHandle | None = None
        self._lock = asyncio.Lock()

    def _expire(self) -> None:
        # No background task holding PCM or transcripts. asyncio reaps child exits.
        if self._process is not None and self._process.returncode is None:
            try:
                self._process.kill()
            except ProcessLookupError:
                pass
        self._scope = None

    async def _discard(self) -> None:
        if self._idle:
            self._idle.cancel()
            self._idle = None
        if self._process is not None:
            await stop(self._process)
            self._process = None
        self._scope = None
        self._batches = 0

    async def close(self) -> None:
        async with self._lock:
            await self._discard()

    async def run(
        self,
        parts: list[Segment],
        start: datetime,
        admit: Admit,
        scope: str | None = None,
    ) -> list[dict[str, Any]]:
        async with self._lock:
            try:
                return await self._run(parts, start, admit, scope)
            except BaseException:
                await self._discard()
                raise

    async def _run(
        self, parts: list[Segment], start: datetime, admit: Admit, scope: str | None
    ) -> list[dict[str, Any]]:
        if self.resident:
            if not isinstance(scope, str) or not re.fullmatch("[a-f0-9]{64}", scope):
                raise ValueError("missing policy scope")
        elif scope is not None:
            raise ValueError("unexpected policy scope")
        model = self.worker["model"]
        path = Path(self.worker["path"])
        if (
            await asyncio.to_thread(pin, path, model, resident=self.resident)
            != self.worker
        ):
            raise ValueError("worker identity changed")
        if not 1 <= len(parts) <= 2:
            raise ValueError("invalid window count")
        if self._process is not None and (
            self._scope != scope
            or self._process.returncode is not None
            or self._idle is None
            or asyncio.get_running_loop().time() >= self._idle.when()
        ):
            await self._discard()
        if self._idle:
            self._idle.cancel()
            self._idle = None
        if self._process is None:
            async with asyncio.timeout(READY_TIMEOUT):
                self._process = await launch(path, self.scratch)
                assert self._process.stdout
                hello = await receive(self._process.stdout)
                if hello.get("model") != model or hello.get("ready") is not True:
                    raise ValueError("invalid handshake")
                if self.resident and hello.get("protocol") != RESIDENT:
                    raise ValueError("incompatible speech protocol")
            self._scope = scope
        process = self._process
        reader = process.stdout
        writer = process.stdin
        assert reader and writer
        batch = secrets.token_hex(16) if self.resident else None
        rows: list[dict[str, Any]] = []
        voiced: list[bool] = []
        peer_index = 0
        for index, part in enumerate(parts):
            frames = part.after_frame - part.first_frame
            if not 16000 <= frames <= 480000 or len(part.pcm_s16le) != 2 * frames:
                raise ValueError
            active = bool(part.pcm_s16le.strip(b"\0"))
            await admit(index, active)
            voiced.append(active)
            if not active:
                continue
            header: dict[str, Any] = {"index": peer_index, "frames": frames}
            if batch is not None:
                header["batch"] = batch
            async with asyncio.timeout(WINDOW_TIMEOUT):
                writer.write(json.dumps(header).encode() + b"\n")
                writer.write(part.pcm_s16le)
                await writer.drain()
                response = await receive(reader)
            if (
                type(response.get("index")) is not int
                or response["index"] != peer_index
                or response.get("batch") != batch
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
            # 首窗自身的顺序、重复项和总量也要在向对端交付下一窗之前检查。
            if index + 1 < len(parts):
                validate(rows, start, model, part.after_frame, voiced)
            peer_index += 1
        validate(rows, start, model, parts[-1].after_frame, voiced)
        self._batches += 1
        async with asyncio.timeout(CLOSE_TIMEOUT):
            if batch is not None:
                # Fresh challenge prevents a queued window reply from serving as reset.
                finish = {
                    "finish": batch,
                    "count": peer_index,
                    "seal": secrets.token_hex(16),
                }
                writer.write(json.dumps(finish).encode() + b"\n")
                await writer.drain()
                ack = await receive(reader)
                if ack != {"released": batch, "seal": finish["seal"]}:
                    raise ValueError("missing reset")
            if not self.resident or self._batches >= MAX_BATCHES:
                writer.close()
                if await reader.read(1) or await process.wait() != 0:
                    raise ValueError("unclean speech exit")
                await self._discard()
            else:
                self._idle = asyncio.get_running_loop().call_later(
                    IDLE_SECONDS, self._expire
                )
        return rows


async def transcribe(
    worker: dict[str, str],
    scratch: Path,
    parts: list[Segment],
    start: datetime,
    admit: Admit,
) -> list[dict[str, Any]]:
    """Existing one-shot helper. It cannot acquire a resident scope."""
    return await SpeechSlot(worker, scratch).run(parts, start, admit)
