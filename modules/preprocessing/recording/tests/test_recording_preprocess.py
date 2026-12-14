"""Private spool through real native conversion and SDK, with synthetic media/model."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import wave
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from ear_adapter import module_runtime as module
from ear_adapter import native_worker_cli as cli
from ear_adapter.recording_intake import (
    SPLIT_SETTINGS_KEY,
    CutoverRequired,
    IntakeStorageError,
    PublicationRejected,
    RecordingIntake,
)
from ear_contracts import DataChanged
from ear_contracts.source_material import Material
from ear_materials import Inbox, Policy, Route
from ear_module_sdk.lifecycle import ModuleContext
from ear_storage_client import MemoryStorage, Query
from ear_storage_client.wire import decode_request, encode_result

_START = "2026-01-02T00:00:00Z"
_MODEL = """
import io, json, sys, wave
from pathlib import Path
log, _, start, _, end = sys.argv[1:]
with wave.open(io.BytesIO(sys.stdin.buffer.read())) as audio:
    assert audio.getparams()[:4] == (1, 2, 16000, 32000)
    assert len(audio.readframes(32000)) == 64000
with Path(log).open('a') as calls:
    print('synthetic', file=calls)
chunk = dict(audio_chunk_id='c', started_at=start, ended_at=end, model_version='fixture')
segment = dict(chunk, speech_segment_id='s', diarization_scope_id='c', local_speaker_id='l',
               original_text='synthetic speech', language=None, overlap=False)
speaker = dict(resolution_id='r', diarization_scope_id='c', local_speaker_id='l',
               evidence_segment_ids=['s'], sample_quality=0.9,
               embedding=dict(model_version='fixture', shape=[192], dtype='float32',
                              values=[1.0] + [0.0] * 191,
                              provenance=dict(preprocessing='ear-speaker-concat-pcm16-mono16k-v1',
                                              normalization='l2', speech_segment_ids=['s'])))
ambient = dict(audio_event_id='a', started_at=start, ended_at=end, model_version='fixture',
               taxonomy='audioset-527', original_label='synthetic tone')
print(json.dumps(dict(status='complete', asr=dict(status='complete', chunks=[chunk],
                      segments=[segment]), speakers=[speaker], ambient=[ambient])))
