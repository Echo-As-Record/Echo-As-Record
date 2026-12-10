"""C32 on disposable Linux Docker: two new ordinary accounts from Chromium to notes.

Run with EAR_RUN_POSTGRES_TESTS=1 EAR_RUN_NATS_TESTS=1 EAR_WORKSPACE_BROWSER=1.
Each browser creates and initializes a new account, configures its own gateway
and module switches, uploads its WAV, manually submits extraction, checks status
and browses notes. HTTPX checks isolation including the two prebound accounts.
Both new lanes use the real managed host dispatcher;
there is no deployed Web service or daemon scheduler.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import secrets
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import wave
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import TypedDict

import httpx
import psycopg
import pytest
from ear_adapter.recording_intake import RecordingIntake
from ear_api.account_directory import AccountDirectory
from ear_api.managed_accounts_http import ACCOUNT_RUNTIME, ACCOUNTS, ME
from ear_api.multiuser import MultiuserSettings, create_multiuser_app
from ear_api.runtime_projection import RuntimeLane
from ear_contracts import DataChanged, new_id
from ear_extraction.domain import Rule
from ear_extraction.orchestration import CONSUMER
from ear_storage_client import Context, Create, Query
from ear_storage_client.remote import RemoteStorageClient
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import SecretStr

from .test_account_configuration_flow import MODEL
from .test_account_event_isolation import _connect
from .test_account_extraction_flow import (
    CONTROLS,
    INTERVAL,
    NOTES,
    RECORDING,
    REPO,
    START,
    UPLOAD,
    _wav,
)
from .test_api_gateway_integration import loopback

DEPLOY = REPO / "deploy/account-runtime"
sys.path.insert(0, str(DEPLOY))
try:
    import managed_dispatch
    import provision_accounts as provision
    import provision_local as local
finally:
    sys.path.pop(0)

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.nats,
    pytest.mark.skipif(sys.platform != "linux", reason="requires native Linux host runtime"),
]
SUBJECTS = {"alpha": 101, "beta": 202, "charlie": 303, "delta": 404}
DYNAMIC = "charlie"
SECOND = "delta"
MANAGED_INTERVAL = {"start": START, "end": f"{START[:10]}T09:01:30Z"}
MANAGED_CHUNKS = 3

# wav is decoded/split by the real native worker, which supplies the timestamps.
# Only the recognizer reply is synthetic; the evidence is derived from actual PCM.
RECOGNIZER = """
import io, json, sys, wave
start_flag, start, end_flag, end = sys.argv[1:]
assert (start_flag, end_flag) == ('--started-at', '--ended-at')
with wave.open(io.BytesIO(sys.stdin.buffer.read())) as wav:
    assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16000)
    assert wav.getnframes() == 480000
    pcm = wav.readframes(wav.getnframes())
sample = int.from_bytes(pcm[:2], 'little')
assert sample in (101, 202, 303, 404) and pcm == sample.to_bytes(2, 'little') * 480000
chunk = dict(audio_chunk_id='chunk', model_version='fixture', started_at=start, ended_at=end)
segment = dict(chunk, speech_segment_id='segment', diarization_scope_id='chunk',
               local_speaker_id='speaker', original_text=f'synthetic waveform {sample}',
               language='en', overlap=False)
speaker = dict(resolution_id='resolution', diarization_scope_id='chunk', local_speaker_id='speaker',
               evidence_segment_ids=['segment'], embedding=None, sample_quality=None)
print(json.dumps(dict(status='complete', asr=dict(status='complete', chunks=[chunk],
                     segments=[segment]), speakers=[speaker], ambient=[])))
"""

# Run the stock provision_lane.main in a child with *only* its upstream provider
# transport replaced. No network request can reach an external model provider.
# The fake must see the correct account-local profile and its own WAV evidence
# before returning schema/conversation-shaped output through the real Gateway.
SERVE = """
import functools, json, sys
import httpx
sys.path.insert(0, sys.argv.pop(1))
import provision_lane
base, model, key, text = json.load(sys.stdin)

def upstream(request):
    assert request.method == 'POST' and str(request.url) == base + '/chat/completions'
    assert request.headers.get_list('authorization') == ['Bearer ' + key]
    body = json.loads(request.content)
    assert body['model'] == model
    message = json.loads(body['messages'][-1]['content'])
    evidence = sorted(message['data']['evidence'], key=lambda row: row['event_start'])
    assert len(evidence) == (3 if text.endswith(('303', '404')) else 2)
    assert all(row['text'] == text for row in evidence)
    first, last = evidence[0], evidence[-1]
    ids = [first['id'], last['id']]
    properties = message['output_schema']['properties']
    if 'activities' in properties:
        output = {'activities': [{'start': first['event_start'], 'end': last['event_end'],
                   'title_md': 'Activity: ' + text, 'evidence_ids': ids}]}
    else:
        assert 'body_md' in properties
        output = {'body_md': '# Notes: ' + text, 'evidence_ids': ids}
    reply = dict(id='fixture', object='chat.completion', created=1, model=model,
                 choices=[dict(index=0, finish_reason='stop',
                               message=dict(role='assistant', content=json.dumps(output)))])
    return httpx.Response(200, headers={'content-type': 'application/json'},
                          stream=httpx.ByteStream(json.dumps(reply).encode()))

