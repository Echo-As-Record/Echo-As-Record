"""Opt in to an actual stock archive, Chromium and Storage; no real inference."""

from __future__ import annotations

import errno
import json
import os
import runpy
import socket
import tempfile
import time
import wave
from contextlib import ExitStack
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
UPLOAD = "/v1/recording-uploads"
SUBJECT = "audio-accept"

# No model libraries or network calls. Derive both results from the actual PCM
# sent to the module's isolated invocation, not from the receipt or a test API.
_SHIM = """
import io, json, sys, wave
placement_flag, placement, start_flag, start, end_flag, end = sys.argv[1:]
assert (placement_flag, placement) == ('--ear-placement', 'cuda-cpu-cpu')
assert (start_flag, end_flag) == ('--started-at', '--ended-at')
with wave.open(io.BytesIO(sys.stdin.buffer.read())) as wav:
    assert wav.getparams()[:4] == (1, 2, 16000, 32000)
    pcm = wav.readframes(32000)
sample = int.from_bytes(pcm[:2], 'little')
assert pcm == sample.to_bytes(2, 'little') * 32000
chunk = dict(audio_chunk_id='chunk', model_version='fixture', started_at=start, ended_at=end)
segment = dict(chunk, speech_segment_id='s', diarization_scope_id='chunk', local_speaker_id='l',
               original_text=f'synthetic waveform {sample}', language='en', overlap=False)
speaker = dict(resolution_id='r', diarization_scope_id='chunk', local_speaker_id='l',
               evidence_segment_ids=['s'], embedding=None, sample_quality=None)
ambient = dict(audio_event_id='a', started_at=start, ended_at=end, model_version='fixture',
               taxonomy='audioset-527', original_label=f'synthetic ambient {sample}')
print(json.dumps(dict(status='complete', asr=dict(status='complete', chunks=[chunk],
                      segments=[segment]), speakers=[speaker], ambient=[ambient])))
"""


def _upload(step, browser, folder: Path, sample: int, start: str) -> str:
    path = folder / f"synthetic-{sample}.wav"
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 16000, 32000, "NONE", "not compressed"))
        wav.writeframes(sample.to_bytes(2, "little") * 32000)
    response = step(browser, "upload", wav=str(path), start=start, offset="+00:00")
    return f"{UPLOAD}/{response['receipt']}"


def _account(ui, chrome, port, home):
    # The existing driver sends all credentials via private stdio. Neither
    # command lines nor failed assertions should include a handoff or login.
    owner = home / ".local/state/ear-portable/handoff/owner.json"
    step = ui["step"]
    with ui["browser"](chrome, port) as browser:
        key = step(
            browser,
            "create",
            subject=SUBJECT,
            peers=["owner"],
            token=json.loads(owner.read_bytes())["credential"],
        )["credential"]
        step(browser, "uninitialized", subject=SUBJECT, token=key)
        step(browser, "initialize_any")
        step(browser, "ready", subject=SUBJECT)
        step(browser, "personal_recording")
        old = _upload(step, browser, home, 101, "2000-01-02T01:00")
    return key, old


def _configure(stack, home, data, python):
    shim = home / "synthetic-shim"
    shim.write_text(f"#!{python} -IB\n" + _SHIM)
    shim.chmod(0o700)
    sockets = {}
    for name in ("decode", "recognize"):
        path = home / f"{name}.sock"
        listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        listener.bind(str(path))
        path.chmod(0o600)
        listener.listen(128)
        sockets[name] = str(path)
    options = {
        "offline_isolated": True,
        "adapter_version": "ear-native/0.1.0+synthetic",
        "launcher_argv": [str(shim), "--ear-task-settings"],
        # WAV uses the built-in reader. No real codec or inference assets required.
        "ffmpeg_path": str(python),
        "ffprobe_path": str(python),
        "offline_sockets": sockets,
    }
    config = {
        "version": 1,
        "modules": {"recording_upload": {"options": options, "accept_new": True}},
    }
    with os.fdopen(
        os.open(data / "module-runtime.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w"
    ) as stream:
        json.dump(config, stream)


def _activated(lane):
    try:
        return bool(os.getxattr(lane, "user.ear-recording-v1", follow_symlinks=False))
    except OSError as error:
        if error.errno != errno.ENODATA:
            raise
        return False


def _wait(service, probe, label):
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        if service.poll() is not None:
            pytest.fail(f"native process exited during {label}")
        if probe():
            return
        time.sleep(0.2)
    pytest.fail(f"timeout waiting for {label}")


def _verify(http, old):
    result = http.get(old)
    assert result.status_code == 200
    state = result.json()
    assert state["state"] == "queued" and state["attempts"] == 0
    assert http.get(old + "/result").status_code == 404


def test_native_module_audio_across_explicit_activation():
    archive = os.environ.get("EAR_PORTABLE_NATIVE_ARCHIVE")
    chrome = os.environ.get("EAR_PORTABLE_CHROME")
    if not archive or not chrome:
        pytest.skip("requires trusted full native archive and real Chromium")
    extract = runpy.run_path(str(Path(__file__).with_name("test_portable_module_releases.py")))[
        "_extract"
    ]
    process = runpy.run_path(str(Path(__file__).with_name("test_portable_native_release.py")))[
        "production_process"
    ]
    ui = runpy.run_path(str(ROOT / "deploy/portable/accept_browser.py"))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    # Keep socket names and the packaged interpreter's shebang short. Destroy
    # temporary credentials and all databases even on failed assertions.
    with tempfile.TemporaryDirectory(prefix="ear-audio-") as tmp, ExitStack() as stack:
        home = Path(tmp)
        mask = os.umask(0o077)
        try:
            app = extract(archive, home / "stock", bare=False)
        finally:
            os.umask(mask)
        data = home / ".local/share/ear-portable/data"
        lane = data / "personal/resources" / SUBJECT
        env = {"HOME": str(home), "PATH": ""}
        with process(app, env, port, home):
            key, old = _account(ui, Path(chrome), port, home)
            http = stack.enter_context(
                httpx.Client(
                    base_url=f"http://127.0.0.1:{port}",
                    trust_env=False,
                    timeout=8,
                    headers={"Authorization": "Bearer " + key},
                    limits=httpx.Limits(max_keepalive_connections=0),
                )
            )
            _verify(http, old)
            assert not _activated(lane)
        _configure(stack, home, data, app.parent / "python/bin/python3.12")
        with process(app, env, port, home) as service:
            _wait(service, lambda: _activated(lane), "module activation")
            _verify(http, old)
            with ui["browser"](Path(chrome), port) as browser:
                ui["step"](browser, "login_ready", subject=SUBJECT, token=key)
                # The newer receipt deliberately has an earlier capture time.
                new = _upload(ui["step"], browser, home, 202, "2000-01-01T01:00")
            assert new != old

            def published():
                reply = http.get(new)
                assert reply.status_code == 200
                state = reply.json()["state"]
                assert state in {"queued", "processing", "committing", "succeeded"}
                return state == "succeeded"

            _wait(service, published, "native recording publication")
            # This projection joins the confirmed intake ID to a Storage snapshot;
            # a local spool result or acceptance receipt alone cannot satisfy it.
            result = http.get(new + "/result")
            assert result.status_code == 200
            view = result.json()
            assert [row["text"] for row in view["transcript"]["items"]] == [
                "synthetic waveform 202"
            ]
            assert [row["label"] for row in view["ambient"]["items"]] == ["synthetic ambient 202"]
            _verify(http, old)