"""


def _wav(sample: int) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setparams((1, 2, 16000, 32000, "NONE", "not compressed"))
        wav.writeframes(sample.to_bytes(2, "little") * 32000)
    return out.getvalue()


def _upload(intake: RecordingIntake, sample: int, *, start: str = _START):
    return intake.accept(
        io.BytesIO(_wav(sample)),
        collection_channel_id="synthetic:worker",
        source="test",
        source_id=None,
        started_at=start,
        media_type="audio/wav",
    )


def test_cutover_excludes_previous_claims_and_resumes_only_new_ones(tmp_path: Path):
    intake = RecordingIntake(tmp_path / "spool")
    old = _upload(intake, 1)
    previously_committing = _upload(intake, 2)
    # Simulate a pre-cutover version of the spool with an abandoned write.
    with intake._db(write=True) as db:
        db.execute("UPDATE jobs SET state='committing' WHERE id=?", (previously_committing.id,))
    with pytest.raises(CutoverRequired), intake.worker():
        pytest.fail("unarmed worker opened")
    intake.arm_new_uploads()
    new = _upload(intake, 3, start="2000-01-01T00:00:00Z")  # capture time is not a gate
    duplicate = _upload(intake, 1)
    assert duplicate.duplicate and duplicate.id == old.id
    reopened = RecordingIntake(intake.root)
    reopened.arm_new_uploads()  # Never advances the watermark.
    with reopened.worker() as worker:
        claim = worker.claim()
        assert claim and claim.id == new.id
        worker.save_result(claim, {"private": "persisted"})
    calls = []

    def publish(job, result):
        assert result == {"private": "persisted"} and job.id == new.id
        calls.append(job.attempt)

    with reopened.worker() as worker:
        assert worker.run_one(lambda *_: pytest.fail("prepared twice"), publish)
        assert not worker.run_one(lambda *_: pytest.fail("claimed old job"), publish)
    assert calls == [2]
    assert reopened.get(old.id) == dict(id=old.id, state="queued", error=None, attempts=0)
    assert reopened.get(previously_committing.id) == dict(
        id=previously_committing.id, state="committing", error=None, attempts=0
    )
    assert reopened.published_audio_ref_id(old.id) is None


@pytest.mark.skipif(sys.platform != "linux", reason="Linux recognition worker")
@pytest.mark.parametrize("receipt_lost", [False, True])
def test_cli_audio_outputs_and_no_replay_after_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    receipt_lost: bool,
):
    intake = RecordingIntake(tmp_path / "spool")
    old = _upload(intake, 1)
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    model, calls = tmp_path / "model.py", tmp_path / "calls"
    model.write_text(_MODEL)
    config = tmp_path / "config.json"
    config.touch(mode=0o600)
    config.write_text(
        json.dumps(
            {
                "spool_root": str(intake.root),
                "scratch_dir": str(scratch),
                "adapter_version": "ear-native/0.1.0+synthetic",
                "offline_isolated": True,
                "launcher_argv": [sys.executable, "-I", "-B", str(model), str(calls)],
                "ffmpeg_path": sys.executable,
                "ffprobe_path": sys.executable,  # not used for WAV
                "storage_url": "http://127.0.0.1:1",
                "storage_token": "s" * 43,
            }
        )
    )

    def command(args, status, code=0):
        assert cli.main(args) == code
        output = capsys.readouterr()
        assert not output.err and str(tmp_path) not in output.out
        assert json.loads(output.out)["status"] == status

    args = ["--config", str(config), "--once"]
    monkeypatch.setattr(cli, "_transport", lambda: pytest.fail("contacted unarmed Storage"))
    command(args, "cutover_required", 1)
    command(["--arm-new-uploads", str(intake.root)], "armed")
    context = intake.accept(
        io.BytesIO(gzip.compress(b'{"fixture":"not audio"}\n')),
        collection_channel_id="synthetic:worker",
        source="test",
        source_id=None,
        started_at=_START,
        media_type="application/gzip",
        kind="context",
    )
    new = _upload(intake, 2)
    assert not calls.exists()
    memory = MemoryStorage()
    storage = memory.client("adapter")
    writes = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/recording-publish/identity":
            return httpx.Response(200, json={"codec": 1, "scope": "recording_publish"})
        if request.url.path == "/v1/recording-publish/receipt":
            return httpx.Response(503)
        assert request.url.path == "/v1/batches"
        wire = json.loads(request.content)
        writes.append(wire.pop("request_id"))
        assert intake.get(new.id) == dict(id=new.id, state="committing", error=None, attempts=1)
        ops, write_context = decode_request(json.dumps(wire))
        result = storage.write(ops, write_context)
        assert result.ok
        if receipt_lost:
            return httpx.Response(503, text="private diagnostic")
        return httpx.Response(200, content=encode_result(result))

    monkeypatch.setattr(cli, "_transport", lambda: httpx.MockTransport(respond))
    command(args, "processed")
    command(args, "idle")
    assert writes == [new.id] and calls.read_text().splitlines() == ["synthetic"]
    assert not list(scratch.iterdir())
    assert intake.get(old.id) == dict(id=old.id, state="queued", error=None, attempts=0)
    assert intake.get(context.id) == dict(id=context.id, state="archived", error=None, attempts=0)
    assert intake.get(new.id) == dict(
        id=new.id,
        state="blocked" if receipt_lost else "succeeded",
        attempts=1,
        error="commit_unknown" if receipt_lost else None,
    )

    (audio,) = storage.query(Query("audio_ref")).items
    assert intake.published_audio_ref_id(new.id) == (None if receipt_lost else audio.id)
    assert audio.payload["upstream"]["capture_id"] == new.id
    ref = audio.payload["file_ref"]
    raw = (intake.root / ref["path"]).read_bytes()
    assert raw == _wav(2) and ref["sha256"] == hashlib.sha256(raw).hexdigest()
    where = {"audio_ref_id": audio.id}
    (segment,) = storage.query(Query("transcript_segment", where=where)).items
    (speaker,) = storage.query(Query("local_speaker", where=where)).items
    (voiceprint,) = storage.query(Query("voiceprint", where=where)).items
    (ambient,) = storage.query(Query("ambient_sound", where=where)).items
    assert (
        segment.payload["local_speaker_id"] == voiceprint.payload["local_speaker_id"] == speaker.id
    )
    assert segment.payload["voiceprint_id"] == voiceprint.id
    assert list(voiceprint.payload["transcript_segment_ids"]) == [segment.id]
    assert segment.payload["text"] == "synthetic speech"
    assert ambient.payload["label"] == "synthetic tone"
    events = [event for event in memory.events if isinstance(event, DataChanged)]
    assert len(events) == 5 and len({event.batch_id for event in events}) == 1
    assert {event.data_type for event in events} == {
        "audio_ref",
        "transcript_segment",
        "local_speaker",
        "voiceprint",
        "ambient_sound",
    }


# The host has only an admission pipe. The synthetic subprocess replaces the
# transport, not the module's gates, native conversion, claim or publisher.
_CHILD = """
import httpx, json, sys
from ear_adapter import module_runtime as module
assert 'ear_adapter.native_worker_cli' not in sys.modules
from ear_adapter import native_worker_cli as cli
from ear_storage_client import MemoryStorage
from ear_storage_client.wire import decode_request, encode_result
storage = MemoryStorage().client('adapter')
def respond(request):
    if request.url.path == '/v1/recording-publish/identity':
        return httpx.Response(200, json={'codec': 1, 'scope': 'recording_publish'})
    assert request.url.path == '/v1/batches'
    wire = json.loads(request.content)
    wire.pop('request_id')
    ops, context = decode_request(json.dumps(wire))
    result = storage.write(ops, context)
    assert result.ok
    return httpx.Response(200, content=encode_result(result))
