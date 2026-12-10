"""Two-account recording upload → recognition → outbox → extraction → Web API.

The accounts share a disposable PostgreSQL daemon, not a database or broker.
Production account settings enable each lane and configure its model profile.
The shared recording slot launches the installed native worker; extraction uses
the real host CLI. Only recognition and upstream model HTTP are substituted;
API, gateway and Storage use loopback HTTP.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import secrets
import shutil
import subprocess
import sys
import time
import wave
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from ear_adapter.recording_intake import RecordingIntake
from ear_api.multiuser import MultiuserSettings, create_multiuser_app
from ear_contracts import DataChanged, SystemRecord, new_id
from ear_extraction.domain import Rule
from ear_extraction.orchestration import CONSUMER
from ear_llm_gateway import Gateway
from ear_llm_gateway.account_profile import AccountProfileProvider
from ear_llm_gateway.http import create_app as gateway_app
from ear_llm_gateway.journal import Journal
from ear_storage import AuthOperator, PostgresStorage, StorageService, migrate
from ear_storage.auth import IssuedPrincipal
from ear_storage.core_deployment import bootstrap_core, core_identity_policies
from ear_storage.http import create_app as storage_app
from ear_storage.recording_publish import RecordingPublishPolicy
from ear_storage.relay import RelayStore, run_relay
from ear_storage_client import Context, Create, PermissionDenied, Query
from ear_storage_client.remote import RemoteStorageClient

from .conftest import TestDsn
from .test_account_configuration_flow import ALPHA, APPROVED, BRAVO, MODEL, _assert_public_profile
from .test_account_event_isolation import _broker, _connect, _database
from .test_api_gateway_integration import loopback

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.nats,
    pytest.mark.skipif(sys.platform != "linux", reason="Linux native recording worker"),
]
START, END = "2026-11-05T09:00:00Z", "2026-11-05T09:01:00Z"
INTERVAL = {"start": START, "end": END}
REPO = Path(__file__).resolve().parents[4]
WORKER = REPO / "tools/mvp_worker.py"
SLOT = REPO / "deploy/account-runtime/recording_slot.py"
PURPOSES = ("segmentation", "generation")

PROFILE = "preview-synthetic"
UPLOAD = "/v1/recording-uploads"
CONTROLS = "/v1/settings/module-controls"
VIEWS = "/v1/web-views"
RECORDING, NOTES = "recording_upload", "activity_notes"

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


class SyntheticModelHTTP:
    """Stand in only for the upstream HTTP server; serve the worker's real schema."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content)
        message = json.loads(body["messages"][-1]["content"])
        first, last = sorted(message["data"]["evidence"], key=lambda row: row["event_start"])
        text = first["text"]
        assert text == last["text"]
        ids = [first["id"], last["id"]]
        properties = message["output_schema"]["properties"]
        if "activities" in properties:
            output = {
                "activities": [
                    {
                        "start": first["event_start"],
                        "end": last["event_end"],
                        "title_md": f"Activity: {text}",
                        "evidence_ids": ids,
                    }
                ]
            }
        else:
            assert "body_md" in properties
            output = {"body_md": f"# Notes: {text}", "evidence_ids": ids}
        reply = {
            "id": "synthetic-completion",
            "object": "chat.completion",
            "created": 1,
            "model": "fixture/provider-echo",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": json.dumps(output)},
                }
            ],
        }
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=httpx.ByteStream(json.dumps(reply).encode()),
        )


def _slot(root: Path, flag: str) -> dict[str, Any]:
    child = subprocess.run(
        [sys.executable, "-B", str(SLOT), "--root", str(root), flag],
        env={},
        capture_output=True,
        timeout=50,
        check=False,
    )
    assert child.returncode == 0 and not child.stderr, child.stdout
    return json.loads(child.stdout)


def _private_config(path: Path, config: dict[str, Any]) -> None:
    with path.open("x") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(config, stream)


