"""Generic task worker for the isolated preview's eight preset synthetic clips."""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path

from ear_adapter.recording_intake import RecordingIntake
from ear_contracts import SemanticRecord, is_id
from ear_module_sdk import ModuleContext
from ear_module_sdk.tasks import ModuleTaskCompletionUnknown, ModuleTaskError
from ear_storage_client import Query, TimeRange
from ear_storage_client.protocol import Reader
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.remote_errors import ServiceUnavailable
from flow_worker import Settings, clip_status, enqueue, spool_lock

MODULE_ID = "recording_demo"
SCRIPT = Path(__file__).resolve()
FLOW = SCRIPT.with_name("flow_worker.py")
CONFIG_FILE = Path("/run/preview-flow/lane.json")
TOKEN_FILE = Path("/run/secrets/interaction_caller_token")
TASKS_ORIGIN = "http://api:8086"
TASKS_HOST = "127.0.0.1:18286"
CLIPS = tuple(f"clip-{n}" for n in range(101, 109))
# The SDK's 120-second claim has room for both transport calls and scheduling.
TASK_SECONDS = 80


def tasks_origin() -> str:
    origin = os.environ.get("PREVIEW_TASKS_ORIGIN", TASKS_ORIGIN)
    if origin != TASKS_ORIGIN:
        raise ValueError("invalid preview tasks origin")
    return origin


def read_token(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) not in {0o400, 0o600}
            or info.st_size != 43
        ):
            raise ValueError("invalid recording demo token file")
        raw = stream.read(44)
    if re.fullmatch(rb"[A-Za-z0-9_-]{43}", raw) is None:
        raise ValueError("invalid recording demo token")
    return raw.decode("ascii")


def fixture_clip(payload: dict) -> str:
    fixture = payload.get("fixture")
    if payload.keys() != {"fixture"} or type(fixture) is not int or not 1 <= fixture <= len(CLIPS):
        raise ValueError("invalid recording demo fixture")
    return CLIPS[fixture - 1]


def note_id(reader: Reader, feedback_id: str, window: TimeRange) -> str | None:
    runs = reader.query(Query("extraction_run", where={"root_feedback_id": feedback_id}, limit=2))
    if len(runs.items) > 1 or runs.next_cursor is not None:
        raise RuntimeError("ambiguous recording demo run")
    if not runs.items:
        return None
    run = runs.items[0]
    status = run.payload["status"]
    if status in {"failed", "blocked"}:
        raise RuntimeError("recording demo extraction did not succeed")
    if status != "succeeded":
        return None
    # A successful intake/run alone does not mean a note was saved. Require a
    # current, non-empty artifact with the same causal root, run and exact window.
    artifacts = reader.query(Query("artifact", time=window, limit=8))
    ids = [
        row.id
        for row in artifacts.items
        if isinstance(row, SemanticRecord)
        and not row.superseded
        and row.root_feedback_id == feedback_id
        and row.payload.get("run_id") == run.id
        and row.payload.get("source") == "automatic"
        and (row.event_start, row.event_end) == (window.start, window.end)
        and isinstance(body := row.payload.get("body_md"), str)
        and body.strip()
    ]
    if len(ids) != 1 or artifacts.next_cursor is not None:
        raise RuntimeError("recording demo note missing or ambiguous")
    return ids[0]


