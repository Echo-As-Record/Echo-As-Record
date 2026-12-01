"""Existing entrypoints in two account lanes with in-process Storage wire fixtures."""

import io
import json
import sys
import wave
from contextlib import closing
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from ear_adapter import native_worker_cli
from ear_adapter.recording_intake import RecordingIntake
from ear_api.multiuser import MultiuserSettings, create_multiuser_app
from ear_contracts import new_id
from ear_ingest.app import create_app as ingest_app
from ear_ingest.pairing import Pairing
from ear_materials.builtin_dispatch import main as dispatch
from ear_storage_client import AppendRaw, Context, Create, MemoryStorage, Query
from ear_storage_client.wire import decode_read, decode_request, encode_read_result, encode_result
from fastapi.testclient import TestClient
from geo_adapter import __main__ as geo_cli
from librechat_adapter import __main__ as chat_cli
from librechat_adapter.registry import CHAT_TYPES, with_chat_types
from librechat_adapter.testing import attachment, blob, conversation, end, header, join, message

ORIGIN = "http://127.0.0.1:18286"
START = "2026-11-01T10:00:00Z"
END = "2026-11-01T11:00:00Z"
DEVICE = "synthetic-phone"
AUDIO = {"audio_ref", "transcript_segment", "local_speaker", "ambient_sound", "voiceprint"}


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def private_json(path, value):
    path.touch(mode=0o600, exist_ok=False)
    path.write_text(json.dumps(value))
    return path


class Lane:
    def __init__(self, name, root, port):
        self.name, self.root, self.port = name, root, port
        root.mkdir(mode=0o700)
        self.url = f"http://127.0.0.1:{port}"
        self.web, self.api, self.chat, self.gps, self.publish, self.geo = (
            (name + str(i)) * 21 + name for i in range(6)
        )
        self.phone = ("ab" if name == "a" else "cd") * 32
        self.memory = MemoryStorage(registry=with_chat_types())
        self.reader = self.memory.client("api")
        self.calls, self.events = [], []
        self.memory.client("dependency").subscribe("dependency.changes", self.events.append)

    def handle(self, request):
        token = request.headers["authorization"].removeprefix("Bearer ")
        path = request.url.path
        self.calls.append((token, path))
        if (token, path) == (self.publish, "/v1/recording-publish/identity"):
            return httpx.Response(200, json={"codec": 1, "scope": "recording_publish"})
        grants = {
            self.api: {"activity", "artifact", *CHAT_TYPES},
            self.chat: set(CHAT_TYPES),
            self.gps: {"gps_point"},
            self.geo: {"gps_point", "gps_geocode"},
        }
        if token not in grants and token != self.publish:
            return httpx.Response(401)
        if path == "/v1/identity" and token in grants:
            return httpx.Response(
                200, json={"codec": 1, "module": "api" if token == self.api else "adapter"}
            )
        if path == "/v1/read" and token in grants:
            read, args = decode_read(request.content)
            value = getattr(self.reader, read.method.value)(**args)
            if read.method.value == "query":
                kinds = {args["query"].data_type}
            elif read.method.value == "get_many":
                kinds = {record.data_type for record in value.values()}
            else:
                assert read.method.value == "get"
                kinds = set() if value is None else {value.data_type}
            if not kinds <= grants[token]:
                return httpx.Response(403)
            return httpx.Response(200, content=encode_read_result(read.method, value))
        if path == "/v1/batches" and token != self.api:
            body = json.loads(request.content)
            body.pop("request_id")
            ops, ctx = decode_request(json.dumps(body))
            allowed = {
                self.chat: set(CHAT_TYPES),
                self.gps: {"gps_point"},
                self.publish: AUDIO,
                self.geo: {"gps_geocode"},
            }[token]
            assert all(isinstance(op, AppendRaw) and op.record.data_type in allowed for op in ops)
            result = self.memory.client("adapter").write(ops, ctx)
            return httpx.Response(200, content=encode_result(result))
        pytest.fail(f"unexpected synthetic Storage route: {path}")

    def account(self):
        return {
            "public_origin": ORIGIN,
            "storage_url": self.url,
            "chat_evidence_read": True,
            "bindings": [
                {"subject": self.name, "role": "user", "token": self.web, "storage_token": self.api}
            ],
        }

    def rows(self, kind):
        return self.reader.query(Query(kind)).items


