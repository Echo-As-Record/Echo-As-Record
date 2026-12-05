"""C32 materials seam: one installed fixture, two disposable account bindings.

The test installer supplies the trusted per-account bindings. It does not exercise
managed account reconciliation, production image handling, or business Storage.
"""

import json
import sqlite3
import struct
import zlib
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from urllib.parse import parse_qs, urlsplit

import pytest
from ear_ingest.app import create_app
from ear_ingest.pairing import Pairing
from ear_materials import Delivery
from ear_module_sdk import ModuleContext
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker

INTAKE = "/api/v1/source-materials"
DEVICE = "synthetic-camera"
SOURCE = f"phone:{DEVICE}"
TARGET = "image_fixture"
MAX_BYTES = 1024
METADATA = {
    "kind": "image",
    "version": 1,
    "material_id": "synthetic-frame-1",
    "captured_at": "2026-01-02T03:04:05Z",
    "media_type": "image/png",
}
HEADERS = {
    "Content-Type": "image/png",
    "X-Ear-Material-Kind": "image",
    "X-Ear-Material-Version": "1",
    "X-Ear-Material-Id": "synthetic-frame-1",
    "X-Ear-Material-Captured-At": "2026-01-02T03:04:05Z",
}


def pixel_png(rgb: bytes) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\x00" + rgb))
        + chunk(b"IEND", b"")
    )


@dataclass(frozen=True)
class Account:
    root: Path
    pairing: Pairing
    client: TestClient

    @property
    def inbox(self) -> Path:
        return self.root / "materials"

    @property
    def sink(self) -> Path:
        return self.root / "fixture-output.sqlite3"

    def enroll(self, device: str = DEVICE) -> dict[str, str]:
        code = parse_qs(urlsplit(self.pairing.invite("")).query)["code"][0]
        response = self.client.post(
            "/api/v1/pair", headers={"X-Device-Id": device, "X-Ear-Invitation": code}
        )
        assert response.status_code == 200
        return {"Authorization": f"Bearer {response.json()['token']}", "X-Device-Id": device}

    def dispatch(self, target: str = TARGET) -> str:
        # Test-only, durable, idempotent handoff; no image decoding or OCR.
        def receive(job: Delivery, stream: BinaryIO) -> None:
            assert (job.source, job.target) == (SOURCE, TARGET)
            metadata = job.material.model_dump(mode="json", exclude_none=True)
            assert metadata == METADATA
            payload = stream.read()
            with closing(sqlite3.connect(self.sink)) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS images (id TEXT PRIMARY KEY, body BLOB)")
                db.execute("INSERT OR IGNORE INTO images VALUES (?, ?)", (job.id, payload))
                assert db.execute("SELECT body FROM images WHERE id=?", (job.id,)).fetchone() == (
                    payload,
                )

        with ModuleContext.connect(TARGET, material_root=self.inbox, material_target=target) as ctx:
            assert ctx.material_consumer is not None
            return ctx.material_consumer.deliver_once(receive)

    def stored(self) -> list[tuple[str, bytes]]:
        with closing(sqlite3.connect(self.sink)) as db:
            return db.execute("SELECT id, body FROM images").fetchall()


