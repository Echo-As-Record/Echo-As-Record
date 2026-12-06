import asyncio
import hashlib
import hmac
import json
import os
import stat
import uuid
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from ear_ingest import material_http
from ear_ingest.app import create_app
from ear_ingest.pairing import Pairing
from ear_ingest.relay import create_relay, derive
from fastapi.testclient import TestClient

PATH = "/api/v1/source-materials"
DEVICE = "synthetic-phone"
SECRET = "0123456789abcdef" * 4
SHARED = "synthetic-shared-token"
RELAY = "/api/v1/relay"
AUTH = {"X-Device-Id": DEVICE, "Authorization": "Bearer " + SECRET}
MATERIAL = {
    "Content-Type": "application/json",
    "X-Ear-Material-Kind": "notes",
    "X-Ear-Material-Version": "1",
    "X-Ear-Material-Id": "019471c3-7b20-7000-8000-000000000001",
    "X-Ear-Material-Captured-At": "2026-01-02T03:04:05Z",
}
PAYLOAD = b'{"synthetic":true}'
RECEIPT = {"id": "synthetic-intake-id", "state": "archived", "duplicate": False}


@pytest.fixture
def pairing(tmp_path, monkeypatch):
    for key in (
        "EAR_MATERIAL_ROOT",
        "EAR_MATERIAL_POLICY",
        "EAR_INGEST_NATIVE_ROOT",
        "EAR_INGEST_EVENT_URL",
        "EAR_INGEST_NOTIFY_URL",
        "EAR_TRANSCRIPTION_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("EAR_INGEST_TOKEN", SHARED)
    monkeypatch.setenv("EAR_INGEST_INBOX_ROOT", str(tmp_path / "legacy"))
    receiver = Pairing(tmp_path / "pairing")
    with closing(receiver.connect()) as db, db:
        db.executemany(
            "INSERT INTO devices VALUES(?,?)",
            [(DEVICE, SECRET), ("other", "other-secret"), ("misconfigured", SHARED)],
        )
    return receiver


@pytest.fixture
def opt_in(tmp_path, monkeypatch, pairing):
    from ear_materials import MaterialConflict, MaterialRejected

    root = tmp_path / "intake"
    root.mkdir(mode=0o700)
    policy_path = tmp_path / "policy.json"
    policy_path.write_text("{}")
    policy_path.chmod(0o600)
    monkeypatch.setenv("EAR_MATERIAL_ROOT", str(root))
    monkeypatch.setenv("EAR_MATERIAL_POLICY", str(policy_path))
    limits, attempts, accepted = [], [], {}

    class TransportPolicy:
        limit_bytes = 1024

        @classmethod
        def from_file(cls, path):
            assert path == policy_path
            return cls()

        def limit(self, source, kind, version):
            limits.append((source, kind, version))
            if (source, kind, version) != (f"phone:{DEVICE}", "notes", 1):
                raise MaterialRejected("synthetic refusal")
            return self.limit_bytes

    class TransportInbox:
        def __init__(self, configured_root):
            assert configured_root == root

        def limit(self, source, material, policy):
            return policy.limit(source, material.kind, material.version)

        def accept(self, source, material, stream, policy):
            assert isinstance(policy, TransportPolicy)
            fs = os.fstat(stream.fileno())
            assert stat.S_IMODE(fs.st_mode) == 0o600 and fs.st_nlink == 0
            assert stream.tell() == 0
            content = stream.read()
            attempts.append((source, material, content))
            key = (source, material.kind, material.material_id)
            duplicate = key in accepted
            if duplicate and accepted[key] != (material, content):
                raise MaterialConflict("synthetic private conflict")
            accepted[key] = material, content
            return SimpleNamespace(**(RECEIPT | {"duplicate": duplicate}))

    # Exercise real contract validation and the wire boundary independently of
    # the inbox's policy-file format and persistent-intake implementation.
    monkeypatch.setattr("ear_materials.Policy", TransportPolicy)
    monkeypatch.setattr("ear_materials.Inbox", TransportInbox)
    return SimpleNamespace(
        app=create_app(pairing), limits=limits, attempts=attempts, policy=TransportPolicy, root=root
    )


def relay_meta(**overrides):
    return (
        json.dumps(
            {"method": "POST", "path": PATH, "device": DEVICE} | MATERIAL | overrides
        ).encode()
        + b"\n"
    )


def packet(*frames, secret=SECRET, device=DEVICE, **headers):
    ticket = uuid.uuid4().hex
    cipher = AESGCM(derive(secret, "request", ticket))
    return {"X-Device-Id": device, "X-Ear-Request": ticket} | headers, [
        len(frame).to_bytes(4, "big") + cipher.encrypt(i.to_bytes(12, "big"), frame, None)
        for i, frame in enumerate(frames)
    ]


def test_disabled_direct_and_relay_and_incomplete_opt_in(pairing, monkeypatch, tmp_path):
    app = create_app(pairing)
    assert TestClient(app).post(PATH, headers=AUTH | MATERIAL, content=PAYLOAD).status_code == 404
    headers, frames = packet(relay_meta(), PAYLOAD, b"")
    response = TestClient(create_relay(pairing, app)).post(
        RELAY, headers=headers, content=b"".join(frames)
    )
    assert response.status_code == 404 and "X-Ear-Receipt" not in response.headers
    monkeypatch.setenv("EAR_MATERIAL_ROOT", str(tmp_path))
    with pytest.raises(RuntimeError, match="EAR_MATERIAL_POLICY"):
        create_app(pairing)
    monkeypatch.setenv("EAR_MATERIAL_POLICY", str(tmp_path / "policy.json"))
    with pytest.raises(RuntimeError, match="pairing"):
        create_app()


def test_direct_receipt_uses_only_paired_identity_and_does_not_echo_paths(opt_in):
    headers = (
        AUTH
        | MATERIAL
        | {
            "X-Device-Id": DEVICE.upper(),
            "X-User-Id": "other",
            "X-Source": "phone:other",
            "X-Ear-Material-Ended-At": "2026-01-02T03:04:06Z",
            "X-Ear-Material-Capture-Id": "019471c3-7b20-7000-8000-000000000002",
        }
    )
    with TestClient(opt_in.app) as client:
        result = client.post(PATH, headers=headers, content=PAYLOAD)
        assert result.status_code == 200, result.text
        assert result.json() == RECEIPT and result.headers["Cache-Control"] == "no-store"
        mismatch = client.post(PATH, headers=headers, content=b'{"synthetic":false}')
        assert mismatch.status_code == 409 and "private" not in mismatch.text
    source, material, content = opt_in.attempts[0]
    assert source == f"phone:{DEVICE}" and content == PAYLOAD
    assert material.model_dump() == {
        "kind": "notes",
        "version": 1,
        "media_type": "application/json",
        "material_id": headers["X-Ear-Material-Id"],
        "captured_at": headers["X-Ear-Material-Captured-At"],
        "ended_at": headers["X-Ear-Material-Ended-At"],
        "capture_id": headers["X-Ear-Material-Capture-Id"],
    }
    assert not list(opt_in.root.iterdir()) and not (opt_in.root.parent / "legacy").exists()


def test_direct_auth_and_validation_fail_before_body(opt_in):
    pairs = list((AUTH | MATERIAL).items())
    cases = [
        (401, MATERIAL),
        (
            401,
            AUTH | MATERIAL | {"Authorization": "Bearer " + SHARED, "X-Device-Id": "misconfigured"},
        ),
        (401, AUTH | MATERIAL | {"X-Device-Id": "other"}),
        (401, [*pairs, ("authorization", AUTH["Authorization"])]),
        (400, [*pairs, ("x-device-id", DEVICE)]),
        (400, [*pairs, ("x-ear-material-kind", "notes")]),
        (400, [*pairs, ("content-type", "application/json")]),
        (400, [*pairs, ("content-length", "2"), ("content-length", "2")]),
        (400, AUTH | MATERIAL | {"X-Ear-Material-Kind": "notes,notes"}),
        (400, AUTH | MATERIAL | {"X-Ear-Material-Source": "phone:other"}),
        (400, AUTH | MATERIAL | {"X-Ear-Material-Version": "1.0"}),
        (400, AUTH | MATERIAL | {"X-Ear-Material-Captured-At": "2026-01-02T03:04:05"}),
        (400, AUTH | MATERIAL | {"Content-Encoding": "gzip"}),
        (403, AUTH | MATERIAL | {"X-Ear-Material-Version": "2"}),
        (403, AUTH | MATERIAL | {"X-Device-Id": "other", "Authorization": "Bearer other-secret"}),
        (413, AUTH | MATERIAL | {"Content-Length": "1025"}),
    ]

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=opt_in.app), base_url="http://test"
        ) as client:

            async def unread():
                pytest.fail("unauthorized or malformed upload read the body")
                yield b""  # pragma: no cover

            for i, (status, headers) in enumerate(cases):
                response = await client.post(PATH, headers=headers, content=unread())
                assert response.status_code == status, response.text
                if i < 5:
                    assert not opt_in.limits
            for path in (
                PATH + "?alias=1",
                "/api/v1/%73ource-materials",
                "/api/v1/instances/a/service" + PATH,
            ):
                assert (
                    await client.post(path, headers=AUTH | MATERIAL, content=unread())
                ).status_code == 404

    asyncio.run(run())
    assert not opt_in.attempts


