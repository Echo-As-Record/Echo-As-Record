"""Real host runner and installed worker; only disposable spools, loopback and WAV stubs."""

from __future__ import annotations

import gzip
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
import wave
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from ear_adapter.recording_intake import RecordingIntake
from ear_api.account_module_controls import AccountModuleControls, ModulePreference
from ear_api.module_manifests import discover_installed_modules
from ear_api.private_settings import PrivateSettingsFile
from ear_contracts.sequential import SequentialRecord
from ear_storage_client import MemoryStorage, Query
from ear_storage_client.wire import decode_request, encode_result

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    from recording_slot import Result, dispatch
finally:
    sys.path.pop(0)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux native worker")
RECORDING = "recording_upload"
START = "2026-01-02T00:00:00Z"
MODEL = r"""
import io, json, sys, wave
with wave.open(io.BytesIO(sys.stdin.buffer.read())) as audio:
    assert audio.getparams()[:4] == (1, 2, 16000, 32000)
    pcm = audio.readframes(32000)
sample = int.from_bytes(pcm[:2], 'little')
assert sample in (101, 102, 202) and pcm == pcm[:2] * 32000
_, start, _, end = sys.argv[1:]
chunk = dict(audio_chunk_id='c', started_at=start, ended_at=end, model_version='fixture')
segment = dict(chunk, speech_segment_id='s', diarization_scope_id='c', local_speaker_id='l',
               original_text=f'synthetic {sample}', language='en', overlap=False)
speaker = dict(resolution_id='r', diarization_scope_id='c', local_speaker_id='l',
               evidence_segment_ids=['s'], sample_quality=None, embedding=None)
print(json.dumps(dict(status='complete', asr=dict(status='complete', chunks=[chunk],
                     segments=[segment]), speakers=[speaker], ambient=[])))
"""


def private(path: Path) -> Path:
    path.mkdir(mode=0o700)
    return path


def write(path: Path, data: dict) -> None:
    path.touch(mode=0o600, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))


class Publisher:
    def __init__(self, token: str):
        self.token = token
        self.origin = ""
        self.store = MemoryStorage().client("adapter")
        self.requests: list[tuple[str, str]] = []
        self.at_identity: Callable[[], None] = lambda: None
        self.at_write: Callable[[], None] = lambda: None
        self.lost_receipt = False

    @contextmanager
    def serve(self):
        pub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def respond(self, code: int, data: str):
                body = data.encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if (
                    self.path != "/v1/recording-publish/identity"
                    or self.headers.get("Authorization") != "Bearer " + pub.token
                ):
                    return self.respond(403, "{}")
                pub.requests.append(("identity", ""))
                pub.at_identity()
                return self.respond(200, '{"codec":1,"scope":"recording_publish"}')

            def do_POST(self):
                if (
                    self.path != "/v1/batches"
                    or self.headers.get("Authorization") != "Bearer " + pub.token
                ):
                    return self.respond(403, "{}")
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                pub.requests.append(("write", data.pop("request_id")))
                pub.at_write()
                ops, context = decode_request(json.dumps(data))
                result = pub.store.write(ops, context)
                assert result.ok
                if pub.lost_receipt:
                    return self.respond(503, "{}")
                return self.respond(200, encode_result(result))

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            self.origin = f"http://127.0.0.1:{server.server_port}"
            thread = threading.Thread(target=server.serve_forever, args=(0.02,))
            thread.start()
            try:
                yield self
            finally:
                server.shutdown()
                thread.join(5)

    def texts(self) -> set[str]:
        return {row.payload["text"] for row in self.store.query(Query("transcript_segment")).items}


@dataclass
class Lane:
    path: Path
    control: AccountModuleControls
    intake: RecordingIntake
    publisher: Publisher

    def toggle(self, enabled: bool, revision: int = 1):
        self.control.update(
            RECORDING, ModulePreference(enabled=enabled, expected_revision=revision), operator=False
        )

    def job(self, sample: int) -> str:
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as audio:
            audio.setparams((1, 2, 16000, 32000, "NONE", "not compressed"))
            audio.writeframes(sample.to_bytes(2, "little") * 32000)
        return self.intake.accept(
            io.BytesIO(buffer.getvalue()),
            collection_channel_id="fixture:recording",
            source="synthetic",
            source_id=None,
            started_at=START,
            media_type="audio/wav",
        ).id

    def state(self, job: str):
        row = self.intake.get(job)
        assert row is not None
        return row["state"]

    def attempts(self, job: str) -> int:
        row = self.intake.get(job)
        assert row is not None
        attempts = row["attempts"]
        assert isinstance(attempts, int)
        return attempts

    @property
    def projection(self) -> Path:
        return self.path / "worker-policy" / "module-center-state.json"