@pytest.fixture
def lanes(tmp_path, monkeypatch):
    a, b = (Lane(name, tmp_path / name, port) for name, port in (("a", 18291), ("b", 18292)))
    stores = {lane.port: lane for lane in (a, b)}

    def route(request):
        assert request.url.host == "127.0.0.1" and request.url.port in stores
        return stores[request.url.port].handle(request)

    monkeypatch.setattr(httpx, "HTTPTransport", lambda **_: httpx.MockTransport(route))
    return a, b


def test_librechat_capture_processing_and_existing_app_reads(lanes):
    activity_id, artifact_id = new_id(), new_id()
    for lane, other in (lanes, lanes[::-1]):
        before = list(other.calls)
        volume = lane.root / "volume"
        volume.mkdir(mode=0o700)
        config = private_json(
            lane.root / "librechat.json",
            {
                "EAR_LIBRECHAT_STORAGE_URL": lane.url,
                "EAR_LIBRECHAT_STORAGE_TOKEN": lane.chat,
                "EAR_LIBRECHAT_FILE_ROOT": str(volume),
                "EAR_LIBRECHAT_DEVICE": f"lc-{lane.name}",
                "EAR_LIBRECHAT_FULL_EVERY_HOURS": "0",
                "EAR_LIBRECHAT_FILE_MODE": "600",
            },
        )
        export = lane.root / "export.ndjson"
        data = f"attachment-{lane.name}".encode()
        export.write_text(
            "".join(
                join(
                    [
                        header(),
                        conversation(),
                        blob(1, data),
                        attachment(blob_id=1),
                        message(text=f"message-{lane.name}"),
                        end(),
                    ]
                )
            )
        )
        args = ["once", "--config", str(config), "--from-file", str(export), "--full"]
        for _ in range(2):  # full import followed by exact replay
            assert chat_cli.main(args, env={}) == 0
        assert [len(lane.rows(t)) for t in CHAT_TYPES] == [1, 1, 1]
        (file,) = lane.rows("chat_attachment")
        ref = file.payload["file_ref"]["path"]
        assert (volume / ref).read_bytes() == data
        assert not (other.root / "volume" / ref).exists()
        assert (volume / "librechat" / "state" / f"lc-{lane.name}.json").is_file()
        assert {token for token, _ in lane.calls} == {lane.chat}
        assert other.calls == before
        lane.memory.client("extraction").write(
            [
                Create(
                    "activity",
                    activity_id,
                    {"title_md": f"activity-{lane.name}"},
                    event_start=datetime.fromisoformat(START),
                    event_end=datetime.fromisoformat(END),
                ),
                Create(
                    "artifact",
                    artifact_id,
                    {"activity_id": activity_id, "body_md": f"# note-{lane.name}"},
                    event_start=datetime.fromisoformat(START),
                    event_end=datetime.fromisoformat(END),
                ),
            ],
            Context.system(),
        ).check()
    settings = MultiuserSettings.model_validate({"accounts": [lane.account() for lane in lanes]})
    with TestClient(create_multiuser_app(settings), base_url=ORIGIN) as web:
        views = web.get("/v1/web-views").json()["modules"]
        assert {"activity_notes", "sequential_records"} <= {view["id"] for view in views}
        for lane, other in (lanes, lanes[::-1], lanes):
            before = list(other.calls)
            result = web.get(f"/v1/records/activity/{activity_id}", headers=auth(lane.web))
            assert result.status_code == 200
            assert result.json()["payload"]["title_md"] == f"activity-{lane.name}"
            note = web.get(f"/v1/records/artifact/{artifact_id}", headers=auth(lane.web))
            assert note.status_code == 200
            assert note.json()["payload"]["body_md"] == f"# note-{lane.name}"
            timeline = web.get(
                "/v1/source-timeline",
                headers=auth(lane.web),
                params={
                    "start": START,
                    "end": END,
                    "kind": "chat_message",
                    "source": "librechat",
                },
            )
            assert timeline.status_code == 200, timeline.text
            assert [row["text"] for row in timeline.json()["items"]] == [f"message-{lane.name}"]
            assert other.calls == before
    for lane in lanes:
        assert lane.memory.run_until_idle() == 5
        assert {e.data_id for e in lane.events} == {
            activity_id,
            artifact_id,
            *(row.id for t in CHAT_TYPES for row in lane.rows(t)),
        }


