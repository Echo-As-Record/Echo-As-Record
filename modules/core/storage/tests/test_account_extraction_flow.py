"""Two-account recording upload → recognition → outbox → extraction → Web API.

The accounts share a disposable PostgreSQL daemon, not a database or broker.
Inputs and model responses are synthetic; API, gateway and Storage use loopback HTTP.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import wave
from collections.abc import Iterator
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from ear_adapter.recording_intake import RecordingIntake
from ear_api.multiuser import MultiuserSettings, create_multiuser_app
from ear_contracts import DataChanged, new_id
from ear_extraction.domain import Rule
from ear_extraction.model_io import SYSTEM
from ear_extraction.orchestration import CONSUMER, ExtractionService
from ear_extraction.worker import tick
from ear_llm_gateway import CallRequest, Gateway, GatewayClient, ProviderResult
from ear_llm_gateway.http import create_app as gateway_app
from ear_llm_gateway.journal import Journal
from ear_storage import AuthOperator, PostgresStorage, StorageService, migrate
from ear_storage.auth import IssuedPrincipal
from ear_storage.core_deployment import bootstrap_core, core_identity_policies
from ear_storage.http import create_app as storage_app
from ear_storage.recording_publish import RecordingPublishPolicy
from ear_storage.relay import RelayStore, run_relay
from ear_storage_client import Context, Create
from ear_storage_client.remote import RemoteStorageClient

from .conftest import TestDsn
from .test_account_event_isolation import _broker, _connect, _database
from .test_api_gateway_integration import loopback

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.nats,
    pytest.mark.skipif(sys.platform != "linux", reason="Linux native recording worker"),
]
START, END = "2026-11-05T09:00:00Z", "2026-11-05T09:01:00Z"
INTERVAL = {"start": START, "end": END}
MODEL = "synthetic/model"

PROFILE = "preview-synthetic"
UPLOAD = "/v1/recording-uploads"

# Decode runs in the original worker's WAV path. Only its offline model replies
# are substituted. The fixture derives text from the input bytes, not the account.
RECOGNIZER = """
import io, json, sys, wave
start_flag, start, end_flag, end = sys.argv[1:]
assert (start_flag, end_flag) == ('--started-at', '--ended-at')
with wave.open(io.BytesIO(sys.stdin.buffer.read())) as wav:
    assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16000)
    assert wav.getnframes() == 480000
    pcm = wav.readframes(480000)
value = int.from_bytes(pcm[:2], 'little')
assert value in (101, 202) and pcm == value.to_bytes(2, 'little') * 480000
chunk = dict(audio_chunk_id='chunk', model_version='fixture', started_at=start, ended_at=end)
segment = dict(chunk, speech_segment_id='segment', diarization_scope_id='chunk',
               local_speaker_id='speaker', original_text=f'synthetic waveform {value}',
               language='en', overlap=False)
speaker = dict(resolution_id='resolution', diarization_scope_id='chunk', local_speaker_id='speaker',
               evidence_segment_ids=['segment'], embedding=None, sample_quality=None)
print(json.dumps(dict(status='complete', asr=dict(status='complete', chunks=[chunk],
                     segments=[segment]), speakers=[speaker], ambient=[])))