@contextmanager
def _worker(root: Path) -> Iterator[subprocess.Popen[str]]:
    with subprocess.Popen(
        [sys.executable, "-I", "-B", str(WORKER), "--config", str(root / "extraction.json")],
        env={},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
            try:
                _, stderr = child.communicate(timeout=25)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate(timeout=5)
                pytest.fail("extraction CLI did not shut down after SIGTERM")
            assert child.returncode == 0 and not stderr, (child.returncode, stderr)


@dataclass(frozen=True)
class Lane:
    name: str
    store: PostgresStorage
    relay: RelayStore
    extraction: RemoteStorageClient
    audit: RemoteStorageClient
    upstream: SyntheticModelHTTP
    storage_url: str
    api_principal: IssuedPrincipal
    root: Path
    profile_file: Path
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
            "recording_intake_owner": self.name,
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
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[tuple[Lane, Lane], str]]:
    if os.environ.get("EAR_RUN_NATS_TESTS") != "1":
        pytest.skip("requires EAR_RUN_NATS_TESTS=1 (isolated Docker)")
    if os.environ.get("EAR_RUN_POSTGRES_TESTS") != "1" or os.environ.get("EAR_NATS_TEST_DSN"):
        pytest.fail("requires EAR_RUN_POSTGRES_TESTS=1 and an isolated JetStream fixture")
    admin_dsn: TestDsn = request.getfixturevalue("postgres_server")
    policies = core_identity_policies()
    rule_id = new_id()
    host = tmp_path / "recording-host"
    controls = tmp_path / "module-settings"
    for directory in (host, host / "slot", controls):
        directory.mkdir(mode=0o700)
    _private_config(host / "recording-slot.json", {"lanes": ["alpha", "beta"]})
    assert _slot(host, "--init") == {"status": "initialized"}
    model = tmp_path / "recognizer.py"
    model.write_text(RECOGNIZER)
    # AccountProfileProvider raises these logger levels process-wide.
    for name in ("httpx", "httpcore"):
        logger = logging.getLogger(name)
        monkeypatch.setattr(logger, "level", logger.level)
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
            root = host / name
            root.mkdir(mode=0o700)
            for child in ("spool", "scratch", "worker-policy", "extraction-state"):
                (root / child).mkdir(mode=0o700)
            _private_config(root / "runtime.json", {"subject": name, "policy_root": str(controls)})
            profiles = tmp_path / f"profile-{name}"
            profiles.mkdir(mode=0o700)
            profile_file = profiles / "model.json"
            upstream = SyntheticModelHTTP()
            journal = stack.enter_context(closing(Journal(str(root / "gateway.sqlite3"))))
            engine = Gateway(
                callers=lambda token: RemoteStorageClient(token, url),
                writer=writer,
                provider=AccountProfileProvider(
                    profile_file=profile_file,
                    approved_base_urls=APPROVED,
                    transport=httpx.MockTransport(upstream),
                ),
                journal=journal,
                aliases={"default": "default"},
            )
            gateway_url = stack.enter_context(loopback(gateway_app(engine)))
            _private_config(
                root / "extraction.json",
                {
                    "module": "extraction",
                    "storage_url": url,
                    "storage_token": extraction.token,
                    "consumer": CONSUMER,
                    "journal_namespace": name,
                    "state_dir": str(root / "extraction-state"),
                    "gateway_url": gateway_url,
                    "model": "default",
                    "poll_seconds": 0.2,
                    "timeout": 20,
                    "gateway_timeout": 10,
                    "transcript_only": True,
                    "transcript_summary_rule_id": rule_id,
                    "transcript_windows": [INTERVAL],
                    "activity_min_duration_minutes": 1,
                },
            )
            _native("--arm-new-uploads", str(root / "spool"))
            _private_config(
                root / "recording.json",
                {
                    "spool_root": str(root / "spool"),
                    "scratch_dir": str(root / "scratch"),
                    "module_state_dir": str(root / "worker-policy"),
                    "offline_isolated": True,
                    "adapter_version": "ear-native/0.1.0+" + PROFILE,
                    "launcher_argv": [sys.executable, "-I", "-B", str(model)],
                    "ffmpeg_path": sys.executable,
                    "ffprobe_path": sys.executable,
                    "storage_url": url,
                    "storage_token": publisher.token,
                },
            )
            relay = RelayStore(dsn, broker)
            rule = Rule(scope="Synthetic activity", instruction="Write grounded notes")
            client.write(
                [Create("rule", rule_id, rule.model_dump(mode="json"))], Context.system()
            ).check()
            assert asyncio.run(run_relay(relay, once=True)).delivered == 1
            return Lane(
                name,
                PostgresStorage(dsn),
                relay,
                client,
                writer,
                upstream,
                url,
                issue("api_user"),
                root,
                profile_file,
                sample,
                secrets.token_urlsafe(32),
            )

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