def run_fixture(cfg: Settings, clip: str) -> dict[str, str]:
    if clip not in CLIPS or cfg.clip_count != len(CLIPS):
        raise ValueError("invalid recording demo lane")
    sample = cfg.sample(clip)
    start, end = cfg.bounds(sample)
    window = TimeRange(start, end)
    expected_feedback = cfg.identity(f"feedback:{sample}")
    with spool_lock(cfg):
        intake = RecordingIntake(cfg.native_spool)
        receipt_id = enqueue(cfg, intake, sample)["receipt_id"]

    with RemoteStorageClient(
        cfg.feedback_token, cfg.storage_url, module="api", timeout=3
    ) as reader:
        while True:  # The caller bounds this entire child, including any spool-lock wait.
            with spool_lock(cfg):
                status = clip_status(cfg, intake, sample)
            if status["receipt_id"] != receipt_id or status["state"] in {"failed", "blocked"}:
                raise RuntimeError("recording demo intake did not succeed")
            if (
                status["state"] == "succeeded"
                and status["feedback_id"] == expected_feedback
                and is_id(status["audio_ref_id"])
            ):
                try:
                    artifact_id = note_id(reader, expected_feedback, window)
                except ServiceUnavailable:
                    artifact_id = None
                if artifact_id is not None:
                    date = start.date().isoformat()
                    return {
                        "clip": clip,
                        "date": date,
                        "status": "note_ready",
                        "feedback_id": expected_feedback,
                        "note_id": artifact_id,
                        "instructions": (
                            f"Open Activity & Notes (活动与笔记) for {start:%Y-%m-%d %H:%M} UTC. "
                            f'Open "Synthetic waveform {sample}" and read "Preview notes".'
                        ),
                    }
            time.sleep(1)


def handle(_request_id: str, payload: dict, _settings: dict, *, config: Path) -> dict:
    clip = fixture_clip(payload)
    # Fixed executable/script and a preset clip; the request cannot set a path,
    # environment, argument list, shell command, or destination.
    try:
        child = subprocess.run(
            [sys.executable, "-EB", str(SCRIPT), "_fixture", str(config), clip],
            env={},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            timeout=TASK_SECONDS,
            check=True,
        )
    except subprocess.TimeoutExpired:
        print("recording_demo: note confirmation timed out", file=sys.stderr)
        raise RuntimeError("recording demo deadline") from None
    result = json.loads(child.stdout)
    if result.get("clip") != clip or not is_id(result.get("note_id")):
        raise RuntimeError("invalid recording demo result")
    return result


@contextmanager
def lane_runner(config: Path) -> Iterator[subprocess.Popen]:
    command = [sys.executable, "-EB", str(FLOW), "--config", str(config)]
    options = {"env": {}, "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL}
    subprocess.run([*command, "init"], **options, check=True, timeout=50)
    child = subprocess.Popen([*command, "loop"], **options, start_new_session=True)
    try:
        yield child
    finally:
        child.terminate()
        try:
            child.wait(timeout=4)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()


def main() -> None:
    token, origin = read_token(TOKEN_FILE), tasks_origin()
    config = CONFIG_FILE
    if Settings.read(config).clip_count != len(CLIPS):
        raise ValueError("recording demo requires eight fixtures")
    with (
        ModuleContext.connect(
            MODULE_ID,
            interaction_caller_url=origin,
            interaction_caller_token=token,
            interaction_caller_host=TASKS_HOST,
        ) as ctx,
        lane_runner(config) as lane,
    ):
        tasks = ctx.tasks
        if tasks is None:
            raise RuntimeError("missing recording demo task binding")
        handler = partial(handle, config=config)
        while lane.poll() is None:
            try:
                if tasks.run_once(handler) is None:
                    time.sleep(0.5)
            except ModuleTaskCompletionUnknown:
                # Do not retry the handler or replay a claim. The API owns expiry.
                print("recording_demo: task completion unconfirmed", file=sys.stderr)
                time.sleep(2)
            except ModuleTaskError:
                time.sleep(2)
        raise RuntimeError("recording demo lane stopped")


def _stop(_signum: int, _frame: object) -> None:
    raise SystemExit(0)


if __name__ == "__main__":
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    try:
        if len(sys.argv) == 4 and sys.argv[1] == "_fixture":
            print(json.dumps(run_fixture(Settings.read(Path(sys.argv[2])), sys.argv[3])))
        elif len(sys.argv) == 1:
            signal.signal(signal.SIGTERM, _stop)
            signal.signal(signal.SIGINT, _stop)
            main()
        else:
            raise ValueError("invalid recording demo invocation")
    except Exception as exc:
        print(f"recording_demo: {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