# The shared lane policy resolves the stock provider lazily. Keep the real policy,
# profile and Gateway, and substitute only the external completion transport.
from ear_llm_gateway import account_profile
account_profile.AccountProfileProvider = functools.partial(
    account_profile.AccountProfileProvider, transport=httpx.MockTransport(upstream))
raise SystemExit(provision_lane.main())
"""


def _text(subject: str) -> str:
    return f"synthetic waveform {SUBJECTS[subject]}"


def _dir(directory: Path) -> Path:
    directory.mkdir(mode=0o700)
    return directory


def _line(child: subprocess.Popen, label: str, *, timeout: float) -> bytes:
    assert child.stdout is not None
    assert select.select([child.stdout], [], [], timeout)[0], f"{label}: no response"
    return child.stdout.readline()


def _stop(child: subprocess.Popen, *, group: bool = False) -> None:
    try:
        if child.stdin and not child.stdin.closed:
            child.stdin.close()
        if child.poll() is None and not group:
            child.terminate()
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        if not group:
            child.kill()
    finally:
        if group:
            # Also cover Chromium grandchildren left behind by a failed driver.
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
        child.wait(timeout=5)
        for stream in (child.stdout, child.stderr):
            if stream:
                stream.close()


class Browser:
    def __init__(self, stack: ExitStack, root: Path, origin: str, node: str, chrome: Path):
        self.child = subprocess.Popen(
            [
                node,
                str(Path(__file__).with_name("managed_account_flow_browser.js")),
                str(chrome),
                str(root / "chromium"),
                origin,
                START[:10],
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={"PATH": os.defpath, "HOME": str(root)},
            start_new_session=True,
        )
        stack.callback(_stop, self.child, group=True)

    def __call__(self, action: str, **fields) -> str | None:
        assert self.child.stdin is not None and self.child.stderr is not None
        assert self.child.poll() is None, "Chromium driver exited"
        self.child.stdin.write(json.dumps({"action": action, **fields}).encode() + b"\n")
        self.child.stdin.flush()
        line = _line(self.child, f"Chromium {action}", timeout=35)
        if not line:
            self.child.wait(timeout=5)
            pytest.fail(f"Chromium {action}: {self.child.stderr.read(200).decode().strip()}")
        value = json.loads(line)
        assert value.get("ok") is True, f"Chromium {action} failed"
        return value.get("credential") or value.get("receipt") or value.get("feedbackId")


type Dispatch = Callable[[], managed_dispatch.DispatchReport]


class _ManagedDrivers(TypedDict, total=False):
    browser: Browser
    dispatch: Dispatch


class Services:
    def __init__(self, stack: ExitStack):
        self.stack = stack
        self.children: dict[str, subprocess.Popen] = {}
        self.profiles: dict[str, tuple[str, str, str]] = {}

    @staticmethod
    def base(subject: str) -> str:
        return f"https://{subject}.c32.invalid/v1"

    def __call__(self, lane: provision.Lane) -> None:
        subject = lane.plan.subject
        if subject in self.children:
            assert self.children[subject].poll() is None, f"{subject} service process exited"
            return
        profile = (self.base(subject), f"fixture/{subject}", secrets.token_urlsafe(32))
        self.profiles[subject] = profile
        child = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", SERVE, str(DEPLOY), str(lane.root)],
            env={},
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.stack.callback(_stop, child)
        self.children[subject] = child
        assert child.stdin is not None
        child.stdin.write(json.dumps((*profile, _text(subject))).encode())
        child.stdin.close()


def _lane(resources: Path, subject: str) -> provision.Lane:
    root = resources / subject
    return provision.Lane(
        provision.Plan.model_validate(provision.read_document(root / "plan.json")), root
    )


def _remove_brokers(resources: Path) -> None:
    for plan in resources.glob("*/plan.json"):
        lane = _lane(resources, plan.parent.name)
        container = local._inspect(lane.plan.name + "_nats")
        if container is not None:
            assert container["Config"]["Labels"].get("ear.c32.claim") == lane.plan.claim
            assert local._docker("rm", "--force", container["Id"]).returncode == 0


def _reconcile(inventory, directory, services, expected):
    # Reconciler deliberately returns sanitized outcomes. Keep only cause type
    # and stage, not exception messages that could include private config.
    backend = local.LocalLaneBackend(inventory, services=services)
    errors = []

    def observed_backend(lane, check):
        try:
            return backend(lane, check)
        except Exception as exc:
            where = exc.__traceback__
            assert where is not None
            while where.tb_next is not None:
                where = where.tb_next
            child = services.children.get(lane.plan.subject)
            errors.append(
                (
                    lane.plan.subject,
                    type(exc).__name__,
                    Path(where.tb_frame.f_code.co_filename).name,
                    where.tb_lineno,
                    None if child is None else child.poll(),
                )
            )
            raise

    observed: dict[str, str] = {}
    config = provision.HostConfig(enabled=True, inventory=inventory)
    for _ in range(3):
        observed.update(provision.reconcile_once(config, directory, observed_backend))
        if observed == expected:
            return
        # Startup timing can leave the disposable NATS listener not yet ready.
        # Replay only pending lanes using their same plans, never unknown outcomes.
        if not observed or any(status not in {"ready", "retry"} for status in observed.values()):
            break
        time.sleep(0.6)
    assert observed == expected, errors


def _call(http, token, method, path, expected=200, **kwargs):
    reply = http.request(
        method,
        path,
        headers={"Authorization": "Bearer " + token, "Origin": str(http.base_url).rstrip("/")}
        | kwargs.pop("headers", {}),
        **kwargs,
    )
    # Never report raw bodies (some routes can include one-time credentials).
    assert reply.status_code == expected, (method, path, reply.status_code, expected)
    return reply.json()


def _until[T](label: str, sample: Callable[[], T | None], *, timeout: float = 35) -> T:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := sample():
            return result
        time.sleep(0.1)
    pytest.fail(f"{label}: did not become ready")


def _fingerprint(lane, registry):
    # Stable receipts, generated identities, broker, and published route; no
    # secret values are exposed in assertions or placed in git.
    files = [
        lane.root / name
        for name in (
            "plan.json",
            "intake.json",
            "database.json",
            "broker.json",
            "recording.json",
            "extraction.json",
        )
    ]
    files.extend(sorted((lane.root / "identities").glob("*.json")))
    files.append(registry / f"{lane.plan.subject}.json")
    return tuple((file.stat().st_ino, hashlib.sha256(file.read_bytes()).digest()) for file in files)


def _required_document(path: Path) -> dict:
    document = provision.read_document(path)
    assert document is not None
    return document


def _storage_identity(lane, role):
    return _required_document(lane.root / "identities" / f"{role}.json")["token"]


def _native(lane, directory):
    subject = lane.plan.subject
    assert directory.runtime_status(subject) == ("active", "ready")
    assert RuntimeLane.load(lane.root / "runtime.json").project() == "projected"
    with subprocess.Popen(
        [Path(sys.executable).with_name("ear-native-worker"), "--scheduled-once"],
        env={},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:
        try:
            assert child.stdin is not None
            child.stdin.write((lane.root / "recording.json").read_bytes().rstrip(b"\n") + b"\n")
            child.stdin.flush()
            assert _line(child, f"{subject} native preflight", timeout=15) == (
                b'{"status":"awaiting_admission"}\n'
            )
            # Trusted harness only: send the stock grant after native preflight.
            assert directory.runtime_status(subject) == ("active", "ready")
            out, _ = child.communicate(input=b"grant\n", timeout=40)
            assert child.returncode == 0 and json.loads(out)["status"] == "published"
        finally:
            _stop(child)


async def _acked(lane, feedback_id, event_id):
    broker = local.relay_config(lane)
    async with _connect(broker, token=broker.token) as nc:
        js = nc.jetstream(timeout=2)
        message = await js.get_last_msg(broker.stream, f"{broker.prefix}.data_changed.feedback.api")
        assert message.data is not None and message.seq is not None
        event = DataChanged.model_validate_json(message.data)
        assert (event.data_id, event.event_id) == (feedback_id, event_id)
        (consumer,) = await js.consumers_info(broker.stream)
        assert consumer.ack_floor is not None
        return consumer.ack_floor.stream_seq >= message.seq


def _capture(
    http,
    directory,
    lane,
    token,
    profile,
    *,
    browser: Browser | None = None,
    dispatch: Dispatch | None = None,
):
    subject = lane.plan.subject
    text = _text(subject)
    base, model, key = profile
    assert not lane.profile_file.exists()
    assert _call(http, token, "GET", MODEL) == {
        "revision": 1,
        "configured": False,
        "base_url": None,
        "model": None,
        "has_api_key": False,
        "approved_base_urls": list(map(Services.base, SUBJECTS)),
    }
    if browser is None:
        configured = _call(
            http,
            token,
            "PUT",
            MODEL,
            json={"base_url": base, "model": model, "api_key": key, "expected_revision": 1},
        )
        assert configured["revision"] == 2 and configured["model"] == model
        if key in json.dumps(configured):
            pytest.fail("account model settings exposed its synthetic credential")
    interval = MANAGED_INTERVAL if browser is not None else INTERVAL
    chunks = MANAGED_CHUNKS if browser is not None else 2
    if browser is not None:
        stream = io.BytesIO()
        with wave.open(stream, "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(SUBJECTS[subject].to_bytes(2, "little") * (chunks * 480000))
        wav = stream.getvalue()
    else:
        wav = _wav(SUBJECTS[subject])
    audio = {
        "headers": {"Content-Type": "audio/wav", "X-Recording-Started-At": START},
        "content": wav,
    }
    assert _call(http, token, "POST", UPLOAD, 503, **audio) == {"code": "recording_upload_disabled"}
    if browser is not None:
        browser("configure", base=base, model=model, key=key)
        configured = _call(http, token, "GET", MODEL)
        assert configured["revision"] == 2 and configured["model"] == model
        assert key not in json.dumps(configured)
        for module in (RECORDING, NOTES):
            result = _call(http, token, "GET", f"{CONTROLS}/{module}")
            assert result["effective_enabled"] is True and result["revision"] == 2
    else:
        for module in (RECORDING, NOTES):
            result = _call(
                http,
                token,
                "PUT",
                f"{CONTROLS}/{module}",
                json={"enabled": True, "expected_revision": 1},
            )
            assert result["effective_enabled"] is True and result["revision"] == 2
    if browser is not None:
        wav_path = lane.root / "c32-fixture.wav"
        wav_path.write_bytes(wav)
        # Known capture time: 01:00 local at UTC−08:00 is START (09:00Z).
        receipt_id = browser(
            "upload", wav=str(wav_path), start=f"{START[:10]}T01:00", offset="-08:00"
        )
        assert receipt_id is not None
        receipt = f"{UPLOAD}/{receipt_id}"
        assert _call(http, token, "GET", receipt)["state"] == "queued"
        assert dispatch is not None
        report = dispatch()
        assert report.recording is not None
        assert (report.recording.status, report.recording.lane) == ("published", subject)
    else:
        queued = _call(http, token, "POST", UPLOAD, 202, **audio)
        assert queued["state"] == "queued"
        receipt = f"{UPLOAD}/{queued['id']}"
        _native(lane, directory)
    assert _call(http, token, "GET", receipt)["state"] == "succeeded"
    recording = _call(http, token, "GET", receipt + "/result")
    assert {key: recording["recording"][key] for key in interval} == interval
    published = recording["transcript"]["items"]
    assert [row["text"] for row in published] == [text] * chunks
    (audio_ref,) = _call(http, token, "GET", "/v1/records/audio_ref", params=interval)["items"]
    assert (lane.root / "spool" / audio_ref["payload"]["file_ref"]["path"]).read_bytes() == wav
    transcripts = _call(http, token, "GET", "/v1/records/transcript_segment", params=interval)[
        "items"
    ]
    assert len(transcripts) == chunks
    assert {row["payload"]["audio_ref_id"] for row in transcripts} == {audio_ref["id"]}
    assert {row["payload"]["text"] for row in transcripts} == {text}
    return (
        receipt,
        receipt + "/result",
        f"/v1/records/audio_ref/{audio_ref['id']}",
        *(f"/v1/records/transcript_segment/{row['id']}" for row in transcripts),
    ), {published[0]["id"], published[-1]["id"]}


@contextmanager
def _worker(config_path):
    child = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-B",
            str(REPO / "tools/mvp_worker.py"),
            "--config",
            str(config_path),
        ],
        env={},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        yield child
    finally:
        _stop(child)
    assert child.returncode == 0, "stock extraction CLI did not shut down cleanly"


def _extract(
    http,
    directory,
    lane,
    token,
    model,
    evidence,
    request_id,
    *,
    browser: Browser | None = None,
    dispatch: Dispatch | None = None,
):
    subject = lane.plan.subject
    interval = MANAGED_INTERVAL if browser is not None else INTERVAL
    config = _required_document(lane.root / "extraction.json")
    config_path = lane.root / "extraction-test.json"
    with RemoteStorageClient(config["storage_token"], lane.plan.storage_url) as extraction:
        assert directory.runtime_status(subject) == ("active", "ready")
        if browser is not None:
            # Exercise the managed profile and rule exactly as provisioned.
            rule_id = config["managed_recording_notes"]["rule_id"]
            assert not extraction.query(Query("extraction_run")).items
            feedback_id = browser("extract", text=_text(subject), interval=interval)
            assert feedback_id is not None
            path = f"/v1/feedback/{feedback_id}/status"
            assert _call(http, token, "GET", path)["status"] == "pending"

            assert dispatch is not None

            def terminal() -> dict[str, object] | None:
                dispatch()
                status = _call(http, token, "GET", path)
                return status if status["status"] not in {"pending", "queued", "running"} else None

            completed = _until(f"{subject} managed extraction completion", terminal)
            if completed["status"] == "succeeded":
                browser("extracted")
        else:
            # The prebound lanes keep their original transcript-only fixtures.
            rule_id = new_id()
            rule = Rule(scope="Synthetic activity", instruction="Write grounded notes")
            extraction.write(
                [Create("rule", rule_id, rule.model_dump(mode="json"))], Context.system()
            ).check()
            config.pop("managed_recording_notes", None)
            provision.write_document(
                config_path,
                config
                | {
                    "poll_seconds": 0.2,
                    "timeout": 20,
                    "gateway_timeout": 10,
                    "transcript_only": True,
                    "transcript_summary_rule_id": rule_id,
                    "transcript_windows": [interval],
                    "activity_min_duration_minutes": 1,
                },
            )
            with _worker(config_path) as worker:
                health = lane.root / "extraction-state" / "health.json"

                def ready():
                    assert worker.poll() is None, f"{subject}: extraction CLI exited"
                    if health.is_file():
                        data = json.loads(health.read_bytes())
                        return data["pid"] == worker.pid and data["status"] == "ready"
                    return False

                _until(f"{subject} stock extraction CLI", ready)
                response = _call(
                    http,
                    token,
                    "POST",
                    "/v1/feedback",
                    202,
                    json={
                        "request_id": request_id,
                        "module": "extraction",
                        "command": {"kind": "extract", "interval": interval},
                    },
                )
                assert response["business_status"] == "pending"
                feedback_id = response["feedback_id"]
                path = f"/v1/feedback/{feedback_id}/status"

                def terminal() -> dict[str, object] | None:
                    assert worker.poll() is None, f"{subject}: extraction CLI exited"
                    status = _call(http, token, "GET", path)
                    return (
                        status if status["status"] not in {"pending", "queued", "running"} else None
                    )

                completed = _until(f"{subject} extraction completion", terminal)
                run_id = completed["run_id"]
                assert isinstance(run_id, str)
                _until(
                    f"{subject} JetStream feedback ack before worker shutdown",
                    lambda: asyncio.run(_acked(lane, feedback_id, run_id)),
                )
        assert (completed["status"], completed.get("completion_source")) == (
            "succeeded",
            "extraction_run",
        ), (subject, completed["status"])
        event_id = completed["run_id"]
        assert isinstance(event_id, str)
        _until(
            f"{subject} JetStream feedback ack",
            lambda: asyncio.run(_acked(lane, feedback_id, event_id)),
        )
        assert extraction.is_processed(CONSUMER, event_id)
        (run,) = extraction.query(Query("extraction_run")).items
        assert run.id == event_id
        assert [(row["purpose"], row["state"]) for row in run.payload["gateway_calls"]] == [
            ("segmentation", "returned"),
            ("generation", "returned"),
        ]
    with RemoteStorageClient(
        _storage_identity(lane, "llm_gateway"), lane.plan.storage_url
    ) as audit:
        rows = {row.id: row.payload for row in audit.query(Query("llm_call")).items}
        assert rows.keys() == {call["call_id"] for call in run.payload["gateway_calls"]}
        assert {
            (row["model"], row["root_feedback_id"], row["status"]) for row in rows.values()
        } == {(model, feedback_id, "success")}
    (activity,) = _call(http, token, "GET", "/v1/timeline", params=interval)["items"]
    (note,) = _call(http, token, "GET", "/v1/records/artifact", params=interval)["items"]
    assert (activity["event_start"], activity["event_end"]) == (interval["start"], interval["end"])
    assert activity["payload"]["title_md"] == f"Activity: {_text(subject)}"
    assert note["payload"]["body_md"] == f"# Notes: {_text(subject)}"
    assert (
        note["payload"]["activity_id"],
        note["payload"]["rule_id"],
        note["payload"]["run_id"],
    ) == (activity["id"], rule_id, event_id)
    for record in (activity, note):
        assert (record["writer"], record["root_feedback_id"]) == ("extraction", feedback_id)
        assert set(record["payload"]["evidence_ids"]) == evidence
    return path, f"/v1/records/activity/{activity['id']}", f"/v1/records/artifact/{note['id']}"


def test_managed_account_flow(request, monkeypatch):
    if (
        os.environ.get("EAR_RUN_NATS_TESTS") != "1"
        or os.environ.get("EAR_WORKSPACE_BROWSER") != "1"
    ):
        pytest.skip(
            "requires disposable Docker NATS and Chromium "
            "(EAR_RUN_NATS_TESTS=1 EAR_WORKSPACE_BROWSER=1)"
        )
    if os.environ.get("EAR_RUN_POSTGRES_TESTS") != "1" or any(
        os.environ.get(name)
        for name in ("EAR_POSTGRES_TEST_DSN", "EAR_NATS_TEST_DSN", "DOCKER_HOST", "DOCKER_CONTEXT")
    ):
        pytest.fail("C32 requires disposable PostgreSQL and the default local Docker daemon")
    node = shutil.which("node")
    assert node is not None, "C32 requires Node with fetch and WebSocket"
    candidates = sorted(
        (Path.home() / ".cache/ms-playwright").glob(
            "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell"
        )
    )
    chrome = Path(
        os.environ.get("EAR_CHROME")
        or (str(candidates[-1]) if candidates else shutil.which("chromium") or "")
    )
    assert chrome.is_absolute() and chrome.is_file() and os.access(chrome, os.X_OK), (
        "configure EAR_CHROME"
    )
    image = local._docker("image", "inspect", "--format", "{{.Id}}", "nats:2.11-alpine")
    assert image.returncode == 0, "load a local nats:2.11-alpine image first (no pulls)"
    # The shared PostgreSQL fixture otherwise uses the caller's Docker CLI context.
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    options = conninfo_to_dict(request.getfixturevalue("postgres_server"))
    options.pop("connect_timeout")  # The real backend applies its own fixed loopback dial options.
    postgres_admin_dsn = make_conninfo("", **options)

    with tempfile.TemporaryDirectory(prefix="ear-c32-flow-") as work, ExitStack() as stack:
        root = Path(work).resolve()
        directory_file = _dir(root / "identity") / "accounts.json"
        published = _dir(root / "published")
        resources = _dir(root / "resources")
        policy = _dir(root / "policy")
        old_registry = _dir(root / "prebound-published")
        old_resources = _dir(root / "prebound-resources")
        launcher = root / "recognizer.py"
        launcher.write_text(RECOGNIZER)
        launcher.chmod(0o600)
        directory = AccountDirectory(directory_file)
        alpha = directory.bootstrap(subject="alpha").credential
        beta = directory.create(alpha, subject="beta").credential
        tokens = {"alpha": alpha.get_secret_value(), "beta": beta.get_secret_value()}
        for credential in (alpha, beta):
            assert directory.request_initialization(credential) == "pending"
        for lane_root in (resources, old_resources):
            stack.callback(_remove_brokers, lane_root)
        services = Services(stack)

        def app_for_origin(origin):
            nonlocal inventory
            inventory = provision.HostInventory(
                account_directory_file=directory_file,
                managed_runtime_directory=published,
                managed_runtime_resources_directory=resources,
                policy_root=policy,
                public_origin=origin,
                postgres_admin_dsn=SecretStr(postgres_admin_dsn),
                nats_image=image.stdout.strip(),
                approved_model_base_urls=tuple(map(services.base, SUBJECTS)),
                recording=provision.Recording(
                    adapter_version="ear-native/0.1.0+c32-fixture",
                    launcher_argv=(sys.executable, "-I", "-B", str(launcher)),
                    # The stock PCM WAV branch never calls the M4A-only tools;
                    # use a failing binary when unavailable to catch wrong dispatch.
                    ffmpeg_path=shutil.which("ffmpeg") or "/usr/bin/false",
                    ffprobe_path=shutil.which("ffprobe") or "/usr/bin/false",
                ),
            )
            prebound = inventory.model_copy(
                update={
                    "managed_runtime_directory": old_registry,
                    "managed_runtime_resources_directory": old_resources,
                }
            )
            _reconcile(prebound, directory, services, {"alpha": "ready", "beta": "ready"})
            return create_multiuser_app(
                MultiuserSettings.model_validate(
                    {
                        "mode": "production",
                        "accounts": [
                            _required_document(old_registry / f"{subject}.json")["account"]
                            for subject in tokens
                        ],
                        "account_directory_file": directory_file,
                        "account_module_settings_directory": policy,
                        "account_model_profile_files": {
                            subject: _lane(old_resources, subject).profile_file
                            for subject in tokens
                        },
                        "approved_model_base_urls": inventory.approved_model_base_urls,
                        "managed_runtime_directory": published,
                        "managed_runtime_resources_directory": resources,
                    }
                )
            )

        inventory = None
        origin = stack.enter_context(loopback(app_for_origin=app_for_origin))
        assert inventory is not None
        http = stack.enter_context(httpx.Client(base_url=origin, trust_env=False, timeout=12))
        browser = Browser(stack, root, origin, node, chrome)
        lanes = {subject: _lane(old_resources, subject) for subject in tokens}
        prebound_ids = {
            subject: _fingerprint(lane, old_registry) for subject, lane in lanes.items()
        }
        with psycopg.connect(local.admin_dsn(inventory), autocommit=True) as admin:

            def pg_lanes():
                return {
                    row[0]
                    for row in admin.execute(
                        "SELECT datname FROM pg_database WHERE datname ~ '^ear_c32_[a-f0-9]{24}$'"
                    )
                }

            def no_third_lane():
                assert pg_lanes() == {lane.plan.name for lane in lanes.values()}
                assert (
                    set(services.children)
                    == set(lanes)
                    == set(services.profiles)
                    == {"alpha", "beta"}
                )
                assert not (resources / DYNAMIC).exists()
                assert not (published / f"{DYNAMIC}.json").exists()

            assert {row.subject for row in directory.list_accounts(alpha)} == {"alpha", "beta"}
            no_third_lane()
            assert _call(http, tokens["alpha"], "GET", "/v1/session")["multiuser"] is True
            assert http.get("/v1/session").json()["managed_account_runtime"] is True
            for token in tokens.values():
                assert _call(http, token, "GET", ACCOUNT_RUNTIME) == {"state": "ready"}
            _reconcile(inventory, directory, services, {})

            # No CLI/admin API enrollment: the credential is read from the actual
            # one-time issuance UI. No third runtime identity exists at this point.
            created = browser("create", token=tokens["alpha"], subject=DYNAMIC, peers=list(tokens))
            assert created is not None and len(created) == 43
            tokens[DYNAMIC] = created
            assert _call(http, created, "GET", ME) == {"role": "user", "subject": DYNAMIC}
            browser("uninitialized", token=created, subject=DYNAMIC)
            assert directory.runtime_status(DYNAMIC) == ("active", "uninitialized")
            assert _call(http, created, "GET", ACCOUNT_RUNTIME) == {"state": "uninitialized"}
            assert _call(http, created, "GET", "/v1/session", 503) == {
                "code": "personal_lane_unavailable"
            }
            assert _call(http, created, "GET", ACCOUNTS, 403) == {"code": "admin_required"}
            assert directory.pending_initializations() == ()
            _reconcile(inventory, directory, services, {})
            no_third_lane()

            browser("initialize")
            assert directory.pending_initializations() == (DYNAMIC,)
            pending_snapshot = hashlib.sha256(directory_file.read_bytes()).digest()
            for _ in range(2):
                # HTTP-only replay probes, deliberately after the real UI click.
                assert _call(http, created, "POST", ACCOUNT_RUNTIME, 202, json={}) == {
                    "state": "pending"
                }
            assert hashlib.sha256(directory_file.read_bytes()).digest() == pending_snapshot
            assert _call(http, created, "GET", "/v1/session", 503) == {
                "code": "personal_lane_unavailable"
            }
            no_third_lane()

            _reconcile(inventory, directory, services, {DYNAMIC: "ready"})
            lanes[DYNAMIC] = lane = _lane(resources, DYNAMIC)
            assert pg_lanes() == {entry.plan.name for entry in lanes.values()}
            assert not lane.profile_file.exists()
            assert _call(http, created, "GET", ACCOUNT_RUNTIME) == {"state": "ready"}
            assert _call(http, created, "GET", "/v1/session")["account_model_settings"] is True
            browser("ready", subject=DYNAMIC)
            ready_snapshot = hashlib.sha256(directory_file.read_bytes()).digest()
            lane_ids = _fingerprint(lane, published)
            (registry_path,) = list(published.glob("*.json"))
            assert registry_path.name == f"{DYNAMIC}.json"
            for _ in range(2):
                assert _call(http, created, "POST", ACCOUNT_RUNTIME, json={}) == {"state": "ready"}
                _reconcile(inventory, directory, services, {})
                assert _fingerprint(lane, published) == lane_ids
                assert hashlib.sha256(directory_file.read_bytes()).digest() == ready_snapshot
                assert pg_lanes() == {entry.plan.name for entry in lanes.values()}
            assert directory.pending_initializations() == ()
            assert all(
                _fingerprint(lanes[subject], old_registry) == snapshot
                for subject, snapshot in prebound_ids.items()
            )
            assert _call(http, lane.plan.binding_token, "GET", ME, 401) == {
                "code": "unauthenticated"
            }

        # Start with a second empty browser profile, not a seeded identity or
        # prebound lane. Its deployment must not replace the first user's lane.
        other = Browser(stack, _dir(root / "other-browser"), origin, node, chrome)
        credential = other("create", token=tokens["alpha"], subject=SECOND, peers=list(tokens))
        assert credential is not None
        tokens[SECOND] = credential
        assert _call(http, credential, "GET", ME) == {"role": "user", "subject": SECOND}
        other("uninitialized", token=credential, subject=SECOND)
        assert not (resources / SECOND).exists()
        other("initialize")
        assert directory.pending_initializations() == (SECOND,)
        _reconcile(inventory, directory, services, {SECOND: "ready"})
        other("ready", subject=SECOND)
        lanes[SECOND] = _lane(resources, SECOND)
        assert _fingerprint(lanes[DYNAMIC], published) == lane_ids
        browsers = {DYNAMIC: browser, SECOND: other}

        slot_directory = _dir(root / "recording-slot")
        managed_dispatch.initialize_slot(inventory, slot_directory)

        def dispatch():
            report = managed_dispatch.dispatch_once(
                provision.HostConfig(enabled=True, inventory=inventory),
                slot_directory=slot_directory,
            )
            assert report.status == "done", report.status
            assert report.extraction == dict.fromkeys(browsers, "tick")
            return report

        outputs = {}
        request_id = new_id()  # Shared by the two prebound accounts to probe scope.
        for subject, lane in lanes.items():
            token, profile = tokens[subject], services.profiles[subject]
            actual: _ManagedDrivers = (
                {"browser": browsers[subject], "dispatch": dispatch} if subject in browsers else {}
            )
            recording_paths, evidence = _capture(http, directory, lane, token, profile, **actual)
            extraction_paths = _extract(
                http, directory, lane, token, profile[1], evidence, request_id, **actual
            )
            outputs[subject] = (*recording_paths, *extraction_paths)
        assert sum(map(len, outputs.values())) == len(set().union(*outputs.values()))
        for subject, lane in lanes.items():
            storage_token = _storage_identity(lane, "api_user")
            assert _call(http, storage_token, "GET", ME, 401) == {"code": "unauthenticated"}
            storage_auth = {"Authorization": "Bearer " + storage_token}
            assert (
                http.get(lane.plan.storage_url + "/v1/identity", headers=storage_auth).status_code
                == 200
            )
            peers = sorted(set(lanes) - {subject})
            for peer in peers:
                for path in outputs[peer]:
                    assert _call(http, tokens[subject], "GET", path, 404) == {"code": "not_found"}
                assert (
                    http.get(
                        lanes[peer].plan.storage_url + "/v1/identity", headers=storage_auth
                    ).status_code
                    == 401
                )
            browsers.get(subject, browser)(
                "results", token=tokens[subject], text=_text(subject), peers=list(map(_text, peers))
            )

        # A fresh, queued recording stays queued after the same administrator
        # disables the lane; previous notes remain in the same private Storage.
        lane = lanes[DYNAMIC]
        admin_bearer = tokens["alpha"]
        third = tokens[DYNAMIC]
        queued = _call(
            http,
            third,
            "POST",
            UPLOAD,
            202,
            headers={"Content-Type": "audio/wav", "X-Recording-Started-At": START},
            content=_wav(SUBJECTS[DYNAMIC]),
        )
        assert queued["state"] == "queued"
        assert (
            _call(
                http,
                admin_bearer,
                "POST",
                f"{ACCOUNTS}/{DYNAMIC}/disable",
                json={"expected_revision": 1},
            )["state"]
            == "disabled"
        )
        assert _call(http, third, "GET", ME, 401) == {"code": "unauthenticated"}
        assert _call(
            http,
            admin_bearer,
            "POST",
            f"{ACCOUNTS}/{DYNAMIC}/reenable",
            409,
            json={"expected_revision": 2},
        ) == {"code": "account_recovery_required"}
        stopped = managed_dispatch.dispatch_once(
            provision.HostConfig(enabled=True, inventory=inventory),
            slot_directory=slot_directory,
        )
        assert stopped.status == "done" and stopped.recording is not None
        assert stopped.recording.status in {"idle", "no_enabled_lane"}
        assert stopped.extraction == {SECOND: "tick"}
        row = RecordingIntake(lane.root / "spool").get(queued["id"])
        assert row is not None and row["state"] == "queued" and row["attempts"] == 0
        with RemoteStorageClient(_storage_identity(lane, "api_user"), lane.plan.storage_url) as own:
            assert len(own.query(Query("artifact")).items) == 1
        assert _call(http, admin_bearer, "GET", outputs["alpha"][-1])["payload"]["body_md"] == (
            f"# Notes: {_text('alpha')}"
        )