@pytest.fixture
def initialize_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[str], Account]]:
    # Install once, before either account exists. Every binding reads this exact policy file.
    tmp_path = tmp_path.resolve()
    policy = tmp_path / "installed-routes.json"
    policy.write_text(
        json.dumps(
            {
                "targets": [{"id": TARGET, "accepts": {"image": [1]}}],
                "routes": [
                    {
                        "source": SOURCE,
                        "kind": "image",
                        "versions": [1],
                        "target": TARGET,
                        "max_bytes": MAX_BYTES,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    policy.chmod(0o600)

    with ExitStack() as services:

        def initialize(name: str) -> Account:
            root = tmp_path / name
            root.mkdir(mode=0o700)
            inbox = root / "materials"
            inbox.mkdir(mode=0o700)
            pairing = Pairing(root / "pairing")
            with monkeypatch.context() as env:
                for key in (
                    "EAR_INGEST_NATIVE_ROOT",
                    "EAR_INGEST_EVENT_URL",
                    "EAR_INGEST_NOTIFY_URL",
                    "EAR_TRANSCRIPTION_URL",
                ):
                    env.delenv(key, raising=False)
                env.setenv("EAR_MATERIAL_ROOT", str(inbox))
                env.setenv("EAR_MATERIAL_POLICY", str(policy))
                env.setenv("EAR_INGEST_TOKEN", f"synthetic-shared-{name}")
                env.setenv("EAR_INGEST_INBOX_ROOT", str(root / "legacy"))
                app = create_app(pairing)
            return Account(root, pairing, services.enter_context(TestClient(app)))

        yield initialize


def test_one_image_install_serves_two_accounts(
    initialize_account: Callable[[str], Account],
) -> None:
    schema = (
        Path(__file__).resolve().parents[1]
        / "contracts/source-material/source-material-v1.schema.json"
    )
    Draft202012Validator(
        json.loads(schema.read_text(encoding="utf-8")), format_checker=FormatChecker()
    ).validate(METADATA)

    a, red = initialize_account("alpha"), pixel_png(b"\xff\x00\x00")
    a_headers = HEADERS | a.enroll()
    first = a.client.post(INTAKE, headers=a_headers, content=red)
    assert first.status_code == 200
    a_receipt = first.json()
    assert a_receipt == {"id": a_receipt["id"], "state": "accepted", "duplicate": False}

    # Onboard the second account with the same install while alpha has pending work.
    b, blue = initialize_account("beta"), pixel_png(b"\x00\x00\xff")
    b_headers = HEADERS | b.enroll()
    # An account hint in the upload does not choose a different receiver.
    b_headers["X-User-Id"] = "alpha"
    assert b.dispatch() == "idle" and not b.sink.exists()
    for wrong_lane, headers, payload in ((a, b_headers, blue), (b, a_headers, red)):
        denied = wrong_lane.client.post(INTAKE, headers=headers, content=payload)
        assert denied.status_code == 401 and set(denied.json()) == {"detail"}

    second = b.client.post(INTAKE, headers=b_headers, content=blue)
    assert second.status_code == 200
    b_receipt = second.json()
    assert b_receipt == {"id": b_receipt["id"], "state": "accepted", "duplicate": False}
    assert a_receipt["id"] != b_receipt["id"]  # Same source, kind and client material ID.
    assert a.client.post(INTAKE, headers=a_headers, content=blue).status_code == 409
    assert b.dispatch("different_target") == "idle" and not b.sink.exists()

    assert b.dispatch() == "dispatched"
    assert b.stored() == [(b_receipt["id"], blue)]
    assert not a.sink.exists()
    assert a.client.post(INTAKE, headers=a_headers, content=red).json() == a_receipt | {
        "duplicate": True
    }
    assert a.dispatch() == "dispatched"
    assert a.stored() == [(a_receipt["id"], red)]

    for lane, headers, payload, receipt in (
        (a, a_headers, red, a_receipt),
        (b, b_headers, blue, b_receipt),
    ):
        assert lane.dispatch() == "idle"
        replay = lane.client.post(INTAKE, headers=headers, content=payload)
        assert replay.status_code == 200
        assert replay.json() == receipt | {"state": "dispatched", "duplicate": True}


def test_image_intake_rejects_uninstalled_routes_and_client_overrides(
    initialize_account: Callable[[str], Account],
) -> None:
    lane = initialize_account("alpha")
    authorized = HEADERS | lane.enroll()
    other = HEADERS | lane.enroll("unlisted-camera")
    payload = pixel_png(b"\x00\xff\x00")
    for status, headers, body in (
        (403, authorized | {"X-Ear-Material-Kind": "uninstalled_kind"}, payload),
        (403, authorized | {"X-Ear-Material-Version": "2"}, payload),
        (403, other, payload),  # A real credential without an installed route.
        (401, authorized | {"Authorization": "Bearer synthetic-shared-alpha"}, payload),
        (400, other | {"X-Ear-Material-Source": SOURCE}, payload),
        (400, authorized | {"X-Ear-Material-Target": TARGET}, payload),
        (413, authorized, b"x" * (MAX_BYTES + 1)),
    ):
        denied = lane.client.post(INTAKE, headers=headers, content=body)
        assert denied.status_code == status and set(denied.json()) == {"detail"}
    assert lane.dispatch() == "idle" and not lane.sink.exists()