def test_direct_size_and_timeout(opt_in, monkeypatch):
    monkeypatch.setattr(material_http, "BODY_SECONDS", 0.03)
    opt_in.policy.limit_bytes = len(PAYLOAD)

    async def stalled():
        yield PAYLOAD[:1]
        await asyncio.sleep(5)

    async def complete():
        yield PAYLOAD[:1]
        yield PAYLOAD[1:]

    async def too_large():
        yield PAYLOAD
        yield b"extra"

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=opt_in.app), base_url="http://test"
        ) as client:
            headers = AUTH | MATERIAL
            assert (await client.post(PATH, headers=headers, content=stalled())).status_code == 408
            assert (
                await client.post(PATH, headers=headers, content=too_large())
            ).status_code == 413
            for declared, body in ((len(PAYLOAD), PAYLOAD[:1]), (1, PAYLOAD), (0, b"")):
                reply = await client.post(
                    PATH, headers=headers | {"Content-Length": str(declared)}, content=body
                )
                assert reply.status_code == 400
            assert not opt_in.attempts and not list(opt_in.root.iterdir())
            reply = await client.post(PATH, headers=headers, content=complete())
            assert reply.status_code == 200

    asyncio.run(run())


@pytest.mark.parametrize("error, status", [("MaterialRejected", 400), ("MaterialUnavailable", 503)])
def test_intake_errors_are_not_receipts(opt_in, monkeypatch, error, status):
    import ear_materials

    def fail(*_args):
        raise getattr(ear_materials, error)("private inbox diagnostic")

    monkeypatch.setattr(ear_materials.Inbox, "accept", fail)
    with TestClient(opt_in.app) as client:
        response = client.post(PATH, headers=AUTH | MATERIAL, content=PAYLOAD)
    assert response.status_code == status
    assert set(response.json()) == {"detail"}
    assert "private" not in response.text
    assert not list(opt_in.root.iterdir())