cli._transport = lambda: httpx.MockTransport(respond)
raise SystemExit(module.main(['--once']))
"""


def _policy(lane: Path, enabled: bool):
    policy = lane / "worker-policy" / "module-center-state.json"
    policy.touch(mode=0o600)
    policy.write_text(json.dumps({"version": 3, "recording_upload_enabled": enabled}))


@pytest.fixture
def account(tmp_path: Path):
    if sys.platform != "linux":
        pytest.skip("Requires Linux activation and isolated recognition")
    lane = tmp_path / "alice"
    lane.mkdir(mode=0o700)
    for folder in ("worker-policy", "scratch"):
        (lane / folder).mkdir(mode=0o700)
    _policy(lane, True)
    root = lane / "spool"
    assert not module.readiness(root) and not root.exists()
    module.provision(root, fresh=True)
    module.provision(root, fresh=False)
    materials = tmp_path / hashlib.sha256(b"alice").hexdigest()
    materials.mkdir(mode=0o700)
    inbox = Inbox(materials)
    model = lane / "synthetic"
    model.write_text(
        f"#!{sys.executable} -I\n"
        "import sys\nassert sys.argv[1:3] == ['--ear-placement', 'cpu-cpu-cpu']\n"
        f"sys.argv[1:3] = [{str(lane / 'calls')!r}]\n" + _MODEL
    )
    model.chmod(0o700)
    frame = {
        "version": 1,
        "subject": "alice",
        "global_revision": 5,
        "account_revision": 1,
        "global_settings": {k: "cpu" for k in ("moss_device", "ecapa_device", "panns_device")},
        "settings": {
            "spool_root": str(root),
            "module_state_dir": str(lane / "worker-policy"),
            "scratch_dir": str(lane / "scratch"),
            "offline_isolated": True,
            "adapter_version": "ear-native/0.1.0+synthetic",
            "launcher_argv": [str(model), "--ear-task-settings"],
            "ffmpeg_path": sys.executable,
            "ffprobe_path": sys.executable,
            "storage_url": "http://127.0.0.1:1",
            "storage_token": "s" * 43,
        },
    }
    return root, inbox, frame


def _phone(inbox: Inbox, i: int, *, target="speech"):
    metadata = Material.model_validate(
        dict(
            kind="recording_audio",
            version=1,
            material_id=f"clip-{i}",
            captured_at=_START,
            media_type="audio/wav",
        )
    )
    route = Route(
        source="phone:synthetic",
        kind="recording_audio",
        versions=(1,),
        target=target,
        max_bytes=100000,
    )
    return inbox.accept(route.source, metadata, io.BytesIO(_wav(i)), Policy([route]))


def _run_module(frame, expected, *, on_ready=None, grant: bytes | None = b"grant\n", code=0):
    with subprocess.Popen(
        [sys.executable, "-IBc", _CHILD],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={},
        cwd="/",
    ) as child:
        assert child.stdin and child.stdout
        try:
            child.stdin.write(json.dumps(frame).encode() + b"\n")
            child.stdin.flush()
            if on_ready is not None:
                assert select.select([child.stdout], [], [], 15)[0]
                assert child.stdout.readline() == b'{"status":"awaiting_admission"}\n'
                on_ready(child)
                if grant is None:
                    child.terminate()
                    child.wait(timeout=10)
                else:
                    child.stdin.write(grant)
                    child.stdin.flush()
            out, err = child.communicate(timeout=20)
            assert err == b""
            assert json.loads(out) == {"status": expected}
            assert child.returncode == code
        finally:
            if child.poll() is None:
                child.kill()


def test_activated_module_historical_web_and_phone_cutoffs(account):
    root, inbox, frame = account
    intake = module.open_intake(root)
    old = _upload(intake, 1)
    _run_module(frame, "cutover_required", code=1)
    module.arm(root, subject="alice")
    web = _upload(intake, 2)
    historical = _phone(inbox, 3)
    with pytest.raises(CutoverRequired):
        module.dispatch(root, subject="alice", inbox=inbox)
    module.arm(root, subject="alice", inbox=inbox)
    _phone(inbox, 4)
    module.arm(root, subject="alice", inbox=inbox)

    def dispatch(_):
        assert module.dispatch(root, subject="alice", inbox=inbox) == "dispatched"
        assert module.dispatch(root, subject="alice", inbox=inbox) == "idle"

    _run_module(frame, "published", on_ready=dispatch)
    assert intake.published_audio_ref_id(web.id)
    assert (root.parent / "calls").read_text().splitlines() == ["synthetic"]
    _run_module(frame, "published", on_ready=lambda _: None)
    _run_module(frame, "idle", on_ready=lambda _: None)
    assert (root.parent / "calls").read_text().splitlines() == ["synthetic"] * 2
    assert intake.get(old.id) == dict(id=old.id, state="queued", error=None, attempts=0)
    assert _phone(inbox, 3).id == historical.id and _phone(inbox, 3).state == "accepted"
    assert _phone(inbox, 4).state == "dispatched"


@pytest.fixture
def portable(account, monkeypatch):
    root, inbox, frame = account
    options = frame["settings"].copy()
    url, token = options.pop("storage_url"), options.pop("storage_token")
    for name in ("module_state_dir", "spool_root", "scratch_dir"):
        options.pop(name)
    calls = []
    storage = MemoryStorage().client("adapter")

    def respond(request: httpx.Request):
        assert request.headers["Authorization"] == f"Bearer {token}"
        if request.url.path == "/v1/recording-publish/identity":
            assert not module.readiness(root)
            calls.append("identity")
            return httpx.Response(200, json={"codec": 1, "scope": "recording_publish"})
        assert request.url.path == "/v1/batches" and module.readiness(root)
        wire = json.loads(request.content)
        wire.pop("request_id")
        ops, context = decode_request(json.dumps(wire))
        result = storage.write(ops, context)
        assert result.ok
        calls.append("publish")
        return httpx.Response(200, content=encode_result(result))

    def grant():
        assert not module.readiness(root)
        calls.append("grant")
        return True

    monkeypatch.setattr(cli, "_transport", lambda: pytest.fail("unexpected TCP transport"))
    monkeypatch.setattr(logging, "disable", lambda *_: pytest.fail("global logging changed"))
    monkeypatch.setattr(signal, "signal", lambda *_: pytest.fail("global signals changed"))
    with ExitStack() as stack:
        parent = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        listeners = {}
        options["offline_sockets"] = {}
        for role in ("decode", "recognize"):
            listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            listeners[role] = listener
            path = parent / role
            options["offline_sockets"][role] = str(path)
            listener.bind(str(path))
            path.chmod(0o600)
            listener.listen()
        context = ModuleContext(
            subject="alice",
            root=root.parent / "modules" / "recording_upload",
            module_id="recording_upload",
            account_settings={},
            capabilities={
                "storage.recording_publish": module.RecordingPublication(
                    root.parent, url, token, lambda: httpx.MockTransport(respond)
                )
            },
            options=options,
            global_settings=frame["global_settings"],
            global_revision=5,
            account_revision=1,
            stopping=lambda: False,
            admit=grant,
            authorized=lambda: True,
        )
        yield context, inbox, calls, listeners, storage


@pytest.mark.skipif(
    sys.version_info[:2] != (3, 12) or not shutil.which("gcc") or sys.platform != "linux",
    reason="release builder",
)
@pytest.mark.parametrize("resident", [True, False])
def test_relocated_local_runtime_without_external_services(portable, tmp_path, resident):
    import ctypes
    import platform
    import runpy

    from ear_adapter import bundled

    if (
        platform.machine() not in {"x86_64", "aarch64"}
        or ctypes.CDLL(None).syscall(444, 0, 0, 1) < 3
    ):
        pytest.skip("Native Linux with Landlock ABI 3 required")
    context, inbox, calls, listeners, storage = portable
    for listener in listeners.values():
        listener.close()
    builder = runpy.run_path(str(Path(__file__).parents[1] / "runtime/build_runtime.py"))
    root = tmp_path / "runtimes/recording_upload"
    (root / "bin").mkdir(parents=True)
    # The WAV path doesn't call FFmpeg beyond startup checks.
    subprocess.run(
        ["gcc", "-static", "-xc", "-", "-o", root / "bin/ffmpeg"],
        input=b"int main(){return 0;}",
        check=True,
    )
    shutil.copy2(root / "bin/ffmpeg", root / "bin/ffprobe")
    builder["interpreter"](root)
    configured = _MODEL.replace("ambient=[ambient]", "ambient=[], generation=stats")
    (root / "recognize.py").write_text(
        """