def _wait_ready(lane: Lane, worker: subprocess.Popen[str]) -> None:
    # "ready" follows the first poll/drain cycle, not just process startup.
    health = lane.root / "extraction-state" / "health.json"
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        assert worker.poll() is None, f"{lane.name}: extraction CLI exited"
        if health.exists():
            state = json.loads(health.read_bytes())
            if state["status"] == "ready":
                assert state["pid"] == worker.pid
                return
        time.sleep(0.02)
    pytest.fail(f"{lane.name}: extraction CLI not ready")


def _extract(
    http: httpx.Client, lane: Lane, worker: subprocess.Popen[str], event: DataChanged
) -> SystemRecord:
    status_url = f"/v1/feedback/{event.data_id}/status"
    # The live CLI cannot admit unpublished feedback, even after its peer ran.
    assert worker.poll() is None, f"{lane.name}: extraction CLI exited"
    assert _get(http, lane, status_url)["status"] == "pending"
    assert lane.extraction.manual_feedback_event(event.data_id) is None  # Not published yet.
    assert not lane.extraction.is_processed(CONSUMER, event.event_id)
    assert _get(http, lane, "/v1/timeline", **INTERVAL)["items"] == []
    assert _get(http, lane, "/v1/records/artifact", **INTERVAL)["items"] == []
    assert not lane.upstream.requests

    assert asyncio.run(run_relay(lane.relay, once=True)).delivered == 1
    # Proof and ordinary subscriber name the identical run; this read never ACKs a delivery.
    assert lane.extraction.manual_feedback_event(event.data_id) == event
    assert lane.extraction.manual_feedback_event(event.event_id) is None
    with pytest.raises(PermissionDenied):
        lane.audit.manual_feedback_event(event.data_id)
    deadline = time.monotonic() + 40
    while True:
        assert worker.poll() is None, f"{lane.name}: extraction CLI exited"
        status = _get(http, lane, status_url)
        if status["status"] not in {"pending", "queued", "running"} or time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    run = lane.extraction.get_system_record(event.event_id)
    assert (status["status"], status.get("completion_source"), status.get("run_id")) == (
        "succeeded",
        "extraction_run",
        event.event_id,
    ), (status, run.payload.get("error") if run else None)
    assert run is not None
    asyncio.run(_assert_acked(lane.relay, event))
    assert lane.extraction.is_processed(CONSUMER, event.event_id)
    return run


def _assert_model_trace(
    lane: Lane,
    event: DataChanged,
    run: SystemRecord,
    profile: tuple[str, str, str],
    transcripts: list[str],
) -> set[str]:
    base, model, key = profile
    for request, purpose in zip(lane.upstream.requests, PURPOSES, strict=True):
        assert (request.method, str(request.url)) == ("POST", base + "/chat/completions")
        assert request.headers.get_list("authorization") == ["Bearer " + key]
        body = json.loads(request.content)
        assert body["model"] == model
        message = json.loads(body["messages"][-1]["content"])
        fields = message["output_schema"]["properties"]
        assert ("activities" if purpose == "segmentation" else "body_md") in fields
        evidence = message["data"]["evidence"]
        assert [row["text"] for row in evidence] == [lane.text, lane.text]
        assert [row["id"] for row in evidence] == transcripts

    intents = run.payload["gateway_calls"]
    assert [(c["purpose"], c["state"]) for c in intents] == [
        (purpose, "returned") for purpose in PURPOSES
    ]
    records = {row.id: row for row in lane.audit.query(Query("llm_call")).items}
    assert records.keys() == {call["call_id"] for call in intents}
    for call in intents:
        row = records[call["call_id"]].payload
        assert (row["caller_module"], row["status"], row["model"], row["purpose"]) == (
            "extraction",
            "success",
            model,
            call["purpose"],
        )
        assert row["root_feedback_id"] == event.data_id
        assert row.keys().isdisjoint({"request_text", "response_text"})
        assert all(secret not in json.dumps(row) for _, _, secret in (ALPHA, BRAVO))
    return set(records)


def _catalog(http: httpx.Client, lane: Lane | None, *expected: str) -> None:
    response = http.get(VIEWS, headers=lane.headers(http) if lane is not None else {})
    assert response.status_code == 200, response.text
    assert sorted(row["id"] for row in response.json()["modules"]) == sorted(expected)


