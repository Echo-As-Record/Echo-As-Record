"""Synthetic channel outputs, deterministic projections, and explicit intake delivery."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import cast
from unittest.mock import Mock

import httpx
import pytest
from ear_adapter.config import AdapterConfig
from ear_adapter.convert import FileRef, SpeakerResult
from ear_adapter.ear_api import AudioChunk, SpeechSegment
from ear_adapter.native_channels import CaptureInput
from ear_adapter.native_pipeline import ASRResult, ingest_native
from ear_adapter.runtime import Ingested, Runner
from ear_adapter.testing import FakeLocator, FakeSource, evidence_json
from ear_contracts import new_id
from ear_contracts.sequential import NewSequentialRecord, SequentialRecord
from ear_contracts.source_evidence import SOURCE_EVIDENCE, EvidenceSubmission
from ear_storage_client import MemoryStorage, Query
from ear_storage_client.protocol import Reader
from librechat_adapter import Ingestor, PrivateVolume
from librechat_adapter.sources import ExportRequest, FileSource
from librechat_adapter.testing import conversation, end, header, memory_storage, message

from tools.channel_evidence import (
    Channel,
    ChannelConfig,
    ChannelError,
    legacy_ear,
    librechat,
    manifest,
    run_file,
    run_records,
    uploaded_recording,
)
from tools.channel_evidence.config import PREFIX

START = datetime(2026, 10, 26, 1, 56, tzinfo=UTC)
END = START + timedelta(seconds=5)
ROOT = Path(__file__).resolve().parents[1]


def _receipt(status: int = 200) -> httpx.Response:
    return httpx.Response(
        status, json={"id": new_id(), "outcome": "written" if status == 201 else "deduplicated"}
    )


def _rows(client: Reader, *types: str) -> list[SequentialRecord]:
    return [
        cast(SequentialRecord, item) for kind in types for item in client.query(Query(kind)).items
    ]


def _dump(path: Path, rows: Iterable[SequentialRecord | NewSequentialRecord]) -> Path:
    path.write_text("".join(row.model_dump_json() + "\n" for row in rows), encoding="utf-8")
    return path


@pytest.fixture
def legacy() -> list[SequentialRecord]:
    store = MemoryStorage().client("adapter")
    runner = Runner(
        source=FakeSource({"cap-1": evidence_json()}),
        storage=store,
        locator=FakeLocator(),
        config=AdapterConfig(collection_channel_id="legacy-test"),
    )
    [outcome] = runner.run_once(capture_ids=["cap-1"]).outcomes
    assert isinstance(outcome, Ingested)
    return _rows(store, "transcript_segment", "ambient_sound", "audio_ref", "voiceprint")


@pytest.fixture
def native(tmp_path: Path) -> list[SequentialRecord]:
    store = MemoryStorage().client("adapter")
    payload = b"synthetic input for the recognition provider stub"
    (tmp_path / "sample.wav").write_bytes(payload)
    capture = CaptureInput(
        "capture",
        "ios-test",
        "record",
        "group",
        START,
        END,
        "audio/wav",
        FileRef("sample.wav", hashlib.sha256(payload).hexdigest(), len(payload)),
    )
    chunk = AudioChunk(audio_chunk_id="chunk", started_at=START, ended_at=END, model_version="test")
    segment = SpeechSegment(
        speech_segment_id="segment",
        audio_chunk_id="chunk",
        diarization_scope_id="scope",
        local_speaker_id="A",
        started_at=START,
        ended_at=END,
        original_text="合成发言一",
        overlap=False,
        language="zh",
        model_version="test",
    )
    provider = Mock()
    provider.asr.return_value = ASRResult("complete", (chunk,), (segment,))
    provider.speakers.return_value = (SpeakerResult("resolution", "scope", "A", ("segment",)),)
    provider.ambient.return_value = ()
    outcome = ingest_native(
        capture,
        root=tmp_path,
        provider=provider,
        storage=store,
        config=AdapterConfig(collection_channel_id="native-test"),
    )
    assert isinstance(outcome, Ingested)
    return _rows(store, "transcript_segment", "audio_ref")


@pytest.fixture
def chat(tmp_path: Path) -> list[SequentialRecord]:
    root = tmp_path / "volume"
    root.mkdir(mode=0o700)
    _, store = memory_storage()
    importer = Ingestor(store, PrivateVolume(root))
    file = tmp_path / "export.ndjson"
    source = FileSource(file, max_line_bytes=65536)
    file.write_text(
        "".join(
            [
                header(),
                conversation(title="Synthetic title"),
                message(text="合成发言一"),
                message(
                    "m2", text="Unverified claim", role="assistant", reasoning="private reasoning"
                ),
                end(),
            ]
        ),
        encoding="utf-8",
    )
    with source.open(ExportRequest("full")) as lines:
        assert importer.ingest(lines).complete
    file.write_text(
        "".join(
            [
                header(),
                message(text="Edited user message", updated_at="2026-11-01T11:00:00Z"),
                end(),
            ]
        ),
        encoding="utf-8",
    )
    with source.open(ExportRequest("full")) as lines:
        assert importer.ingest(lines).complete
    return _rows(store, "chat_session", "chat_message")


def _env(root: Path) -> dict[str, str]:
    return {
        prefix + key: value
        for channel, prefix in PREFIX.items()
        for key, value in {
            "INTAKE_URL": "https://intake.example",
            "CHECKPOINT_DIR": str(root),
            "INTAKE_TOKEN": f"test-{channel}",
            "ATTEMPTS": "1",
        }.items()
    }


def _config(root: Path, channel: Channel = "legacy_ear") -> ChannelConfig:
    return ChannelConfig.from_env(channel, _env(root))


def test_file_adapters_use_real_normalizers_and_distinct_identities(
    tmp_path: Path,
    legacy: list[SequentialRecord],
    native: list[SequentialRecord],
    chat: list[SequentialRecord],
) -> None:
    posted: dict[str, list[EvidenceSubmission]] = {}

    def intake(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/v1/source-evidence"
        assert request.headers["content-type"] == "application/json"
        data = json.loads(request.content)
        assert set(data) == {"source_id", "revision", "event_start", "event_end", "kind", "text"}
        assert data["event_start"].endswith("Z") and data["event_end"].endswith("Z")
        posted.setdefault(request.headers["authorization"], []).append(
            EvidenceSubmission.model_validate_json(request.content)
        )
        return _receipt(201)

    for channel, rows in zip(PREFIX, (legacy, native, chat), strict=True):
        cfg = _config(tmp_path / "state", channel)
        file = _dump(tmp_path / f"{channel}.ndjson", rows)
        report = run_file(cfg, file, transport=httpx.MockTransport(intake))
        assert report.acknowledged > 0 and report.already_acknowledged == 0
        report2 = run_file(cfg, file, transport=httpx.MockTransport(intake))
        assert (report2.acknowledged, report2.already_acknowledged) == (0, report.acknowledged)
        assert (cfg.checkpoint_dir / f"{channel}.sqlite3").is_file()

    old, upload, chats = (posted[f"Bearer test-{channel}"] for channel in PREFIX)
    repeated_text = "合成发言一"
    [a, b, c] = [
        next(row for row in rows if row.text == repeated_text) for rows in (old, upload, chats)
    ]
    assert len({a.source_id, b.source_id, c.source_id}) == 3
    assert (a.event_start, a.event_end) == (b.event_start, b.event_end) == (START, END)
    assert a.revision == b.revision == c.revision == 1
    assert len(upload) == 1
    assert any(x.kind == "context" and x.text.startswith("Detected ambient sound:") for x in old)
    [edited] = [row for row in chats if row.revision == 2]
    assert edited.source_id == c.source_id
    assert (
        edited.event_start
        == edited.event_end
        == c.event_start
        == datetime(2026, 11, 1, 10, 0, 1, tzinfo=UTC)
    )
    assert edited.kind == "text"
    assert {row.text for row in chats if row.kind == "context"} == {
        "Conversation title (metadata): Synthetic title",
        "Assistant response (context only): Unverified claim",
    }


def test_newraw_round_trip_and_same_revision_conflict(
    tmp_path: Path, legacy: list[SequentialRecord]
) -> None:
    row = legacy[0]
    new = NewSequentialRecord.model_validate(row.model_dump(exclude={"version", "ingested_at"}))
    a, b = legacy_ear(row), legacy_ear(new)
    assert a and a == b
    cfg = _config(tmp_path / "state")
    saved = _dump(tmp_path / "new.ndjson", [new])
    sink = Mock(return_value=_receipt())
    assert run_file(cfg, saved, transport=httpx.MockTransport(sink)).acknowledged == 1
    changed = new.model_copy(update={"payload": {**new.payload, "text": "different"}})
    with pytest.raises(ChannelError, match="same source revision"):
        run_records(cfg, [changed], transport=httpx.MockTransport(sink))
    assert sink.call_count == 1


def test_partial_progress_retries_same_wire_and_does_not_block_other_lanes(
    tmp_path: Path,
    legacy: list[SequentialRecord],
    native: list[SequentialRecord],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tools.channel_evidence.runner.time.sleep", lambda _: None)
    state = tmp_path / "state"
    cfg = replace(_config(state), attempts=3)
    transcript_rows = [row for row in legacy if row.data_type == "transcript_segment"][:2]
    sent: list[bytes] = []

    def fail(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        if len(sent) == 1:
            return _receipt(201)
        if len(sent) == 2:
            raise httpx.ReadTimeout("private diagnostic")
        return httpx.Response(503, text="private response")

    with pytest.raises(ChannelError, match="normalized record 2: intake unavailable"):
        run_records(cfg, transcript_rows, transport=httpx.MockTransport(fail))
    first, *attempts = sent
    assert len(attempts) == 3 and all(body == attempts[0] != first for body in attempts)

    ok = Mock(return_value=_receipt())
    assert (
        run_records(
            _config(state, "uploaded_recording"), native, transport=httpx.MockTransport(ok)
        ).acknowledged
        == 1
    )
    assert ok.call_args.args[0].headers["authorization"] == "Bearer test-uploaded_recording"
    report = run_records(cfg, transcript_rows, transport=httpx.MockTransport(ok))
    assert (report.acknowledged, report.already_acknowledged) == (1, 1)
    assert ok.call_args.args[0].content == attempts[0]


@pytest.mark.parametrize("status", [307, 401, 403, 409, 422])
def test_permanent_failure_does_not_retry_or_checkpoint(
    status: int, tmp_path: Path, legacy: list[SequentialRecord]
) -> None:
    cfg = replace(_config(tmp_path / "state"), attempts=3)
    sink = Mock(return_value=httpx.Response(status, headers={"Location": "https://bad.example"}))
    with pytest.raises(ChannelError, match=f"HTTP {status}"):
        run_records(cfg, legacy[:1], transport=httpx.MockTransport(sink))
    assert sink.call_count == 1
    sink.return_value = _receipt(201)
    assert run_records(cfg, legacy[:1], transport=httpx.MockTransport(sink)).acknowledged == 1


def test_config_and_checkpoint_are_bound_to_one_lane(tmp_path: Path) -> None:
    state = tmp_path / "state"
    env = _env(state)
    cfg = ChannelConfig.from_env("legacy_ear", env)
    assert cfg.token not in repr(cfg)
    assert set(manifest()["modules"]) == set(PREFIX)
    for channel, value in manifest()["modules"].items():
        assert value["env_prefix"] == PREFIX[channel]
        assert value["settings"]["intake_token"]["type"] == "credential_ref"
        assert value["settings"]["intake_token"]["default"] is None
    assert manifest()["data_type"] == SOURCE_EVIDENCE
    env.pop(PREFIX["legacy_ear"] + "INTAKE_TOKEN")
    with pytest.raises(ChannelError, match="missing or invalid"):
        ChannelConfig.from_env("legacy_ear", env)
    env[PREFIX["legacy_ear"] + "INTAKE_TOKEN"] = env[PREFIX["librechat"] + "INTAKE_TOKEN"]
    with pytest.raises(ChannelError, match="more than one"):
        ChannelConfig.from_env("legacy_ear", env)
    run_records(cfg, [])
    with pytest.raises(ChannelError, match="different channel or intake origin"):
        run_records(replace(cfg, intake_url="https://other.example"), [])
    (state / "legacy_ear.sqlite3").rename(state / "librechat.sqlite3")
    with pytest.raises(ChannelError, match="different channel or intake origin"):
        run_records(_config(state, "librechat"), [])


def test_wrong_lane_and_bad_file_do_not_submit(
    tmp_path: Path, legacy: list[SequentialRecord]
) -> None:
    cfg = _config(tmp_path / "state", "uploaded_recording")
    sink = Mock()
    with pytest.raises(ChannelError, match="not a native recognition output"):
        run_records(cfg, legacy, transport=httpx.MockTransport(sink))
    file = tmp_path / "bad.ndjson"
    file.write_text("not JSON (private input)")
    with pytest.raises(ChannelError, match=r"^invalid normalized record at line 1$"):
        run_file(cfg, file, transport=httpx.MockTransport(sink))
    sink.assert_not_called()
    with pytest.raises(ChannelError, match="not a LibreChat output"):
        librechat(legacy[0])
    with pytest.raises(ChannelError, match="not a native recognition output"):
        uploaded_recording(legacy[0])


def test_cli_is_explicit_and_manifest_does_not_echo_credentials(tmp_path: Path) -> None:
    cli = [sys.executable, str(ROOT / "tools/ear_channel.py")]
    env = {**os.environ, **_env(tmp_path / "unused")}
    result = subprocess.run([*cli, "manifest"], env=env, check=True, capture_output=True, text=True)
    assert "test-legacy_ear" not in result.stdout
    assert json.loads(result.stdout)["modules"].keys() == PREFIX.keys()
    result = subprocess.run([*cli, "submit", "legacy_ear"], env=env, capture_output=True, text=True)
    assert result.returncode == 2 and "--from-file" in result.stderr
    assert not (tmp_path / "unused").exists()


def test_unrecognized_success_does_not_mark_progress(
    tmp_path: Path, legacy: list[SequentialRecord]
) -> None:
    cfg = _config(tmp_path / "state")
    sink = Mock(return_value=httpx.Response(200, json={"status": "ok"}))
    with pytest.raises(ChannelError, match="acknowledgement unknown"):
        run_records(cfg, legacy[:1], transport=httpx.MockTransport(sink))
    sink.return_value = _receipt()
    assert run_records(cfg, legacy[:1], transport=httpx.MockTransport(sink)).acknowledged == 1


def test_cli_posts_to_loopback_with_only_the_selected_bearer(
    tmp_path: Path, native: list[SequentialRecord]
) -> None:
    received: list[tuple[str, str, bytes]] = []

    class Intake(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            received.append(
                (
                    self.path,
                    self.headers["Authorization"],
                    self.rfile.read(int(self.headers["Content-Length"])),
                )
            )
            receipt = json.dumps({"id": new_id(), "outcome": "written"}).encode()
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(receipt)))
            self.end_headers()
            self.wfile.write(receipt)

        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Intake) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            state = tmp_path / "state"
            cfg = _env(state)
            cfg["EAR_CHANNEL_UPLOADED_RECORDING_INTAKE_URL"] = (
                f"http://127.0.0.1:{server.server_port}"
            )
            records = _dump(tmp_path / "native.ndjson", native)
            result = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/ear_channel.py"),
                    "submit",
                    "uploaded_recording",
                    "--from-file",
                    str(records),
                ],
                env={**os.environ, **cfg, "HTTP_PROXY": "http://127.0.0.1:1", "NO_PROXY": ""},
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )
        finally:
            server.shutdown()
            thread.join(timeout=5)
    assert json.loads(result.stdout) == {
        "channel": "uploaded_recording",
        "acknowledged": 1,
        "already_acknowledged": 0,
        "skipped": 1,
    }
    [(path, auth, body)] = received
    assert (path, auth) == ("/v1/source-evidence", "Bearer test-uploaded_recording")
    assert EvidenceSubmission.model_validate_json(body).text == "合成发言一"
    assert sorted(path.name for path in state.iterdir()) == ["uploaded_recording.sqlite3"]