MODEL = """
import io, json, sys, wave
text, _, start, _, end = sys.argv[1:]
with wave.open(io.BytesIO(sys.stdin.buffer.read())) as wav:
    assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16000)
    assert len(wav.readframes(32000)) == 64000
chunk = dict(audio_chunk_id='c', started_at=start, ended_at=end, model_version='fixture')
segment = dict(chunk, speech_segment_id='s', diarization_scope_id='c', local_speaker_id='l',
               original_text=text, language=None, overlap=False)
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


def wav_bytes(sample):
    stream = io.BytesIO()
    with wave.open(stream, "wb") as wav:
        wav.setparams((1, 2, 16000, 32000, "NONE", "not compressed"))
        wav.writeframes(sample.to_bytes(2, "little") * 32000)
    return stream.getvalue()


ROUTES = [
    ("gps_points", "places", "application/json", 65536),
    ("recording_audio", "speech", "audio/wav", 100000),
]


def receiver(lane, monkeypatch):
    root = lane.root / "materials"
    root.mkdir(mode=0o700)
    policy = private_json(
        lane.root / "routes.json",
        {
            "targets": [{"id": target, "accepts": {kind: [1]}} for kind, target, _, _ in ROUTES],
            "routes": [
                {
                    "source": f"phone:{DEVICE}",
                    "kind": kind,
                    "versions": [1],
                    "target": target,
                    "max_bytes": limit,
                }
                for kind, target, _, limit in ROUTES
            ],
        },
    )
    pairing = Pairing(lane.root / "pairing")
    with closing(pairing.connect()) as db, db:
        db.execute("INSERT INTO devices VALUES (?, ?)", (DEVICE, lane.phone))
    with monkeypatch.context() as env:
        for key in (
            "EAR_INGEST_NATIVE_ROOT",
            "EAR_INGEST_EVENT_URL",
            "EAR_INGEST_NOTIFY_URL",
            "EAR_TRANSCRIPTION_URL",
        ):
            env.delenv(key, raising=False)
        for key, value in {
            "EAR_MATERIAL_ROOT": root,
            "EAR_MATERIAL_POLICY": policy,
            "EAR_INGEST_TOKEN": f"test-shared-{lane.name}",
            "EAR_INGEST_INBOX_ROOT": lane.root / "legacy",
        }.items():
            env.setenv(key, str(value))
        return ingest_app(pairing), root


@pytest.mark.skipif(sys.platform != "linux", reason="native recording worker is Linux only")
def test_paired_phone_dispatches_to_its_recording_and_location_workers(lanes, monkeypatch):
    receivers = [receiver(lane, monkeypatch) for lane in lanes]
    ids = {kind: new_id() for kind, *_ in ROUTES}
    model = lanes[0].root.parent / "recognizer.py"
    model.write_text(MODEL)
    for i, (lane, (app, inbox)) in enumerate(zip(lanes, receivers, strict=True)):
        other = lanes[1 - i]
        before = list(other.calls)
        spool, scratch = lane.root / "spool", lane.root / "scratch"
        spool.mkdir(mode=0o700)
        scratch.mkdir(mode=0o700)
        assert native_worker_cli.main(["--arm-new-uploads", str(spool)]) == 0
        latitude = 5 + i
        payloads = {
            "gps_points": json.dumps(
                {"points": [{"sampled_at": START, "latitude": latitude, "longitude": 0}]}
            ).encode(),
            "recording_audio": wav_bytes(i + 1),
        }
        with TestClient(app) as phone:
            for kind, target, media, _ in ROUTES:
                headers = {
                    "X-Device-Id": DEVICE,
                    "Content-Type": media,
                    "X-Ear-Material-Kind": kind,
                    "X-Ear-Material-Version": "1",
                    "X-Ear-Material-Id": ids[kind],
                    "X-Ear-Material-Captured-At": START,
                    "X-User-Id": other.name,
                }
                path = "/api/v1/source-materials"
                data = payloads[kind]
                assert (
                    phone.post(path, content=data, headers=headers | auth(other.phone)).status_code
                    == 401
                )
                reply = phone.post(path, content=data, headers=headers | auth(lane.phone))
                assert reply.status_code == 200, reply.text
                assert reply.json()["state"] == "accepted" and not reply.json()["duplicate"]
                args = [
                    "ear-material-dispatch",
                    "--root",
                    str(inbox),
                    "--target",
                    target,
                    "--kind",
                    kind,
                ]
                if kind == "recording_audio":
                    args += ["--recording-root", str(spool)]
                monkeypatch.setattr(sys, "argv", args)
                monkeypatch.setenv("EAR_MATERIAL_GPS_STORAGE_URL", lane.url)
                monkeypatch.setenv("EAR_MATERIAL_GPS_STORAGE_TOKEN", lane.gps)
                assert dispatch() == 0
                assert phone.post(
                    path, content=data, headers=headers | auth(lane.phone)
                ).json() == {
                    "id": reply.json()["id"],
                    "state": "dispatched",
                    "duplicate": True,
                }
        config = private_json(
            lane.root / "worker.json",
            {
                "spool_root": str(spool),
                "scratch_dir": str(scratch),
                "adapter_version": "ear-native/0.1.0+synthetic",
                "offline_isolated": True,
                "launcher_argv": [sys.executable, "-I", "-B", str(model), f"speech-{lane.name}"],
                "ffmpeg_path": sys.executable,
                "ffprobe_path": sys.executable,  # PCM WAV path
                "storage_url": lane.url,
                "storage_token": lane.publish,
            },
        )
        for _ in range(2):
            assert native_worker_cli.main(["--config", str(config), "--once"]) == 0
        (audio,) = lane.rows("audio_ref")
        (speech,) = lane.rows("transcript_segment")
        (point,) = lane.rows("gps_point")
        assert speech.payload["text"] == f"speech-{lane.name}"
        assert point.payload["latitude"] == latitude and point.source.device == f"phone:{DEVICE}"
        job_id = audio.payload["upstream"]["capture_id"]
        assert RecordingIntake(spool).published_audio_ref_id(job_id) == audio.id
        assert (spool / audio.payload["file_ref"]["path"]).read_bytes() == payloads[
            "recording_audio"
        ]

        def reverse(request, latitude=latitude, name=lane.name):
            assert request.url.host == f"maps-{name}.invalid" and request.url.path == "/reverse"
            assert float(request.url.params["lat"]) == latitude
            assert "authorization" not in request.headers
            return httpx.Response(200, json={"display_name": f"address-{name}", "address": {}})

        monkeypatch.setattr(
            geo_cli,
            "httpx",
            SimpleNamespace(
                InvalidURL=httpx.InvalidURL,
                Client=lambda **kw: httpx.Client(transport=httpx.MockTransport(reverse), **kw),
            ),
        )
        for key, value in {
            "GEO_ADAPTER_STORAGE_URL": lane.url,
            "GEO_ADAPTER_STORAGE_TOKEN": lane.geo,
            "GEO_ADAPTER_NOMINATIM_URL": f"https://maps-{lane.name}.invalid",
            "GEO_ADAPTER_DATA_ROOT": str(lane.root / "geo"),
            "GEO_ADAPTER_DELAY": "0",
            "GEO_ADAPTER_ATTEMPTS": "1",
            "GEO_ADAPTER_TIMEOUT": "1",
            "GEO_ADAPTER_MAX_WAIT_SECONDS": "21600",
        }.items():
            monkeypatch.setenv(key, value)
        monkeypatch.delenv("GEO_ADAPTER_AMAP_KEY", raising=False)
        assert geo_cli.main(["once"]) == 0
        (geocode,) = lane.rows("gps_geocode")
        assert geocode.payload["formatted_address"] == f"address-{lane.name}"
        assert geocode.payload["gps_point_id"] == point.id
        assert (lane.root / "geo" / "geo-cache.sqlite3").is_file()
        assert other.calls == before
        assert {token for token, _ in lane.calls} == {lane.gps, lane.publish, lane.geo}
        assert lane.memory.run_until_idle() == len(lane.events) == 7
        assert {e.data_id for e in lane.events} == {
            row.id for kind in (AUDIO | {"gps_point", "gps_geocode"}) for row in lane.rows(kind)
        }
        assert all(other.reader.get(row.id) is None for row in (audio, speech, point, geocode))