def test_relay_response_and_direct_replay(opt_in, pairing):
    meta = relay_meta(**{"Content-Length": str(len(PAYLOAD))})
    headers, frames = packet(meta[:11], meta[11:] + PAYLOAD[:1], PAYLOAD[1:], b"")
    ticket = headers["X-Ear-Request"]
    with TestClient(create_relay(pairing, opt_in.app)) as relay:
        reply = relay.post(RELAY, headers=headers, content=b"".join(frames))
        assert reply.status_code == 200, reply.text
    assert (
        reply.headers["X-Ear-Receipt"]
        == hmac.digest(derive(SECRET, "receipt", ticket), b"200", "sha256").hex()
    )
    plain = AESGCM(derive(SECRET, "response", ticket)).decrypt(
        reply.content[:12], reply.content[12:], b"200"
    )
    assert json.loads(plain) == RECEIPT
    with TestClient(opt_in.app) as client:
        retry = client.post(PATH, headers=AUTH | MATERIAL, content=PAYLOAD)
        assert retry.json() == RECEIPT | {"duplicate": True}
    assert len(opt_in.attempts) == 2
    assert opt_in.attempts[0] == opt_in.attempts[1]


def test_relay_rejects_wrong_device_invitation_and_metadata_before_payload(opt_in, pairing):
    invitation = "synthetic-invitation"
    with closing(pairing.connect()) as db, db:
        db.execute("INSERT INTO invites VALUES(?,?,NULL)", (invitation, 2**40))
    cases = [
        (400, packet(relay_meta(device="other"))),
        (400, packet(relay_meta(path=PATH + "?alias=1"))),
        (400, packet(relay_meta(path="http://synthetic.invalid" + PATH))),
        (400, packet(relay_meta(Authorization="Bearer " + SECRET))),
        (400, packet(relay_meta(**{"content-type": "application/json"}))),
        (400, packet(b'{"device":"other",' + relay_meta()[1:])),
        (403, packet(relay_meta(device="other"), device="other", secret="other-secret")),
        (
            403,
            packet(
                relay_meta(),
                secret=invitation,
                **{"X-Ear-Invite-Id": hashlib.sha256(invitation.encode()).hexdigest()},
            ),
        ),
        (413, packet(relay_meta(**{"Content-Length": "1025"}))),
    ]

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_relay(pairing, opt_in.app)),
            base_url="http://test",
        ) as relay:
            for status, (headers, frames) in cases:

                async def body(first=frames[0]):
                    yield first
                    pytest.fail("relay read payload after rejecting metadata")

                response = await relay.post(RELAY, headers=headers, content=body())
                assert response.status_code == status, response.text
                assert "X-Ear-Receipt" not in response.headers

    asyncio.run(run())
    assert not opt_in.attempts