@dataclass
class Host:
    root: Path
    controls: Path
    a: Lane
    b: Lane

    def command(self, *args: str) -> list:
        return [sys.executable, "-B", HERE / "recording_slot.py", "--root", self.root, *args]

    def call(self, *args: str) -> dict:
        child = subprocess.run(
            self.command(*args),
            env={},
            capture_output=True,
            timeout=20,
            check=False,
        )
        assert not child.stderr
        return json.loads(child.stdout)

    @contextmanager
    def start(self):
        with subprocess.Popen(
            self.command("--once"),
            env={},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as child:
            try:
                yield child
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.communicate(timeout=20)


@pytest.fixture
def host(tmp_path: Path):
    root, controls = (private(tmp_path / name) for name in ("scheduler", "controls"))
    private(root / "slot")
    write(root / "recording-slot.json", {"lanes": ["B", "A"]})
    recognizer = tmp_path / "synthetic.py"
    recognizer.write_text(MODEL)
    catalog = discover_installed_modules()
    with ExitStack() as stack:
        lanes = []
        for name in ("A", "B"):
            path = private(root / name)
            for directory in ("spool", "scratch", "worker-policy"):
                private(path / directory)
            write(path / "runtime.json", {"subject": name, "policy_root": str(controls)})
            publisher = stack.enter_context(Publisher(name * 43).serve())
            write(
                path / "recording.json",
                {
                    "spool_root": str(path / "spool"),
                    "scratch_dir": str(path / "scratch"),
                    "module_state_dir": str(path / "worker-policy"),
                    "offline_isolated": True,
                    "adapter_version": "ear-native/0.1.0+slot-fixture",
                    "storage_url": publisher.origin,
                    "storage_token": publisher.token,
                    "launcher_argv": [sys.executable, "-I", "-B", str(recognizer)],
                    "ffmpeg_path": sys.executable,
                    "ffprobe_path": sys.executable,
                },
            )
            armed = subprocess.run(
                [
                    Path(sys.executable).with_name("ear-native-worker"),
                    "--arm-new-uploads",
                    path / "spool",
                ],
                env={},
                timeout=10,
                capture_output=True,
                check=True,
            )
            assert json.loads(armed.stdout)["status"] == "armed"
            lanes.append(
                Lane(
                    path,
                    AccountModuleControls(controls, name, catalog),
                    RecordingIntake(path / "spool"),
                    publisher,
                )
            )
        session = Host(root, controls, *lanes)
        assert session.call("--init") == {"status": "initialized"}
        yield session


def test_real_cli_round_robin_one_claim_and_drained(host: Host):
    a, b = host.a, host.b
    a.toggle(True)
    b.toggle(True)
    first, last, middle = a.job(101), a.job(102), b.job(202)
    assert host.call("--once") == {"status": "published", "lane": "A"}
    assert (a.state(first), a.state(last), b.state(middle)) == ("succeeded", "queued", "queued")
    assert host.call("--once") == {"status": "published", "lane": "B"}
    assert host.call("--once") == {"status": "published", "lane": "A"}
    # A Context does not qualify as a recording task either.
    b.intake.accept(
        io.BytesIO(gzip.compress(b'{"synthetic":true}\n')),
        collection_channel_id="fixture:recording",
        source="synthetic",
        source_id=None,
        started_at=START,
        media_type="application/gzip",
        kind="context",
    )
    assert host.call("--once") == {"status": "idle", "lane": "B"}
    assert a.publisher.texts() == {"synthetic 101", "synthetic 102"}
    assert b.publisher.texts() == {"synthetic 202"}
    assert [job for kind, job in a.publisher.requests if kind == "write"] == [first, last]
    assert [job for kind, job in b.publisher.requests if kind == "write"] == [middle]


def test_scheduled_placement_is_frozen_through_real_native_publication(host: Host, tmp_path):
    a = host.a
    a.toggle(True)
    shim = tmp_path / "fixture-recognizer"
    shim.write_text(
        f"#!{sys.executable} -I\n"
        + MODEL.replace(
            "_, start, _, end = sys.argv[1:]",
            "flag, placement, _, start, _, end = sys.argv[1:]\nassert flag == '--ear-placement'",
        ).replace("f'synthetic {sample}'", "f'{placement} {sample}'")
    )
    shim.chmod(0o700)
    config = a.path / "recording.json"
    write(
        config,
        json.loads(config.read_bytes()) | {"launcher_argv": [str(shim), "--ear-task-settings"]},
    )
    cpu = {
        "moss_device": "cpu",
        "ecapa_device": "cpu",
        "panns_device": "cpu",
        "resident": True,
        "split_threshold": 1.0,
        "auto_process": True,
        "speech_enabled": True,
        "ambient_enabled": True,
        "speech_auto_process": True,
        "ambient_auto_process": True,
        "dynamic_tokens": False,
        "tokens_per_second": 24,
        "max_new_tokens": 512,
    }
    first = a.job(101)

    def switch_at_preflight():
        a.control.update(
            RECORDING,
            ModulePreference(enabled=True, expected_revision=1, values=cpu),
            operator=True,
        )
        a.publisher.at_identity = lambda: None

    a.publisher.at_identity = switch_at_preflight
    assert host.call("--once") == {"status": "published", "lane": "A"}
    second = a.job(102)
    assert host.call("--once") == {"status": "published", "lane": "A"}
    assert (a.state(first), a.state(second)) == ("succeeded", "succeeded")
    segments = a.publisher.store.query(Query("transcript_segment")).items
    published = set()
    for row in segments:
        assert isinstance(row, SequentialRecord)
        published.add((row.payload["text"], row.preprocessor_id, row.preprocessor_version))
    assert published == {
        ("cuda-cpu-cpu 101", "recording", "0.1.0+slot-fixture.g1.a2.cuda-cpu-cpu"),
        ("cpu-cpu-cpu 102", "recording", "0.1.0+slot-fixture.g2.a2.cpu-cpu-cpu"),
    }


def test_worker_config_is_pinned_and_disabled_before_claim_is_refused(host: Host):
    a = host.a
    a.toggle(True)
    first, second = a.job(101), a.job(102)
    config = a.path / "recording.json"
    previous = config.read_bytes()

    def mutate_config() -> None:
        config.write_text("invalid after worker startup")

    a.publisher.at_identity = mutate_config
    assert host.call("--once") == {"status": "published", "lane": "A"}
    assert (a.state(first), a.state(second)) == ("succeeded", "queued")
    assert host.call("--once")["status"] == "refresh_unavailable"
    config.write_bytes(previous)
    a.publisher.at_identity = lambda: a.toggle(False, revision=2)
    assert host.call("--once") == {"status": "refused", "lane": "A"}
    assert a.attempts(second) == 0
    assert host.call("--once") == {"status": "no_enabled_lane"}
    assert [kind for kind, _ in a.publisher.requests] == ["identity", "write", "identity"]


@pytest.mark.parametrize("failure", ["source", "target"])
def test_failed_refresh_refuses_even_with_stale_enabled_projection(
    host: Host, monkeypatch, failure
):
    a, b = host.a, host.b
    a.toggle(True)
    b.toggle(True)
    jobs = a.job(101), b.job(202)
    if failure == "source":

        def corrupt_source() -> None:
            (host.controls / "account-A.json").write_text("bad")

        a.publisher.at_identity = corrupt_source
    else:
        # Failure after initial successful projection: even withdrawing the old
        # latch fails. Nothing in the worker sees a changed bit; only host denies.
        stale = threading.Event()
        a.publisher.at_identity = stale.set
        publish, unlink = PrivateSettingsFile.write, os.unlink

        def broken_publish(self, directory, data):
            if stale.is_set() and self.path == a.projection:
                raise OSError("simulated unwritable target")
            publish(self, directory, data)

        def broken_unlink(path, *args, **kwargs):
            if stale.is_set() and path == a.projection.name:
                raise OSError("simulated unwritable target")
            unlink(path, *args, **kwargs)

        monkeypatch.setattr(PrivateSettingsFile, "write", broken_publish)
        monkeypatch.setattr(os, "unlink", broken_unlink)
    assert dispatch(host.root) == Result("refused", "A")
    assert json.loads(a.projection.read_bytes())["recording_upload_enabled"] == (
        failure == "target"
    )
    assert dispatch(host.root) == Result("refresh_unavailable", "A")
    assert a.publisher.requests == [("identity", "")]
    assert not b.publisher.requests
    assert (a.attempts(jobs[0]), b.attempts(jobs[1])) == (0, 0)


@pytest.mark.parametrize("stage", ["preflight", "publication"])
def test_sigterm_refuses_or_drains_without_cancelling(host: Host, stage: str):
    a = host.a
    a.toggle(True)
    first, queued = a.job(101), a.job(102)
    entered, release = threading.Event(), threading.Event()

    def pause():
        entered.set()
        assert release.wait(10)

    if stage == "preflight":
        a.publisher.at_identity = pause
    else:
        a.publisher.at_write = pause
    with host.start() as child:
        try:
            assert entered.wait(10)
            assert host.call("--once") == {"status": "slot_busy"}
            child.send_signal(signal.SIGTERM)
            if stage == "publication":
                a.toggle(False, revision=2)
                assert a.state(first) == "committing"
            assert child.poll() is None
        finally:
            release.set()
        out, err = child.communicate(timeout=15)
        assert not err
    assert a.state(queued) == "queued"
    if stage == "preflight":
        assert json.loads(out) == {"status": "refused", "lane": "A"}
        assert a.attempts(first) == 0
        assert a.publisher.requests == [("identity", "")]
    else:
        assert json.loads(out) == {"status": "published", "lane": "A"}
        assert a.state(first) == "succeeded"
        assert host.call("--once") == {"status": "no_enabled_lane"}


def test_unknown_storage_receipt_holds_slot_and_does_not_replay(host: Host):
    a, b = host.a, host.b
    a.toggle(True)
    b.toggle(True)
    first, peer = a.job(101), b.job(202)
    a.publisher.lost_receipt = True
    result = host.call("--once")
    assert result["status"] == "commit_unknown" and result["lane"] == "A"
    assert a.intake.get(first) == dict(
        id=first, state="blocked", attempts=1, error="commit_unknown"
    )
    assert host.call("--once") == {"status": "slot_held", "lane": "A", "token": result["token"]}
    assert host.call("--resolve", "bad-token") == {"status": "unavailable"}
    assert b.state(peer) == "queued"
    # Synthetic reconciliation: the request did land, and the old child exited.
    assert a.publisher.texts() == {"synthetic 101"}
    assert host.call("--resolve", result["token"]) == {"status": "resolved"}
    assert host.call("--once") == {"status": "published", "lane": "B"}
    assert host.call("--once") == {"status": "idle", "lane": "A"}
    assert [job for kind, job in a.publisher.requests if kind == "write"] == [first]


@pytest.mark.parametrize(
    "key", ["spool_root", "scratch_dir", "module_state_dir", "storage_token", "storage_url"]
)
def test_cross_lane_bindings_are_refused_before_worker_launch(host: Host, key: str):
    a, b = host.a, host.b
    a.toggle(True)
    b.toggle(True)
    a_path = a.path / "recording.json"
    config = json.loads(a_path.read_bytes())
    config[key] = json.loads((b.path / a_path.name).read_bytes())[key]
    write(a_path, config)
    assert host.call("--once")["status"] == "refresh_unavailable"
    assert not a.publisher.requests and not b.publisher.requests


def test_parent_death_keeps_pending_while_admitted_worker_drains(host: Host):
    a, b = host.a, host.b
    a.toggle(True)
    b.toggle(True)
    first, peer = a.job(101), b.job(202)
    entered, release = threading.Event(), threading.Event()

    def pause():
        entered.set()
        assert release.wait(10)

    a.publisher.at_write = pause
    with host.start() as child:
        try:
            assert entered.wait(10)
            child.kill()
            assert child.wait(5) == -signal.SIGKILL
            assert a.state(first) == "committing"
            result = host.call("--once")
            assert result["status"] == "slot_held" and result["lane"] == "A"
            assert not b.publisher.requests and b.state(peer) == "queued"
        finally:
            release.set()
    # The worker has no runner left to read the receipt, but does finish the DB
    # transaction. That alone cannot resolve the persisted slot claim.
    deadline = time.monotonic() + 5
    while a.state(first) == "committing" and time.monotonic() < deadline:
        time.sleep(0.02)
    assert a.state(first) == "succeeded"
    assert host.call("--pending") == result
    assert [job for kind, job in a.publisher.requests if kind == "write"] == [first]