def _toggle(http: httpx.Client, lane: Lane, module: str, enabled: bool, revision: int) -> None:
    response = http.put(
        f"{CONTROLS}/{module}",
        headers=lane.headers(http),
        json={"enabled": enabled, "expected_revision": revision},
    )
    assert response.status_code == 200, response.text
    row = response.json()
    assert (row["scope"], row["id"], row["revision"]) == ("account", module, revision + 1)
    assert row["enabled"] is enabled and row["effective_enabled"] is enabled


def _upload(http: httpx.Client, lane: Lane, audio: bytes) -> httpx.Response:
    return http.post(
        UPLOAD,
        headers=lane.headers(http)
        | {
            "Content-Type": "audio/wav",
            "X-Recording-Started-At": START,
        },
        content=audio,
    )


def _assert_upload_disabled(http: httpx.Client, lane: Lane, audio: bytes) -> None:
    denied = _upload(http, lane, audio)
    assert denied.status_code == 503 and denied.json() == {"code": "recording_upload_disabled"}


def _queue(http: httpx.Client, lane: Lane, peer: Lane) -> str:
    audio = _wav(lane.sample)
    accepted = _upload(http, lane, audio)
    assert accepted.status_code == 202, accepted.text
    receipt = accepted.json()["id"]
    assert accepted.json()["state"] == "queued"
    assert http.get(f"{UPLOAD}/{receipt}", headers=peer.headers(http)).status_code == 404
    replay = _upload(http, lane, audio)
    assert replay.status_code == 200
    assert replay.json()["id"] == receipt and replay.json()["duplicate"] is True
    return receipt


def _published(http: httpx.Client, lane: Lane, peer: Lane, receipt: str) -> list[str]:
    assert _get(http, lane, f"{UPLOAD}/{receipt}")["state"] == "succeeded"
    (reference,) = _get(http, lane, "/v1/records/audio_ref", **INTERVAL)["items"]
    assert RecordingIntake(lane.root / "spool").published_audio_ref_id(receipt) == reference["id"]
    assert (lane.root / "spool" / reference["payload"]["file_ref"]["path"]).read_bytes() == _wav(
        lane.sample
    )
    rows = _get(http, lane, "/v1/records/transcript_segment", **INTERVAL)["items"]
    assert len(rows) == 2 and {r["payload"]["text"] for r in rows} == {lane.text}
    assert {r["payload"]["audio_ref_id"] for r in rows} == {reference["id"]}
    assert (
        http.get(f"/v1/records/audio_ref/{reference['id']}", headers=peer.headers(http)).status_code
        == 404
    )
    assert asyncio.run(run_relay(lane.relay, once=True)).delivered == 5
    return [row["id"] for row in sorted(rows, key=lambda row: row["event_start"])]