"""


def _wav(value: int) -> bytes:
    stream = io.BytesIO()
    with wave.open(stream, "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        audio.writeframes(value.to_bytes(2, "little") * 960000)
    return stream.getvalue()


def _native(*args: str) -> None:
    process = subprocess.run(
        [Path(sys.executable).with_name("ear-native-worker"), *args],
        env={},
        capture_output=True,
        timeout=40,
        check=False,
    )
    assert process.returncode == 0 and not process.stderr, process.stdout


class SyntheticProvider:
    def __init__(self) -> None:
        self.calls: list[CallRequest] = []

    def complete(self, call: CallRequest, *, model: str, timeout: float) -> ProviderResult:
        assert model == MODEL
        self.calls.append(call)
        evidence = call.data["evidence"]
        first, last = sorted(evidence, key=lambda row: row["event_start"])
        text = first["text"]
        assert text == last["text"]
        if call.purpose == "selection":
            assert all("id" not in row for row in (first, last))
            (rule,) = call.data["rules"]
            return ProviderResult({"rule_ids": [rule["id"]]})
        ids = [row["id"] for row in (first, last)]
        if call.purpose == "segmentation":
            return ProviderResult(
                {
                    "activities": [
                        {
                            "start": first["event_start"],
                            "end": last["event_end"],
                            "title_md": f"Activity: {text}",
                            "evidence_ids": ids,
                        }
                    ]
                }
            )
        assert call.purpose == "generation"
        return ProviderResult({"body_md": f"# Notes: {text}", "evidence_ids": ids})


@dataclass(frozen=True)
class Lane:
    name: str
    store: PostgresStorage
    relay: RelayStore
    worker: ExtractionService
    provider: SyntheticProvider
    storage_url: str
    api_principal: IssuedPrincipal
    root: Path
    sample: int
    web_token: str = field(repr=False)

    @property
    def text(self) -> str:
        return f"synthetic waveform {self.sample}"

    def settings(self, origin: str) -> dict[str, Any]:
        return {
            "public_origin": origin,
            "storage_url": self.storage_url,
            "recording_intake_root": str(self.root / "spool"),
            "bindings": [
                {
                    "subject": self.name,
                    "role": "user",
                    "token": self.web_token,
                    "storage_token": self.api_principal.token,
                }
            ],
        }

    def headers(self, http: httpx.Client) -> dict[str, str]:
        origin = str(http.base_url).rstrip("/")
        return {"Authorization": f"Bearer {self.web_token}", "Origin": origin}


@pytest.fixture
def extraction_lanes(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[tuple[tuple[Lane, Lane], str]]:
    if os.environ.get("EAR_RUN_NATS_TESTS") != "1":
        pytest.skip("requires EAR_RUN_NATS_TESTS=1 (isolated Docker)")
    if os.environ.get("EAR_RUN_POSTGRES_TESTS") != "1" or os.environ.get("EAR_NATS_TEST_DSN"):
        pytest.fail("requires EAR_RUN_POSTGRES_TESTS=1 and an isolated JetStream fixture")
    admin_dsn: TestDsn = request.getfixturevalue("postgres_server")
    policies = core_identity_policies()
    rule_id = new_id()
    model = tmp_path / "recognizer.py"
    model.write_text(RECOGNIZER)
    with ExitStack() as stack:

        def make_lane(name: str, sample: int) -> Lane:
            dsn = stack.enter_context(_database(admin_dsn))
            broker = stack.enter_context(_broker())
            migrate(dsn)
            bootstrap_core(dsn)
            operator = AuthOperator(dsn)

            def issue(role: str) -> IssuedPrincipal:
                policy = policies[role]
                principal = operator.issue_principal(
                    policy.module, read_types=policy.reads, subscribe_types=policy.subscriptions
                )
                for consumer in policy.consumers:
                    operator.reserve_consumer_identity(consumer, principal.principal_id)
                return principal

            publisher = operator.issue_principal("adapter")
            service = StorageService(
                dsn,
                relay_config=broker,
                recording_publish_policy=RecordingPublishPolicy(publisher.principal_id, PROFILE),
            )
            url = stack.enter_context(loopback(storage_app(service)))
            extraction = issue("extraction")
            client = stack.enter_context(RemoteStorageClient(extraction.token, url))
            writer = stack.enter_context(RemoteStorageClient(issue("llm_gateway").token, url))
            provider = SyntheticProvider()
            journal = stack.enter_context(
                closing(Journal(str(tmp_path / name / "gateway.sqlite3")))
            )
            engine = Gateway(
                callers=lambda token: RemoteStorageClient(token, url),
                writer=writer,
                provider=provider,
                journal=journal,
                aliases={"default": MODEL},
            )
            gateway_url = stack.enter_context(loopback(gateway_app(engine)))
            gateway = stack.enter_context(
                GatewayClient(gateway_url, extraction.token, system=SYSTEM)
            )
            worker = ExtractionService(
                client, gateway, transcript_only=True, activity_min_duration_minutes=1
            )
            root = tmp_path / name
            for child in ("spool", "scratch"):
                (root / child).mkdir(mode=0o700)
            _native("--arm-new-uploads", str(root / "spool"))
            config = root / "recording.json"
            config.touch(mode=0o600, exist_ok=False)
            config.write_text(
                json.dumps(
                    {
                        "spool_root": str(root / "spool"),
                        "scratch_dir": str(root / "scratch"),
                        "offline_isolated": True,
                        "adapter_version": "ear-native/0.1.0+" + PROFILE,
                        "launcher_argv": [sys.executable, "-I", "-B", str(model)],
                        "ffmpeg_path": sys.executable,
                        "ffprobe_path": sys.executable,
                        "storage_url": url,
                        "storage_token": publisher.token,
                    }
                )
            )
            relay = RelayStore(dsn, broker)
            lane = Lane(
                name,
                PostgresStorage(dsn),
                relay,
                worker,
                provider,
                url,
                issue("api_user"),
                root,
                sample,
                secrets.token_urlsafe(32),
            )
            rule = Rule(scope="Synthetic activity", instruction="Write grounded notes")
            client.write(
                [Create("rule", rule_id, rule.model_dump(mode="json"))], Context.system()
            ).check()
            assert asyncio.run(run_relay(relay, once=True)).delivered == 1
            worker.subscribe()
            return lane

        yield (make_lane("alpha", 101), make_lane("beta", 202)), rule_id


def _submit(http: httpx.Client, lane: Lane, request_id: str) -> DataChanged:
    seq = lane.store.commit_seq
    response = http.post(
        "/v1/feedback",
        headers=lane.headers(http),
        json={
            "request_id": request_id,
            "module": "extraction",
            "command": {
                "kind": "extract",
                "interval": INTERVAL,
            },
        },
    )
    assert response.status_code == 202, response.text
    accepted = response.json()
    assert accepted["integration"] == "existing_command"
    assert accepted["business_status"] == "pending"
    ((_, (event,)),) = lane.store.outbox(after=seq)
    assert isinstance(event, DataChanged)
    assert (event.data_type, event.data_id, event.root_feedback_id) == (
        "feedback",
        accepted["feedback_id"],
        accepted["feedback_id"],
    )
    return event


def _get(http: httpx.Client, lane: Lane, path: str, **params: str) -> dict[str, Any]:
    response = http.get(path, headers=lane.headers(http), params=params)
    assert response.status_code == 200, response.text
    return response.json()


async def _assert_acked(relay: RelayStore, event: DataChanged) -> None:
    broker = relay.config
    async with _connect(broker, token=broker.token) as nc:
        js = nc.jetstream(timeout=2)
        message = await js.get_last_msg(broker.stream, f"{broker.prefix}.data_changed.feedback.api")
        assert message.data is not None
        assert DataChanged.model_validate_json(message.data) == event
        (consumer,) = await js.consumers_info(broker.stream)
        assert consumer.ack_floor is not None
        assert consumer.ack_floor.stream_seq == message.seq
        assert consumer.num_ack_pending == 0


def _capture(http: httpx.Client, lane: Lane, peer: Lane) -> list[str]:
    audio = _wav(lane.sample)
    headers = lane.headers(http) | {
        "Content-Type": "audio/wav",
        "X-Recording-Started-At": START,
    }
    accepted = http.post(UPLOAD, headers=headers, content=audio)
    assert accepted.status_code == 202, accepted.text
    receipt = accepted.json()["id"]
    assert accepted.json()["state"] == "queued"
    assert http.get(f"{UPLOAD}/{receipt}", headers=peer.headers(http)).status_code == 404
    replay = http.post(UPLOAD, headers=headers, content=audio)
    assert replay.status_code == 200
    assert replay.json()["id"] == receipt and replay.json()["duplicate"] is True
    _native("--config", str(lane.root / "recording.json"), "--once")
    assert _get(http, lane, f"{UPLOAD}/{receipt}")["state"] == "succeeded"
    (reference,) = _get(http, lane, "/v1/records/audio_ref", **INTERVAL)["items"]
    assert RecordingIntake(lane.root / "spool").published_audio_ref_id(receipt) == reference["id"]
    assert (lane.root / "spool" / reference["payload"]["file_ref"]["path"]).read_bytes() == audio
    rows = _get(http, lane, "/v1/records/transcript_segment", **INTERVAL)["items"]
    assert len(rows) == 2 and {r["payload"]["text"] for r in rows} == {lane.text}
    assert {r["payload"]["audio_ref_id"] for r in rows} == {reference["id"]}
    assert (
        http.get(f"/v1/records/audio_ref/{reference['id']}", headers=peer.headers(http)).status_code
        == 404
    )
    assert asyncio.run(run_relay(lane.relay, once=True)).delivered == 5
    return [row["id"] for row in sorted(rows, key=lambda row: row["event_start"])]


def _browser(origin: str, lanes: tuple[Lane, Lane], tmp_path: Path) -> None:
    node = shutil.which("node")
    assert node is not None, "EAR_WORKSPACE_BROWSER requires Node with fetch and WebSocket"
    chrome = os.environ.get("EAR_CHROME")
    if chrome is None:
        candidates = sorted(
            (Path.home() / ".cache/ms-playwright").glob(
                "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell"
            )
        )
        assert candidates, "EAR_WORKSPACE_BROWSER requires Chromium; configure EAR_CHROME"
        chrome = str(candidates[-1])
    assert Path(chrome).is_absolute(), "EAR_CHROME must be an absolute binary path"
    output = subprocess.run(
        [
            node,
            str(Path(__file__).with_name("account_flow_browser.js")),
            chrome,
            str(tmp_path / "chromium"),
            origin,
            START[:10],
        ],
        input=json.dumps([{"token": lane.web_token, "text": lane.text} for lane in lanes]),
        env={"PATH": os.defpath, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
        timeout=35,
    )
    assert output.returncode == 0, output.stderr


def test_account_extraction_flow(
    extraction_lanes: tuple[tuple[Lane, Lane], str], tmp_path: Path
) -> None:
    (a, b), rule_id = extraction_lanes

    def app_for_origin(origin: str):
        settings = MultiuserSettings.model_validate(
            {"accounts": [a.settings(origin), b.settings(origin)]}
        )
        return create_multiuser_app(settings)

    with (
        loopback(app_for_origin=app_for_origin) as api_url,
        httpx.Client(base_url=api_url, trust_env=False, timeout=15) as http,
    ):
        transcripts = {lane.name: _capture(http, lane, peer) for lane, peer in ((a, b), (b, a))}
        assert set(transcripts[a.name]).isdisjoint(transcripts[b.name])
        request_id = new_id()  # Same client request ID, different subjects/data.
        event_a, event_b = (_submit(http, lane, request_id) for lane in (a, b))
        assert event_a.data_id != event_b.data_id
        lanes = ((a, event_a, event_b), (b, event_b, event_a))
        for lane, event, _ in lanes:
            status_url = f"/v1/feedback/{event.data_id}/status"
            # A tick cannot admit feedback until its own relay publishes, even after its peer ran.
            tick(lane.worker)
            assert _get(http, lane, status_url)["status"] == "pending"
            assert _get(http, lane, "/v1/timeline", **INTERVAL)["items"] == []
            assert _get(http, lane, "/v1/records/artifact", **INTERVAL)["items"] == []
            assert not lane.provider.calls

            assert asyncio.run(run_relay(lane.relay, once=True)).delivered == 1
            tick(lane.worker)
            status = _get(http, lane, status_url)
            assert (status["status"], status["completion_source"], status["run_id"]) == (
                "succeeded",
                "extraction_run",
                event.event_id,
            ), (status, [(r.id, r.payload.get("error")) for r in lane.worker.runs()])
            asyncio.run(_assert_acked(lane.relay, event))

        outputs = []
        for lane, event, peer_event in lanes:
            assert lane.worker.storage.is_processed(CONSUMER, event.event_id)
            assert not lane.worker.storage.is_processed(CONSUMER, peer_event.event_id)
            calls = lane.provider.calls
            assert [call.purpose for call in calls] == ["segmentation", "selection", "generation"]
            for call in calls:
                assert (call.run_id, call.root_feedback_id) == (event.event_id, event.data_id)
                assert [row["text"] for row in call.data["evidence"]] == [lane.text, lane.text]

            (activity,) = _get(http, lane, "/v1/timeline", **INTERVAL)["items"]
            (note,) = _get(http, lane, "/v1/records/artifact", **INTERVAL)["items"]
            assert activity["payload"]["title_md"] == f"Activity: {lane.text}"
            assert (activity["event_start"], activity["event_end"]) == (START, END)
            assert note["payload"]["body_md"] == f"# Notes: {lane.text}"
            assert note["payload"]["activity_id"] == activity["id"]
            assert note["payload"]["rule_id"] == rule_id
            assert note["payload"]["run_id"] == event.event_id
            for record in (activity, note):
                assert (record["writer"], record["root_feedback_id"]) == (
                    "extraction",
                    event.data_id,
                )
                assert record["payload"]["evidence_ids"] == transcripts[lane.name]
            outputs.append(
                (
                    f"/v1/feedback/{event.data_id}/status",
                    f"/v1/records/activity/{activity['id']}",
                    f"/v1/records/artifact/{note['id']}",
                )
            )

        for lane, own_paths, peer_paths in (
            (a, outputs[0], outputs[1]),
            (b, outputs[1], outputs[0]),
        ):
            for own_path, peer_path in zip(own_paths, peer_paths, strict=True):
                _get(http, lane, own_path)
                missing = http.get(peer_path, headers=lane.headers(http))
                assert missing.status_code == 404 and missing.json() == {"code": "not_found"}

        if os.environ.get("EAR_WORKSPACE_BROWSER") == "1":
            _browser(api_url, (a, b), tmp_path)