import os, socket, sys
assert sys.flags.isolated and sys.flags.no_site and sys.argv[2] == 'cpu-cpu-cpu'
def uvm_socket():
    return socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET | socket.SOCK_CLOEXEC)
for forbidden in [socket.socket, uvm_socket, lambda:open('/etc/passwd'),
                  lambda:open(__file__, 'ab'), os.fork]:
    try: forbidden()
    except PermissionError: pass
    else: raise RuntimeError('missing isolation')
assert sys.argv[3] == '--ear-stage' and sys.argv[4] in ('speech', 'ambient')
if sys.argv[1] == '--check': sys.exit(0)
if sys.argv[4] == 'ambient':
    import json
    assert len(sys.stdin.buffer.read()) == 64044
    ambient = dict(audio_event_id='a', started_at=sys.argv[6], ended_at=sys.argv[8],
                   model_version='fixture', taxonomy='audioset-527', original_label='synthetic')
    print(json.dumps(dict(status='complete', ambient=[ambient])))
    sys.exit(0)
del sys.argv[3:5]
assert sys.argv.pop() == '1:32:2048'
stats = dict(reason='eos',budget=128,tokens=8,elapsed_ms=1)
if sys.argv[1] == '--session':
    import json
    while header := sys.stdin.buffer.readline():
        start,end,length = header.decode().split()
        raw = sys.stdin.buffer.read(int(length))
        if len(raw) == 64044 or start.endswith('01Z'):
            limit = dict(reason='token_limit',budget=128,tokens=128,elapsed_ms=10)
            print(json.dumps(dict(status='partial',generation=limit)),flush=True)
        else:
            assert len(raw) in (32044,16044)
            exec(MODEL)
            sys.stdout.flush()
    sys.exit(0)