def _browser(origin: str, lanes: tuple[Lane, Lane], tmp_path: Path, *, paused: Lane) -> None:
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
        input=json.dumps(
            [
                {
                    "token": lane.web_token,
                    "text": lane.text,
                    "views": ["activity-notes"]
                    if lane is paused
                    else ["activity-notes", "recording"],
                }
                for lane in lanes
            ]
        ),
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
    host = tmp_path / "recording-host"

    def app_for_origin(origin: str):
        settings = MultiuserSettings.model_validate(
            {
                "mode": "production",
                "accounts": [a.settings(origin), b.settings(origin)],
                "account_module_settings_directory": tmp_path / "module-settings",
                "account_model_profile_files": {lane.name: lane.profile_file for lane in (a, b)},
                "approved_model_base_urls": APPROVED,
            }
        )
        return create_multiuser_app(settings)

    with (
        loopback(app_for_origin=app_for_origin) as api_url,
        httpx.Client(base_url=api_url, trust_env=False, timeout=15) as http,
    ):
        for lane, profile in ((a, ALPHA), (b, BRAVO)):
            _assert_public_profile(http.get(MODEL, headers=lane.headers(http)), 1)
            base, model, key = profile
            saved = http.put(
                MODEL,
                headers=lane.headers(http),
                json={"expected_revision": 1, "base_url": base, "model": model, "api_key": key},
            )
            _assert_public_profile(saved, 2, profile)
            assert not lane.upstream.requests

        _catalog(http, None)
        _catalog(http, a)
        _catalog(http, b)
        _assert_upload_disabled(http, a, _wav(a.sample))
        assert _slot(host, "--once") == {"status": "no_enabled_lane"}

        _toggle(http, a, RECORDING, True, revision=1)
        _toggle(http, a, NOTES, True, revision=1)
        _catalog(http, a, RECORDING, NOTES)
        _catalog(http, b)
        _assert_upload_disabled(http, b, _wav(b.sample))
        assert _get(http, b, UPLOAD)["items"] == []
        receipt_a = _queue(http, a, b)

        _toggle(http, b, RECORDING, True, revision=1)
        _toggle(http, b, NOTES, True, revision=1)
        _catalog(http, b, RECORDING, NOTES)
        receipt_b = _queue(http, b, a)
        assert _slot(host, "--once") == {"status": "published", "lane": a.name}
        assert _get(http, b, f"{UPLOAD}/{receipt_b}")["state"] == "queued"
        transcript_a = _published(http, a, b, receipt_a)
        assert _slot(host, "--once") == {"status": "published", "lane": b.name}
        transcript_b = _published(http, b, a, receipt_b)
        assert _slot(host, "--pending") == {"status": "clear"}
        transcripts = {a.name: transcript_a, b.name: transcript_b}
        assert set(transcript_a).isdisjoint(transcript_b)
        # Register the consumers before committing feedback: the CLI does not replay history.
        with ExitStack() as processes:
            workers = {lane.name: processes.enter_context(_worker(lane.root)) for lane in (a, b)}
            for lane in (a, b):
                _wait_ready(lane, workers[lane.name])
            request_id = new_id()  # Same client request ID, different subjects/data.
            event_a, event_b = (_submit(http, lane, request_id) for lane in (a, b))
            assert event_a.data_id != event_b.data_id
            lanes = ((a, event_a, event_b, ALPHA), (b, event_b, event_a, BRAVO))
            audit_ids: dict[str, set[str]] = {}
            outputs = []
            for lane, event, peer_event, profile in lanes:
                run = _extract(http, lane, workers[lane.name], event)
                assert not lane.extraction.is_processed(CONSUMER, peer_event.event_id)
                assert lane.extraction.get_system_record(peer_event.event_id) is None
                audit_ids[lane.name] = _assert_model_trace(
                    lane, event, run, profile, transcripts[lane.name]
                )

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

        assert audit_ids[a.name].isdisjoint(audit_ids[b.name])
        for lane, peer in ((a, b), (b, a)):
            for call_id in audit_ids[peer.name]:
                assert lane.audit.get_system_record(call_id) is None

        # Pausing alpha hides only its recording app, not its existing history.
        _toggle(http, a, RECORDING, False, revision=2)
        new_audio = _wav(303)  # Distinct from both processed WAVs; only test admission.
        _assert_upload_disabled(http, a, new_audio)
        _catalog(http, a, NOTES)
        _catalog(http, b, RECORDING, NOTES)
        _catalog(http, None)
        for lane, receipt_id, enabled in ((a, receipt_a, False), (b, receipt_b, True)):
            receipt_url = f"{UPLOAD}/{receipt_id}"
            receipt = _get(http, lane, receipt_url)
            assert (receipt["id"], receipt["state"]) == (receipt_id, "succeeded")
            history = _get(http, lane, UPLOAD)
            assert history["enabled"] is enabled and history["items"] == [receipt]
            result = _get(http, lane, receipt_url + "/result")
            assert {
                row["id"]: row["text"] for row in result["transcript"]["items"]
            } == dict.fromkeys(transcripts[lane.name], lane.text)

        # The very same fresh upload alpha could not submit still queues for beta.
        accepted = _upload(http, b, new_audio)
        assert accepted.status_code == 202, accepted.text
        queued = accepted.json()
        assert queued["id"] != receipt_b and queued["state"] == "queued"
        assert queued["duplicate"] is False

        for lane, own_paths, peer_paths in (
            (a, outputs[0], outputs[1]),
            (b, outputs[1], outputs[0]),
        ):
            for own_path, peer_path in zip(own_paths, peer_paths, strict=True):
                _get(http, lane, own_path)
                missing = http.get(peer_path, headers=lane.headers(http))
                assert missing.status_code == 404 and missing.json() == {"code": "not_found"}

        if os.environ.get("EAR_WORKSPACE_BROWSER") == "1":
            _browser(api_url, (a, b), tmp_path, paused=a)
