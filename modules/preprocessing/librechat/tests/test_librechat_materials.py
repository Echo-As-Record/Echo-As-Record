"""Opt-in handoff with real Inbox, synthetic exports and in-memory business storage."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from shutil import which
from typing import BinaryIO

import pytest
from ear_collect_librechat.sources import CommandSource
from ear_contracts import FileRef
from ear_materials import Delivery, Inbox, MaterialUnavailable
from ear_storage_client import MemoryStorage, Query
from ear_storage_client.memory import MemoryClient
from ear_storage_client.remote_errors import ServiceUnavailable
from librechat_adapter import Ingestor, LibreChatConfig, PrivateVolume, Runner, engine, materials
from librechat_adapter import __main__ as cli
from librechat_adapter.runner import EXIT_CONFIG, EXIT_OK
from librechat_adapter.state import RunState, State
from librechat_adapter.testing import (
    attachment,
    blob,
    conversation,
    end,
    header,
    memory_storage,
)
from librechat_adapter.testing import message as msg

from modules.preprocessing.librechat.tests.exporter_fixture import (
    EXPORTER,
    NOTES,
    UID,
    make_fixture,
)

_BODY = b"synthetic attachment\n"
_A = "2026-11-02T00:00:00.000Z"
_B = "2026-11-02T01:00:00.000Z"
_C = "2026-11-02T02:00:00.000Z"


def _snapshot(text: str, *, start: str = _A, files: bool = False) -> bytes:
    # Emit deliberately non-canonical JSON/CRLF; the inbox must preserve it byte for byte.
    first = json.loads(header())
    first["started_at"] = start
    parts = [json.dumps(first, indent=None) + " \r\n", conversation()]
    if files:
        parts.extend([*blob(1, _BODY), attachment("a", blob_id=1)])
    parts.extend([msg(text=text, attachment_file_ids=["a"] if files else []), end()])
    return "".join(parts).encode()


@dataclass
class _Setup:
    inbox: Path
    volume: PrivateVolume
    state: RunState
    storage: MemoryStorage
    client: MemoryClient
    script: Path
    export: Path
    requests: Path

    def runner(self, *, batch_records: int = 200, material: bool = True) -> Runner:
        config = LibreChatConfig(batch_records=batch_records)
        return Runner(
            source=CommandSource(
                [sys.executable, str(self.script)], max_line_bytes=config.max_line_bytes
            ),
            ingestor=Ingestor(self.client, self.volume, config),
            state=RunState(self.volume.root, config.collection_channel_id),
            material_root=self.inbox if material else None,
        )

    def rows(self) -> list[tuple[bytes | None, str, str]]:
        with sqlite3.connect(self.inbox / "materials.sqlite3") as conn:
            return conn.execute(
                "SELECT payload, state, material_id FROM materials_v1 ORDER BY seq"
            ).fetchall()

    def request_count(self) -> int:
        return len(self.requests.read_text().splitlines()) if self.requests.exists() else 0

    def revisions(self) -> list[tuple[int, str]]:
        rows = self.client.query(Query("chat_message", limit=10)).items
        return sorted((row.payload["revision"], row.payload["text"]) for row in rows)


@pytest.fixture
def setup(tmp_path: Path) -> _Setup:
    archive = tmp_path / "archive"
    inbox = tmp_path / "inbox"
    archive.mkdir(mode=0o700)
    inbox.mkdir(mode=0o700)
    volume = PrivateVolume(archive, durable=True)
    storage, client = memory_storage()
    script = tmp_path / "exporter.py"
    requests = tmp_path / "requests.ndjson"
    export = tmp_path / "export.ndjson"
    script.write_text(
        "import pathlib, sys\n"
        f"with open({str(requests)!r}, 'a') as out: out.write(sys.stdin.read() + '\\n')\n"
        f"sys.stdout.buffer.write(pathlib.Path({str(export)!r}).read_bytes())\n"
    )
    return _Setup(
        inbox, volume, RunState(archive, "librechat"), storage, client, script, export, requests
    )


def test_raw_inbox_replay_in_source_order_after_restart(
    setup: _Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _snapshot("first 世界", files=True)
    setup.export.write_bytes(raw)
    real = Inbox.deliver_once
    calls = 0

    def crash_after_accept(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise MaterialUnavailable("process stopped before delivery")
        return real(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Inbox, "deliver_once", crash_after_accept)
        with setup.state.lock():
            assert setup.runner().run_once().status == "busy"
            assert calls == setup.request_count() == 0
        result = setup.runner().run_once(force_full=True)
    assert (result.status, result.advanced) == ("material_unavailable", False)
    assert setup.rows() == [(raw, "accepted", hashlib.sha256(raw).hexdigest())]
    assert not setup.storage.events and setup.state.load() == State()

    setup.export.write_bytes(_snapshot("second", start=_B))
    # A direct run or new inbox path may not jump over the old snapshot.
    assert setup.runner(material=False).run_once().status == "material_route_mismatch"
    other = setup.runner()
    other.material_root = setup.inbox.parent / "other"
    other.material_root.mkdir(mode=0o700)
    assert other.run_once().status == "material_route_mismatch"
    assert not list(other.material_root.iterdir())
    assert setup.request_count() == 1

    result = setup.runner().run_once(force_full=True)
    assert (result.status, result.advanced) == ("complete", True)
    assert setup.request_count() == 1 and setup.revisions() == [(1, "first 世界")]
    assert setup.rows() == [(None, "dispatched", hashlib.sha256(raw).hexdigest())]
    record = setup.client.query(Query("chat_attachment", limit=10)).items[0]
    ref = FileRef.model_validate(record.payload["file_ref"])
    assert setup.volume.verify(ref) and setup.volume.read_prefix(ref, 100) == _BODY
    assert setup.runner().run_once(force_full=True).exit_code == EXIT_OK
    assert setup.revisions() == [(1, "first 世界"), (2, "second")]

    setup.export.write_bytes(raw)  # no older snapshot replay after B
    assert setup.runner().run_once(force_full=True).status == "protocol_error"
    assert setup.revisions() == [(1, "first 世界"), (2, "second")]
    setup.export.write_bytes(_snapshot("first 世界", start=_C))  # A -> B -> A is still a revision
    assert setup.runner().run_once(force_full=True).exit_code == EXIT_OK
    assert setup.revisions() == [(1, "first 世界"), (2, "second"), (3, "first 世界")]


def test_partial_storage_commit_blocks_new_fetch_and_replays_idempotently(
    setup: _Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _snapshot("first", files=True)
    setup.export.write_bytes(raw)
    original = engine.append_capture_batch
    calls = 0

    def interrupted(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ServiceUnavailable()
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(engine, "append_capture_batch", interrupted)
        assert setup.runner(batch_records=1).run_once().status == "storage_unavailable"
    assert len(setup.storage.events) == 1 and setup.state.load() == State()
    assert setup.rows() == [(raw, "accepted", hashlib.sha256(raw).hexdigest())]
    setup.export.unlink()
    assert setup.runner(batch_records=1).run_once().exit_code == EXIT_OK
    assert len(setup.storage.events) == 3 and setup.request_count() == 1


def test_lost_ack_after_saved_progress_never_reingests(
    setup: _Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup.export.write_bytes(_snapshot("first"))
    real = Inbox.deliver_once

    def ack_lost(inbox: Inbox, target: str, handle: Callable[[Delivery, BinaryIO], None]):
        def instead(job: Delivery, stream: BinaryIO) -> None:
            handle(job, stream)
            raise MaterialUnavailable("process stopped after saving progress")

        return real(inbox, target, instead)

    with monkeypatch.context() as patch:
        patch.setattr(Inbox, "deliver_once", ack_lost)
        assert setup.runner().run_once().status == "material_unavailable"
    progress = setup.state.load()
    assert progress.watermark is not None and progress.snapshot_id is not None
    assert setup.rows()[0][1] == "accepted"

    def never_ingest(*args, **kwargs):
        pytest.fail("committed snapshot should only be acknowledged")

    monkeypatch.setattr(Ingestor, "ingest", never_ingest)
    assert setup.runner().run_once().exit_code == EXIT_OK
    assert setup.state.load() == progress and setup.request_count() == 1
    assert setup.rows() == [(None, "dispatched", progress.snapshot_id)]


def test_route_refuses_to_replay_without_its_progress_file(setup: _Setup) -> None:
    setup.export.write_bytes(_snapshot("first"))
    assert setup.runner().run_once().exit_code == EXIT_OK
    setup.state.path.unlink()
    assert setup.runner().run_once().status == "material_route_mismatch"
    assert setup.request_count() == 1


@pytest.mark.parametrize(
    ("lines", "status"),
    [
        ([header(), msg()], "incomplete"),
        ([header(), msg(), end(), msg("later")], "protocol_error"),
        ([header(), msg(text="A"), msg(text="B"), end()], "protocol_error"),
        ([header(), msg("bad id"), end()], "protocol_error"),
        ([header(mode="incremental"), end()], "protocol_error"),
        ([header(), end(suspect_empty=True)], "incomplete"),
        ([header(), attachment(unavailable="read_error"), end()], "incomplete"),
        ([header(), *blob(1, _BODY, sha256="0" * 64), end()], "incomplete"),
        ([header(version="0.0.1"), end()], "version_mismatch"),
    ],
)
def test_invalid_or_incomplete_export_does_not_enter_inbox(
    setup: _Setup, lines: list[str], status: str
) -> None:
    setup.export.write_bytes("".join(lines).encode())
    assert setup.runner().run_once().status == status
    assert setup.rows() == [] and setup.state.load() == State() and not setup.storage.events


def test_export_exit_must_succeed_even_after_valid_end(setup: _Setup) -> None:
    setup.export.write_bytes(_snapshot("first"))
    with setup.script.open("a") as script:
        script.write("sys.exit(7)\n")
    assert setup.runner().run_once().status == "incomplete"
    assert setup.rows() == [] and setup.state.load() == State() and not setup.storage.events


def test_incremental_request_and_state_follow_durable_full_import(setup: _Setup) -> None:
    setup.export.write_bytes(_snapshot("first"))
    runner = setup.runner()
    runner.full_every = None
    assert runner.run_once().exit_code == EXIT_OK
    progress = setup.state.load()
    assert progress.watermark is not None and progress.last_full_at is not None
    head = json.loads(header(mode="incremental"))
    head["since"] = progress.watermark.isoformat().replace("+00:00", "Z")
    head["started_at"] = _B
    setup.export.write_text("\n".join([json.dumps(head), msg(text="updated"), end(_A)]))
    result = runner.run_once()
    assert (result.mode, result.status, result.advanced) == ("incremental", "complete", True)
    request = json.loads(setup.requests.read_text().splitlines()[-1])
    assert request["mode"] == "incremental" and request["since"] == "2026-11-01T23:58:00.000Z"
    assert setup.state.load().last_full_at == progress.last_full_at
    assert setup.revisions() == [(1, "first"), (2, "updated")]


def test_cli_routing_is_opt_in_one_shot_and_reports_total_size(
    setup: _Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    raw = _snapshot("first", files=True)
    setup.export.write_bytes(raw)
    monkeypatch.setattr(cli, "_remote", lambda _: setup.client)
    env = {
        "EAR_LIBRECHAT_COLLECTION_CHANNEL_ID": "librechat",
        "EAR_LIBRECHAT_FILE_ROOT": str(setup.volume.root),
        "EAR_LIBRECHAT_MATERIAL_ROOT": str(setup.inbox),
        "EAR_LIBRECHAT_EXPORT_ARGV": json.dumps([sys.executable, str(setup.script)]),
    }
    for command in (["run"], ["dry-run"], ["once", "--from-file", str(setup.export)]):
        assert cli.main(command, env) == EXIT_CONFIG
    assert setup.request_count() == 0 and not list(setup.inbox.iterdir())
    capsys.readouterr()

    # Lower the effective byte cap, so we can exercise the overflow without allocating 512 MiB.
    assert materials.MAX_MATERIAL_BYTES == 512 << 20
    monkeypatch.setattr(materials, "MAX_MATERIAL_BYTES", len(raw) - 1)
    assert cli.main(["once"], env) == EXIT_CONFIG
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "material_too_large"
    assert output["material_limit_bytes"] == len(raw) - 1
    assert not output["watermark_advanced"] and "first" not in json.dumps(output)
    assert setup.rows() == [] and setup.state.load() == State() and not setup.storage.events

    # Exactly the cap is accepted, including attachment frames, with no payload in logs.
    monkeypatch.setattr(materials, "MAX_MATERIAL_BYTES", len(raw))
    assert cli.main(["once"], env) == EXIT_OK
    assert "first" not in capsys.readouterr().out
    assert setup.rows()[0][1] == "dispatched"


def test_same_path_replaced_inbox_cannot_bypass_pending_work(setup: _Setup) -> None:
    setup.export.write_bytes(_snapshot("first"))
    assert setup.runner().run_once().exit_code == EXIT_OK
    setup.inbox.rename(setup.inbox.with_name("unmounted"))
    setup.inbox.mkdir(mode=0o700)
    setup.export.write_bytes(_snapshot("second", start=_B))
    assert setup.runner().run_once(force_full=True).status == "material_route_mismatch"
    assert setup.request_count() == 1 and not list(setup.inbox.iterdir())


def test_blob_durability_failure_preserves_pending_and_watermark(
    setup: _Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup.export.write_bytes(_snapshot("first", files=True))

    def disk_error(*args, **kwargs):
        raise OSError("failure persisting attachment")

    with monkeypatch.context() as patch:
        patch.setattr(PrivateVolume, "_sync_blob_path", disk_error)
        assert setup.runner().run_once().status == "material_unavailable"
    assert setup.state.load() == State() and setup.rows()[0][1] == "accepted"
    assert not setup.storage.events
    assert setup.runner().run_once().exit_code == EXIT_OK
    assert setup.request_count() == 1 and len(setup.storage.events) == 3


@pytest.mark.skipif(which("node") is None, reason="native exporter needs Node")
def test_routed_cli_accepts_the_native_exporter_with_fixture_attachments(
    setup: _Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = make_fixture(setup.inbox.parent / "native")
    argv = [
        "node",
        str(EXPORTER),
        "--fixture",
        str(fixture.db_path),
        "--app-dir",
        str(fixture.app),
        "--user-id",
        UID,
        "--request-stdin",
        "--pause-ms",
        "0",
    ]
    monkeypatch.setattr(cli, "_remote", lambda _: setup.client)
    env = {
        "EAR_LIBRECHAT_COLLECTION_CHANNEL_ID": "librechat",
        "EAR_LIBRECHAT_FILE_ROOT": str(setup.volume.root),
        "EAR_LIBRECHAT_MATERIAL_ROOT": str(setup.inbox),
        "EAR_LIBRECHAT_EXPORT_ARGV": json.dumps(argv),
    }
    assert cli.main(["once"], env) == EXIT_OK
    attachments = setup.client.query(Query("chat_attachment", limit=100)).items
    notes = next(row for row in attachments if row.payload["file_id"] == "f-1")
    ref = FileRef.model_validate(notes.payload["file_ref"])
    assert setup.volume.verify(ref) and setup.volume.read_prefix(ref, 100) == NOTES
    assert setup.rows()[0][1] == "dispatched"