sys.argv[1:3] = ['temporary-log']
""".replace("exec(MODEL)", "exec(" + repr(configured[configured.index("chunk = dict") :]) + ")")
        + configured
    )
    builder["seal"](tmp_path, root, cuda=False)
    grant = json.loads((tmp_path / "module-grants.json").read_bytes())["modules"][
        "recording_upload"
    ]
    options = module.bind_release(root, grant["options"])
    preferences = {**context.global_settings, "moss_device": "cuda", "resident": resident}
    from ear_materials import MaterialConflict
    from ear_materials.originals import OriginalRequest

    context = replace(
        context,
        options=options,
        global_settings=preferences,
        capabilities={
            **context.capabilities,
            "material.recording_audio": lambda *args: inbox.copy_reference("speech", *args),
        },
    )
    spool = module._publication(context).lane / "spool"
    assert module.audio_route(spool, "alice", options, preferences) == "originals"
    module.activate(context, inbox)
    paused = replace(context, global_settings={**preferences, "auto_process": False})
    target = module.audio_route(spool, "alice", options, paused.global_settings)
    assert target == "audio_both"
    receipt = _phone(inbox, 2, target=target)
    assert module.receive(paused, inbox) == "dispatched"
    intake = module.material_intake(spool, "alice", inbox)
    assert not list((spool / "blobs").iterdir())

    def remove():
        return inbox.originals(
            OriginalRequest(op="delete", id=receipt.id),
            sources={"phone:synthetic"},
            finished=intake.material_finished,
        )

    with pytest.raises(MaterialConflict):
        remove()
    for _ in range(2):
        assert module.run(paused) == "disabled"
    assert not calls
    assert bundled.health(module._publication(context).lane / "spool") == {
        "state": "paused",
        "device": "",
    }
    assert module.run(context) == "published"
    assert calls == ["identity", "grant", "publish"]
    assert bundled.health(module._publication(context).lane / "spool") == {
        "state": "ready",
        "device": "cpu",
    }
    assert not storage.query(Query("transcript_segment")).items
    assert not storage.query(Query("ambient_sound")).items
    ambient_only = replace(context, global_settings={**preferences, "speech_auto_process": False})
    assert module.run(ambient_only) == "processed"
    assert len(storage.query(Query("ambient_sound")).items) == 1
    assert not storage.query(Query("transcript_segment")).items
    assert module.run(ambient_only) == "idle"
    assert module.run(context) == "processed"
    assert len(storage.query(Query("transcript_segment")).items) == (2 if resident else 1)
    (audio,) = storage.query(Query("audio_ref")).items
    # The immutable anchor predates recognition. Partial results live on the speech task.
    assert "仅部分识别" not in audio.display_text
    intake = module.open_intake(module._publication(context).lane / "spool")
    assert intake.published_gaps(audio.payload["upstream"]["capture_id"]) == (
        [["2026-01-02T00:00:01Z", "2026-01-02T00:00:01.500000Z"]] if resident else []
    )
    assert not list((module._publication(context).lane / "scratch").iterdir())
    (root / "recognize.py").write_text("raise SystemExit")
    bundled.verify.cache_clear()
    assert module.run(context) == "invalid_config"
    assert calls.count("grant") == 4
    assert remove() == {}


def test_portable_thread_has_no_global_effects_or_network_fallback(portable):
    context, inbox, calls, _, storage = portable
    module.validate(context.options)
    module.activate(context)
    _phone(inbox, 1)
    module.activate(context, inbox)
    _phone(inbox, 2)
    module.activate(context, inbox)
    assert module.receive(context, inbox) == "dispatched"
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(module.run, context).result(timeout=15) == "published"
        assert not module.readiness(module._publication(context).lane / "spool")
        assert pool.submit(module.run, context).result(timeout=15) == "idle"
    assert not module.readiness(module._publication(context).lane / "spool")
    assert calls == ["identity", "grant", "publish", "identity", "grant"]
    assert _phone(inbox, 1).state == "accepted"
    (item,) = storage.query(Query("audio_ref")).items
    assert item.preprocessor_version and item.preprocessor_version.endswith(".g5.a1.cpu-cpu-cpu")


@pytest.mark.parametrize("role", ["recognize", "decode"])
def test_portable_listener_failure_stops_before_grant(portable, role):
    context, _, calls, listeners, _ = portable
    module.activate(context)
    listeners[role].close()
    assert module.run(context) == "unavailable"
    assert calls == ["identity"] and not module.readiness(
        module._publication(context).lane / "spool"
    )


def test_portable_rejects_overrides_and_lost_grant(portable):
    context, _, calls, _, _ = portable
    module.activate(context)
    for override in (
        {"storage_url": "http://127.0.0.1:9999"},
        {"storage_token": "x" * 43},
        {"spool_root": str(module._publication(context).lane)},
        {"scratch_dir": str(module._publication(context).lane)},
        {"module_state_dir": str(module._publication(context).lane)},
        {"unknown": True},
        {"offline_isolated": False},
        {"launcher_argv": [sys.executable, "-c", "pass"]},
        {"offline_sockets": {}},
    ):
        invalid = replace(context, options=context.options | override)
        with pytest.raises(ValueError):
            module.validate(invalid.options)
        assert module.run(invalid) == "invalid_config"
    assert module.run(replace(context, stopping=lambda: True)) == "stopped"
    assert calls == []
    assert module.run(replace(context, admit=lambda: False)) == "refused"
    assert calls == ["identity"]
    assert not module.readiness(module._publication(context).lane / "spool")


def test_reprovision_never_bootstraps_a_missing_or_empty_spool(tmp_path):
    root = tmp_path / "missing"
    with pytest.raises(IntakeStorageError):
        module.provision(root, fresh=False)
    assert not root.exists()
    module.provision(root, fresh=True)
    path = root / "intake.sqlite3"
    path.write_bytes(b"")
    with pytest.raises(IntakeStorageError):
        module.provision(root, fresh=False)
    assert path.stat().st_size == 0


def test_module_probe_never_recovers_before_authorization(account):
    root, _, frame = account
    module.arm(root, subject="alice")
    intake = module.open_intake(root)
    job = _upload(intake, 1)
    with intake.worker() as worker:
        assert worker.claim()
    before = intake.get(job.id)
    _run_module(frame, "refused", on_ready=lambda _: None, grant=b"")
    assert intake.get(job.id) == before
    _run_module(frame, "published", on_ready=lambda _: None)
    assert intake.published_audio_ref_id(job.id)


def test_stopping_denial_and_policy_recheck_never_claim(account):
    root, inbox, frame = account
    module.arm(root, subject="alice", inbox=inbox)
    intake = module.open_intake(root)
    job = _upload(intake, 1)
    _phone(inbox, 2)
    _run_module(frame, "stopped", on_ready=lambda _: None, grant=None)
    _run_module(frame, "refused", on_ready=lambda _: None, grant=b"")
    _run_module(frame, "refused", on_ready=lambda _: _policy(root.parent, False))
    _run_module(frame, "disabled")
    assert module.dispatch(root, subject="alice", inbox=inbox) == "disabled"
    assert intake.get(job.id) == dict(id=job.id, state="queued", error=None, attempts=0)
    assert _phone(inbox, 2).state == "accepted" and not (root.parent / "calls").exists()


def test_module_rejects_other_account_and_unavailable_placement(account):
    root, inbox, frame = account
    with pytest.raises(ValueError):
        module.arm(root, subject="mallory", inbox=inbox)
    other = root.parent.parent / hashlib.sha256(b"mallory").hexdigest()
    other.mkdir(mode=0o700)
    with pytest.raises(ValueError):
        module.arm(root, subject="alice", inbox=Inbox(other))
    module.arm(root, subject="alice", inbox=inbox)
    _run_module(frame | {"subject": "mallory"}, "invalid_config", code=2)
    frame["global_settings"]["moss_device"] = "npu"
    _run_module(frame, "invalid_config", code=2)
    frame["global_settings"]["moss_device"] = "cpu"
    frame["global_settings"]["panns_device"] = "cuda"
    _run_module(frame, "invalid_config", code=2)


@pytest.mark.parametrize("device", [False, True])
def test_module_does_not_adopt_copied_database(account, device):
    root, inbox, _ = account
    module.arm(root, subject="alice", inbox=inbox)
    db = inbox.root / "materials.sqlite3" if device else root / "intake.sqlite3"
    copy = db.with_suffix(".copy")
    shutil.copy2(db, copy)
    copy.replace(db)
    with pytest.raises(ValueError):
        module.arm(root, subject="alice", inbox=inbox)
    with pytest.raises(ValueError):
        module.dispatch(root, subject="alice", inbox=inbox)


def test_split_selection_is_frozen_on_first_handoff(portable, tmp_path):
    context, inbox, calls, _, _ = portable
    bundle = module.bind_release(tmp_path, {"sha256": "a" * 64, "cuda": False})
    context = replace(context, options=bundle)
    root = module._publication(context).lane / "spool"
    intake = module.open_intake(root)
    module.activate(context, inbox)
    both_off = replace(
        context,
        global_settings={
            **context.global_settings,
            "speech_enabled": False,
            "ambient_enabled": False,
        },
    )
    bypass = _phone(inbox, 1)
    assert module.receive(both_off, inbox) == "dispatched"
    assert intake.material_status("phone:synthetic", bypass.id) is None
    assert intake.recent_receipts() == []
    speech = replace(
        context,
        global_settings={
            **context.global_settings,
            "ambient_enabled": False,
            "speech_auto_process": False,
        },
    )
    saved = _phone(inbox, 2)
    assert module.receive(speech, inbox) == "dispatched"
    assert intake.material_status("phone:foreign", saved.id) is None
    accepted = intake.material_status("phone:synthetic", saved.id)
    assert accepted and accepted["state"] == "queued"
    module.activate(context, inbox)
    assert _phone(inbox, 2).duplicate
    assert module.receive(context, inbox) == "idle"
    with intake.worker() as worker:
        assert worker.enable_split_processors(recover=True) == 0
        assert worker.run_one(lambda *_: {SPLIT_SETTINGS_KEY: {}})
        assert not worker.run_one(lambda *_: pytest.fail("old input replayed"))
    status = intake.material_status("phone:synthetic", saved.id)
    assert status and status["processors"] == [
        {"phase": "speech", "state": "queued", "attempts": 0, "error": None}
    ]
    assert not calls


def test_split_live_controls_preserve_prior_jobs_and_commit_fences(tmp_path):
    intake = RecordingIntake(tmp_path / "spool")
    intake.arm_new_uploads()
    old = _upload(intake, 1)
    with intake.worker() as worker:
        assert worker.enable_split_processors(recover=True) == 1

    def accept(ambient: bool):
        return intake.accept(
            io.BytesIO(_wav(2)),
            collection_channel_id="demo:web",
            source="web",
            source_id=None,
            started_at=_START,
            media_type="audio/wav",
            processor_settings={"ambient_enabled": ambient, "speech_auto_process": False},
        )

    new = accept(True)
    assert accept(False).duplicate
    attempts = []

    def prepare(job, audio, phase, anchor) -> dict[str, object]:
        attempts.append(phase)
        if phase == "speech":
            raise PublicationRejected()
        return {"prepared": True}

    def publish(*_):
        raise RuntimeError("lost reply")

    with intake.worker() as worker:
        worker.enable_split_processors(recover=True, runnable=("ambient",))
        assert worker.run_one(lambda *_: {SPLIT_SETTINGS_KEY: {}})
        assert worker.run_processor(prepare, publish)
        assert not worker.run_processor(prepare, publish)
        assert not worker.claim()  # combined legacy batch can't run either phase alone
    with intake.worker() as worker:
        worker.enable_split_processors(recover=True, runnable=("speech",))
        assert not worker.reconcile_processor(lambda *_: pytest.fail("paused phase reconciled"))
        assert worker.run_processor(prepare, publish)
        assert not worker.run_processor(prepare, publish)
    reopened = RecordingIntake(intake.root, create=False)
    status = reopened.get(new.id)
    assert status and status["processors"] == [
        {"phase": "speech", "state": "failed", "attempts": 1, "error": "processing_failed"},
        {"phase": "ambient", "state": "blocked", "attempts": 1, "error": "commit_unknown"},
    ]
    with reopened.worker() as worker:
        assert worker.enable_split_processors(recover=True) == 1
        assert not worker.run_processor(prepare, publish)
        assert worker.reconcile_processor(
            lambda job, result, phase: phase == "ambient" and result == {"prepared": True}
        )
        assert not worker.run_processor(prepare, publish)
        legacy = worker.claim()
        assert legacy and legacy.id == old.id
    assert attempts == ["ambient", "speech"]


def test_preflight_probes_only_running_models_and_isolates_failure(tmp_path, monkeypatch):
    from ear_adapter import bundled
    from ear_adapter.task_placement import processor_phases

    bundle = bundled.Bundle(tmp_path, {"sha256": "b" * 64, "cuda": False})
    settings = {"moss_device": "cpu", "ecapa_device": "cpu", "panns_device": "cpu"}
    seen = []

    def check(root, digest, placement, scratch, phase):
        seen.append(phase)
        if phase == "speech":
            raise RuntimeError

    monkeypatch.setattr(bundled, "verify", lambda *_: None)
    monkeypatch.setattr(bundled, "check", check)
    partial = settings | {"speech_auto_process": False}
    assert bundle.prepare(tmp_path, tmp_path, partial) == partial
    assert seen == ["ambient"]
    assert processor_phases(bundle.prepare(tmp_path, tmp_path, settings), automatic=True) == (
        "ambient",
    )
    assert seen == ["ambient", "speech", "ambient"]
    assert processor_phases(settings, automatic=True) == ("speech", "ambient")
    with pytest.raises(RuntimeError):
        bundle.prepare(tmp_path, tmp_path, settings | {"ambient_enabled": False})
    assert seen == ["ambient", "speech", "ambient"]


@pytest.mark.parametrize("resident", [False, True])
def test_npu_bundle_pins_speech_across_device_change_and_keeps_ambient_cpu(
    portable, tmp_path, resident
):
    from ear_adapter import bundled
    from ear_recording_contracts.native_audio import NPU_MODEL_VERSION

    context, _, _, _, storage = portable
    root = tmp_path / "release"
    tools = root / "isolated"
    tools.mkdir(parents=True)
    for tool in ("ffmpeg", "ffprobe"):
        path = tools / tool
        path.write_text('#!/bin/sh\n[ "$1" = -version ]\n')
        path.chmod(0o755)
    # Exercise the actual launcher protocol and frozen SQLite anchor, without a card.
    stub = tools / "recognize"
    stub.write_text(
        f"#!{sys.executable} -I\n"
        + """
