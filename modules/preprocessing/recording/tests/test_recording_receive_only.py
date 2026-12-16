"""Portable device handoff: pausing claims is not the archive-only route."""

import hashlib
import io
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from ear_adapter import bundled
from ear_adapter import module_runtime as module
from ear_contracts.source_material import Material
from ear_materials import Inbox, MaterialConflict
from ear_materials.originals import OriginalRequest
from ear_storage_client import Query

from modules.preprocessing.recording.tests.test_recording_preprocess import _START, _phone, _wav
from modules.preprocessing.recording.tests.test_recording_preprocess import account as account
from modules.preprocessing.recording.tests.test_recording_preprocess import portable as portable


def _ambient_bundle(root: Path):
    """Synthetic CPU tools; exercise actual preflight, claims and in-memory publication."""
    tools = root / "isolated"
    tools.mkdir(parents=True)
    for name in ("ffmpeg", "ffprobe"):
        (tools / name).write_text('#!/bin/sh\n[ "$1" = -version ]\n')
    (tools / "recognize").write_text(
        f"#!{sys.executable} -I\n"
        """
import json, sys
op, placement, stage, phase, *rest = sys.argv[1:]
assert placement == 'cpu-cpu-cpu' and stage == '--ear-stage'
if op == '--check':
    sys.exit(0)
assert op == '--ear-placement' and phase == 'ambient'
assert len(sys.stdin.buffer.read()) == 64044
event = dict(audio_event_id='a', started_at=rest[1], ended_at=rest[3],
             model_version='fixture', taxonomy='audioset-527', original_label='synthetic')
print(json.dumps(dict(status='complete', ambient=[event])))
"""
    )
    inventory = {}
    for tool in tools.iterdir():
        tool.chmod(0o700)
        inventory[str(tool.relative_to(root))] = hashlib.sha256(tool.read_bytes()).hexdigest()
    raw = json.dumps(inventory).encode()
    (root / "inventory.json").write_bytes(raw)
    return module.bind_release(root, {"sha256": hashlib.sha256(raw).hexdigest(), "cuda": False})


def test_paused_device_queue_survives_reactivation_without_archive_or_history_replay(
    portable, tmp_path
):
    context, inbox, calls, _, storage = portable
    source = "phone:synthetic"
    spool = module._publication(context).lane / "spool"
    options = _ambient_bundle(tmp_path / "release")
    paused = replace(
        context,
        options=options,
        global_settings={**context.global_settings, "auto_process": False, "speech_enabled": False},
        capabilities={
            **context.capabilities,
            "material.recording_audio": lambda *args: inbox.copy_reference("speech", *args),
        },
    )
    historical = _phone(inbox, 1)
    module.activate(paused, inbox)
    target = module.audio_route(spool, context.subject, options, paused.global_settings)
    assert target == "audio_ambient"
    first, second = (_phone(inbox, i, target=target) for i in (2, 3))
    assert first.state == second.state == "accepted"
    assert module.receive(paused, inbox) == "dispatched"
    assert module.run(paused) == "disabled"
    assert bundled.health(spool) == {"state": "paused", "device": ""}
    assert not calls
    intake = module.material_intake(spool, context.subject, inbox)
    status = intake.material_status(source, first.id)
    assert status and status["state"] == "queued" and status["attempts"] == 0
    assert intake.material_status(source, second.id) is None
    for receipt in (first, second):
        with pytest.raises(MaterialConflict):
            inbox.originals(
                OriginalRequest(op="delete", id=receipt.id),
                sources={source},
                finished=intake.material_finished,
            )

    # Authorized device storage with no enabled processor is terminal, even after the cut.
    off = {**paused.global_settings, "ambient_enabled": False}
    assert module.audio_route(spool, context.subject, options, off) == "originals"
    data = _wav(4)
    archived = inbox.store_original(
        source,
        Material.model_validate(
            dict(
                kind="recording_audio",
                version=1,
                material_id="clip-4",
                captured_at=_START,
                media_type="audio/wav",
            )
        ),
        io.BytesIO(data),
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        max_bytes=100000,
    )
    assert archived.state == "dispatched"

    # Reopen with both stages enabled. Existing accepted deliveries must keep their selection.
    inbox = Inbox.open_existing(inbox.root)
    resumed = replace(paused, global_settings=context.global_settings, global_revision=7)
    module.activate(resumed, inbox)
    assert (
        module.audio_route(spool, context.subject, options, resumed.global_settings) == "audio_both"
    )
    for i, prior in enumerate((historical, first, second, archived), start=1):
        retry = _phone(inbox, i, target="audio_both")
        assert retry.duplicate and retry.id == prior.id
        assert retry.state == ("dispatched" if i in (2, 4) else "accepted")
    assert module.receive(resumed, inbox) == "dispatched"
    assert module.receive(resumed, inbox) == "idle"
    for _ in (first, second):
        assert module.run(resumed) == "published"
        assert module.run(resumed) == "processed"
    module.activate(resumed, inbox)
    assert module.receive(resumed, inbox) == "idle"
    assert module.run(resumed) == "idle"
    assert calls.count("publish") == 4
    assert len(storage.query(Query("audio_ref")).items) == 2
    assert len(storage.query(Query("ambient_sound")).items) == 2
    assert not storage.query(Query("transcript_segment")).items
    for receipt in (first, second):
        done = intake.material_status(source, receipt.id)
        assert done and done["state"] == "succeeded" and done["attempts"] == 1
        assert done["processors"] == [
            {"phase": "ambient", "state": "succeeded", "attempts": 1, "error": None}
        ]
        assert intake.material_finished(source, receipt.id)
    assert intake.material_status(source, historical.id) is None
    assert intake.material_status(source, archived.id) is None