def test_relay_frame_length_body_cap_allowlist_and_timeout(opt_in, pairing, monkeypatch):
    with TestClient(create_relay(pairing, opt_in.app)) as relay:
        cases = [
            (400, packet(relay_meta(), PAYLOAD)),  # No authenticated terminal frame.
            (400, packet(relay_meta(**{"Content-Length": "1"}), PAYLOAD, b"")),
            (400, packet(relay_meta(), b"x" * 65537, b"")),
            (413, packet(relay_meta(), b"x" * (opt_in.policy.limit_bytes + 1), b"")),
            (413, packet(relay_meta(), *([b"x"] * opt_in.policy.limit_bytes), b"")),
        ]
        for status, (headers, frames) in cases:
            reply = relay.post(RELAY, headers=headers, content=b"".join(frames))
            assert reply.status_code == status and "X-Ear-Receipt" not in reply.headers

    monkeypatch.setattr(material_http, "BODY_SECONDS", 0.05)
    headers, frames = packet(relay_meta(), PAYLOAD, b"")

    async def stalled():
        yield frames[0]
        await asyncio.sleep(5)

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_relay(pairing, opt_in.app)),
            base_url="http://test",
        ) as relay:
            response = await relay.post(RELAY, headers=headers, content=stalled())
            assert response.status_code == 408 and "X-Ear-Receipt" not in response.headers

    asyncio.run(run())
    assert not opt_in.attempts and not list(opt_in.root.iterdir())


def test_real_inbox_and_paired_transport_deliver_independently(tmp_path, monkeypatch, pairing):
    import wave
    from io import BytesIO

    from ear_adapter.material_processing import enqueue_audio
    from ear_adapter.recording_intake import RecordingIntake
    from ear_contracts.sequential import SequentialRecord
    from ear_materials import Inbox
    from ear_storage_client import MemoryStorage, Query
    from geo_adapter.material_processing import publish_gps

    root = tmp_path / "materials"
    root.mkdir(mode=0o700)
    rec_root = tmp_path / "recordings"
    rec_root.mkdir(mode=0o700)
    recording = RecordingIntake(rec_root)
    recording.arm_new_uploads()
    conf = tmp_path / "routes.json"
    monkeypatch.setenv("EAR_MATERIAL_ROOT", str(root))
    monkeypatch.setenv("EAR_MATERIAL_POLICY", str(conf))
    lanes = (("recording_audio", "recording"), ("gps_points", "location"))
    routes = [
        dict(source=f"phone:{DEVICE}", kind=kind, target=target, versions=[1], max_bytes=65536)
        for kind, target in lanes
    ]
    targets = [dict(id=target, accepts={kind: [1]}) for kind, target in lanes]
    conf.write_text(json.dumps(dict(routes=routes, targets=targets)))
    conf.chmod(0o600)
    app = create_app(pairing)
    output = BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\0\0" * 16000)
    audio = output.getvalue()
    stamp = MATERIAL["X-Ear-Material-Captured-At"]
    gps = json.dumps(dict(points=[dict(sampled_at=stamp, latitude=0.0, longitude=0.0)])).encode()
    audio_meta = MATERIAL | {"X-Ear-Material-Kind": "recording_audio", "Content-Type": "audio/wav"}
    gps_meta = MATERIAL | {"X-Ear-Material-Kind": "gps_points"}
    with TestClient(app) as client:
        audio_first = client.post(PATH, headers=AUTH | audio_meta, content=audio)
        assert audio_first.status_code == 200, audio_first.text
        assert audio_first.json()["state"] == "accepted"
        assert client.post(PATH, headers=AUTH | gps_meta, content=b"").status_code == 400
    relay_input, frames = packet(relay_meta(**gps_meta), gps, b"")
    with TestClient(create_relay(pairing, app)) as client:
        result = client.post(RELAY, headers=relay_input, content=b"".join(frames))
    assert result.status_code == 200 and result.headers.get("X-Ear-Receipt"), result.text
    # Reopen with the same persisted inbox and no existing routing rules.
    conf.write_text(json.dumps(dict(routes=[], targets=[])))
    with TestClient(create_app(pairing)) as restarted:
        duplicate = restarted.post(PATH, headers=AUTH | gps_meta, content=gps).json()
        assert duplicate["duplicate"] is True and duplicate["state"] == "accepted"
        fresh = gps_meta | {"X-Ear-Material-Id": "new-gps"}
        assert restarted.post(PATH, headers=AUTH | fresh, content=gps).status_code == 403
    inbox = Inbox(root)
    storage = MemoryStorage().client("adapter")
    assert (
        inbox.deliver_once("location", lambda job, f: publish_gps(storage, job, f)) == "dispatched"
    )
    assert (
        inbox.deliver_once("recording", lambda job, f: enqueue_audio(recording, job, f))
        == "dispatched"
    )
    (point,) = storage.query(Query("gps_point")).items
    assert isinstance(point, SequentialRecord) and point.collection_channel_id == f"phone:{DEVICE}"
    assert len(recording.recent_receipts()) == 1