import sys, json
op,placement,stage,phase,*rest=sys.argv[1:]
assert stage=='--ear-stage'
if op=='--check':
    assert phase=='speech' or placement=='cpu-cpu-cpu'
    sys.exit(0)
if phase=='ambient':
    assert placement=='cpu-cpu-cpu' and op=='--ear-placement'
    assert len(sys.stdin.buffer.read())==64044
    event=dict(audio_event_id='a',started_at=rest[1],ended_at=rest[3],
               model_version='fixture',taxonomy='audioset-527',original_label='synthetic')
    print(json.dumps(dict(status='complete',ambient=[event])))
    sys.exit(0)
assert placement=='npu-cpu-cpu' and phase=='speech' and rest.pop()=='1:32:2048'
assert op==EXPECTED_OP
if op=='--session':
    start,end,size=sys.stdin.buffer.readline().decode().split()
    assert len(sys.stdin.buffer.read(int(size)))==64044
else:
    start,end=rest[1],rest[3]
    assert len(sys.stdin.buffer.read())==64044
stats=dict(reason='eos',budget=128,tokens=8,elapsed_ms=1)
""".replace("EXPECTED_OP", repr("--session" if resident else "--ear-placement"))
        + _MODEL[_MODEL.index("chunk = dict") :]
        .replace("model_version='fixture'", f"model_version='{NPU_MODEL_VERSION}'", 1)
        .replace("ambient=[ambient]", "ambient=[], generation=stats")
    )
    stub.chmod(0o755)
    manifest = {
        str(x.relative_to(root)): hashlib.sha256(x.read_bytes()).hexdigest()
        for x in tools.iterdir()
    }
    raw = json.dumps(manifest).encode()
    (root / "inventory.json").write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    options = module.bind_release(root, {"sha256": digest, "cuda": False, "npu": True})
    preferences = context.global_settings | {"moss_device": "cuda", "resident": resident}
    context = replace(context, options=options, global_settings=preferences)
    module.activate(context)
    spool = module._publication(context).lane / "spool"
    intake = module.open_intake(spool)
    job = _upload(intake, 1)
    assert module.run(context) == "published"
    assert bundled.health(spool) == {"state": "ready", "device": "npu"}
    changed = replace(
        context,
        global_settings={**preferences, "moss_device": "cpu", "resident": not resident},
        global_revision=6,
    )
    assert module.run(changed) == "processed"
    assert module.run(changed) == "processed"
    status = intake.get(job.id)
    assert status and status["processors"] == [
        {"phase": phase, "state": "succeeded", "attempts": 1, "error": None}
        for phase in ("speech", "ambient")
    ]
    for kind in ("audio_ref", "transcript_segment", "ambient_sound"):
        (row,) = storage.query(Query(kind)).items
        assert row.preprocessor_version == f"0.1.0+local-{digest}.g5.a1.npu-cpu-cpu"
        if kind == "transcript_segment":
            assert row.payload["model_version"] == NPU_MODEL_VERSION
    assert bundled.health(spool) == {"state": "ready", "device": "cpu"}

    # A corrupted snapshot cannot select the accelerator even if both copied
    # placement fields agree with each other but not the immutable anchor.
    for j, change_version in enumerate((False, True), start=2):
        job = _upload(intake, j)
        assert module.run(changed) == "published"
        with intake._db(write=True) as db:
            result = json.loads(
                db.execute("SELECT result FROM jobs WHERE id=?", (job.id,)).fetchone()[0]
            )
            pin = result[SPLIT_SETTINGS_KEY]
            pin["placement"] = "npu-cpu-cpu"
            if change_version:
                pin["version"] = pin["version"].replace(".cpu-cpu-cpu", ".npu-cpu-cpu")
            db.execute("UPDATE jobs SET result=? WHERE id=?", (json.dumps(result), job.id))
        assert module.run(changed) == "processed"
        assert module.run(changed) == "processed"
        status = intake.get(job.id)
        assert status and status["processors"] == [
            {"phase": phase, "state": "failed", "attempts": 1, "error": "processing_failed"}
            for phase in ("speech", "ambient")
        ]
