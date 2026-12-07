"""Real stock failed claims and dual locks; synthetic preparation/transport only.

No child, socket, GPU or model is run. The in-process transport substitutes the
mapped gate's worker hop, not run_one, stock status selection, mapped run, or locks.
"""

from __future__ import annotations

import io
import os
import socket
import subprocess
import sys
import wave
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import httpx
import pytest
from ear_adapter import native_worker_cli as stock
from ear_adapter.recognition_process import RecognitionProcessError
from ear_adapter.recording_intake import RecordingIntake

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import octopus_mapped_recording as recording
    from fair_slot import FairSlot, Readiness, SlotBusy, SlotHeld
    from test_octopus_mapped_runtime import (
        ERROR,
        assert_flock,
        m,
        runtime,
    )
    from test_octopus_mapped_runtime import no_live_transports as no_live_transports
    from test_octopus_mapped_runtime import production as production
    from test_octopus_mapped_runtime import smoke as smoke
finally:
    sys.path.pop(0)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux real flocks")


@pytest.mark.parametrize(
    "failure", [ValueError, RecognitionProcessError], ids=["prepare", "inner-offline"]
)
def test_stock_failed_prepare_claimed_holds_mapped_slot_and_shared_smoke(
    smoke, tmp_path, monkeypatch, failure
):
    def forbidden(*args, **kwargs):
        pytest.fail("attempted live process/socket/model operation")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    intake = RecordingIntake(tmp_path / "spool")
    intake.arm_new_uploads()
    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(b"\0\0" * 16000)
    audio.seek(0)
    receipt = intake.accept(
        audio,
        collection_channel_id="fixture:recording",
        source="web",
        source_id=None,
        started_at="2026-01-02T00:00:00Z",
        media_type="audio/wav",
    )
    settings = stock.Settings(
        intake.root,
        tmp_path,
        "ear-native/0.1.0+synthetic",
        (sys.executable,),
        sys.executable,
        sys.executable,
        "http://storage.example.test",
        "s" * 43,
    )
    stages = []
    owner_fds = []
    original_inode = (smoke.path.stat().st_dev, smoke.path.stat().st_ino)

    def inside_lease(stage):
        assert smoke.lock.fd is not None
        owner_fds.append(smoke.lock.fd)
        assert_flock(smoke.path, held=True)
        with pytest.raises(SlotBusy):
            smoke.slot.pending()
        stages.append(stage)

    def identity(request):
        inside_lease("identity")
        assert request.url.path == "/v1/recording-publish/identity"
        return httpx.Response(200, json={"codec": 1, "scope": "recording_publish"})

    monkeypatch.setattr(stock, "_transport", lambda: httpx.MockTransport(identity))

    def failed_prepare(job, stream):
        inside_lease("prepare")
        assert job.id == receipt.id and stream.read(4) == b"RIFF"
        raise failure("synthetic prepare / lost inner offline transport")

    monkeypatch.setattr(stock, "NativeRecordingPreparation", lambda *a, **k: failed_prepare)
    publish = Mock(side_effect=AssertionError("failed prepare must never publish"))
    monkeypatch.setattr(stock, "NativeRecordingPublication", lambda storage: publish)
    # Namespace/peer checks are not the subject of this host-side synthetic test.
    for name in ("_posture", "_settings", "_socket_peer"):
        monkeypatch.setattr(recording, name, lambda *a: None)

    def stock_hop(root, subject, *, permit, stopping):
        assert subject == "lane" and not stopping()
        status = stock._run(settings, stock._Shutdown(), watch=False, admit=permit)
        assert intake.get(receipt.id) == {
            "id": receipt.id,
            "state": "failed",
            "error": "processing_failed",
            "attempts": 1,
        }
        assert status == "claimed"  # From real run_one + real stock status selection.
        inside_lease(status)
        return status

    monkeypatch.setattr(recording.gate, "run_lane", stock_hop)

    def mapped_hop(argv, *, permit):
        assert argv == (sys.executable,)
        monkeypatch.setattr(recording, "_permit", permit)
        status = recording.run("lane")  # Real claimed -> unknown conversion.
        assert status == "unknown"
        inside_lease(status)
        return status

    monkeypatch.setattr(runtime.mapped_recording, "call_lane", mapped_hop)
    real_acquire = FairSlot.acquire
    held_claims = []

    @contextmanager
    def observed_acquire(self, **kwargs):
        with real_acquire(self, **kwargs) as lease:
            assert lease is not None

            def hold():
                inside_lease("hold")
                lease.hold()  # Real active-context guard and durable retention.
                held_claims.append(lease.claim)

            yield replace(lease, hold=hold)

    monkeypatch.setattr(FairSlot, "acquire", observed_acquire)
    host = m.OctopusRuntime(m.HostConfig(), smoke.slot_path, smoke=smoke.lock)
    work = {"lane": runtime.MappedWork((sys.executable,), lambda: Readiness.READY, forbidden)}

    def eligible(subject):
        return subject == "lane"

    result = host._mapped_recording({"lane"}, work, eligible, lambda: None, Event())
    assert (result.status, result.lane) == ("unknown", "lane")
    assert stages == ["identity", "prepare", "claimed", "unknown", "hold"]
    publish.assert_not_called()
    assert len(held_claims) == 1 and smoke.slot.pending() == held_claims[0]
    assert smoke.lock.unknown and smoke.lock.fd == owner_fds[0]
    assert len(set(owner_fds)) == 1 and len(smoke.opened) == 1
    assert (smoke.path.stat().st_dev, smoke.path.stat().st_ino) == original_inode
    assert_flock(smoke.path, held=True)
    state = (smoke.slot_path / "slot.json").read_bytes()
    with pytest.raises(ValueError, match=ERROR):
        smoke.lock.release()
    with pytest.raises(SlotHeld), real_acquire(FairSlot(smoke.slot_path, ())):
        pytest.fail("second slot owner acquired an unresolved claim")
    second = m.SmokeLock(smoke.lock.binding)
    try:
        assert second.acquire() is False
        assert second.fd is None
    finally:
        if second.fd is not None:
            os.close(second.fd)
    repeated = host._mapped_recording({"lane"}, work, eligible, lambda: None, Event())
    assert (repeated.status, repeated.lane) == ("slot_held", "lane")
    assert stages == ["identity", "prepare", "claimed", "unknown", "hold"]
    assert (smoke.slot_path / "slot.json").read_bytes() == state
    assert smoke.slot.pending() == held_claims[0]
    assert smoke.lock.fd == owner_fds[0] and smoke.lock.unknown
    assert_flock(smoke.path, held=True)
    # The smoke fixture closes the FD for test cleanup, never runtime recovery.
