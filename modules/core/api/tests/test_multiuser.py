"""The preview gateway over two independent loopback Storage wire fakes."""

from __future__ import annotations

import io
import json
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ear_adapter.recording_intake import RecordingIntake
from ear_api import interaction_paths
from ear_api.cli import main
from ear_api.multiuser import MultiuserSettings, create_multiuser_app
from ear_contracts import new_id
from ear_storage_client import Context, Create, Query
from fastapi.testclient import TestClient
from pydantic import ValidationError

from .conftest import STORAGE_ADMIN, STORAGE_USER, FakeStorage, tcp_server

ORIGIN = "http://127.0.0.1:18286"
KEY_A = "A" * 43
KEY_B = "B" * 43


def auth(key):
    return {"Authorization": f"Bearer {key}"}


def configuration(url_a="http://storage-a:8000", url_b="http://storage-b:8000") -> dict[str, Any]:
    return {
        "accounts": [
            {
                "storage_url": url,
                "public_origin": ORIGIN,
                "bindings": [
                    {"subject": label, "role": "user", "token": key, "storage_token": storage_key}
                ],
            }
            for url, label, key, storage_key in (
                (url_a, "preview-a", KEY_A, STORAGE_USER),
                (url_b, "preview-b", KEY_B, STORAGE_ADMIN),
            )
        ]
    }


class AccountStorage(FakeStorage):
    def __init__(self, credential):
        self.credential = credential
        super().__init__()

    def auth(self, request):
        token = super().auth(request)
        return token if token == self.credential else None

    def seed(self, record_ids, marker):
        start = datetime(2026, 1, 1, tzinfo=UTC)
        self.storage.client("extraction").write(
            [
                Create(
                    "activity",
                    record_id,
                    {"title_md": f"{marker}-{i}"},
                    event_start=start + timedelta(hours=i),
                    event_end=start + timedelta(hours=i + 1),
                )
                for i, record_id in enumerate(record_ids)
            ],
            Context.system(),
        ).check()


@pytest.fixture
def preview(tmp_path):
    a, b = AccountStorage(STORAGE_USER), AccountStorage(STORAGE_ADMIN)
    with tcp_server(a.app) as url_a, tcp_server(b.app) as url_b:
        config = configuration(url_a, url_b)
        config["accounts"][0].update(
            source_evidence_read=True, recording_intake_root=str(tmp_path / "spool-a")
        )
        settings = MultiuserSettings.model_validate(config)
        with TestClient(create_multiuser_app(settings), base_url=ORIGIN) as client:
            yield client, a, b


def test_private_reads_and_writes_use_only_the_selected_storage(preview):
    client, a, b = preview
    shared, only_a, only_b = new_id(), new_id(), new_id()
    a.seed((shared, only_a), "synthetic-a")
    b.seed((shared, only_b), "synthetic-b")
    shared_path = f"/v1/records/activity/{shared}"
    feedback = {
        "request_id": new_id(),
        "module": "extraction",
        "command": {
            "kind": "rule_create",
            "rule": {"scope": "synthetic", "instruction": "synthetic"},
        },
    }
    accepted = client.post("/v1/feedback", json=feedback, headers=auth(KEY_A))
    assert accepted.status_code == 202
    feedback_path = f"/v1/feedback/{accepted.json()['feedback_id']}/status"
    assert len(a.client.query(Query("feedback")).items) == 1
    assert not b.client.query(Query("feedback")).items
    for key, marker, own, foreign, storage, alternate in (
        (KEY_A, "synthetic-a", only_a, only_b, a, b),
        (KEY_B, "synthetic-b", only_b, only_a, b, a),
    ):
        before = list(alternate.requests)
        reply = client.get(shared_path, headers=auth(key))
        assert reply.status_code == 200
        assert reply.json()["payload"]["title_md"] == f"{marker}-0"
        assert reply.headers["cache-control"] == "no-store"
        assert "set-cookie" not in reply.headers
        listing = client.get("/v1/records/activity", headers=auth(key)).json()
        assert {item["id"] for item in listing["items"]} == {shared, own}
        assert client.get(f"/v1/records/activity/{foreign}", headers=auth(key)).json() == {
            "code": "not_found"
        }
        history = client.get(shared_path + "/history", headers=auth(key)).json()
        assert [item["payload"]["title_md"] for item in history["items"]] == [f"{marker}-0"]
        assert alternate.requests == before
        assert storage.requests and {item[2] for item in storage.requests} == {storage.credential}
    assert client.get(feedback_path, headers=auth(KEY_A)).json()["status"] == "pending"
    assert client.get(feedback_path, headers=auth(KEY_B)).status_code == 404


def test_authentication_is_header_only_and_revocation_has_no_fallback(preview):
    client, a, b = preview
    client.cookies.set("token", KEY_A)
    rejected = [
        {},
        {"X-User-Id": "preview-a", "X-Forwarded-User": "preview-b"},
        auth("Z" * 43),
        auth(STORAGE_USER),
        {"Authorization": f"bearer {KEY_A}"},
        {"Authorization": f"Bearer\t{KEY_A}"},
        {"Authorization": f"Bearer {KEY_A}, Bearer {KEY_B}"},
        {"Authorization": "Bearer " + "x" * 44},
        [("authorization", f"Bearer {KEY_A}"), ("Authorization", f"Bearer {KEY_B}")],
        [("Authorization", f"Bearer {KEY_A}")] * 2,
    ]
    for headers in rejected:
        reply = client.get(f"/v1/me?token={KEY_A}&subject=preview-b", headers=headers)
        assert reply.status_code == 401
        assert reply.json() == {"code": "unauthenticated"}
        assert reply.headers["www-authenticate"] == "Bearer"
        assert "set-cookie" not in reply.headers and not client.cookies.get("session")
    assert client.get("/v1/web-views", headers=auth("Z" * 43)).status_code == 401
    assert client.get("/v1/session", headers=auth("Z" * 43)).status_code == 401
    assert a.requests == b.requests == []
    assert client.get("/v1/me?subject=preview-b", headers=auth(KEY_A)).status_code == 422
    reply = client.get("/v1/me", headers={**auth(KEY_A), "X-Forwarded-User": "preview-b"})
    assert reply.json() == {"subject": "preview-a", "role": "user"}
    assert b.requests == []
    a.revoked.add(STORAGE_USER)
    assert client.get("/v1/me", headers=auth(KEY_A)).status_code == 401
    assert client.get("/health/ready", headers=auth(KEY_A)).status_code == 503
    assert b.requests == []
    before = list(a.requests)
    assert client.get("/v1/me", headers=auth(KEY_B)).json() == {
        "subject": "preview-b",
        "role": "user",
    }
    assert client.get("/health/ready", headers=auth(KEY_B)).status_code == 200
    assert a.requests == before


def test_public_shell_is_neutral_and_other_surfaces_stay_closed(preview):
    client, a, b = preview
    meta = client.get("/v1/session")
    assert meta.json() == {"test_no_auth": False, "multiuser_preview": True}
    assert meta.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in meta.headers["content-security-policy"]
    assert "set-cookie" not in meta.headers
    assert client.get("/v1/session?account=preview-a").status_code == 422
    caps_a = client.get("/v1/session", headers=auth(KEY_A)).json()
    assert caps_a["source_evidence_read"] and caps_a["recording_upload"]
    assert client.get("/v1/session", headers=auth(KEY_B)).json() == {"test_no_auth": False}
    for key in (None, KEY_A, KEY_B):
        views = client.get("/v1/web-views", headers=auth(key) if key else {}).json()["modules"]
        assert any(view["id"] == "recording_upload" for view in views) == (key == KEY_A)
    assert client.get("/v1/settings/navigation").status_code == 200
    assert client.get("/", follow_redirects=False).headers["location"] == "/results/"
    assert client.get("/results/").status_code == 200
    assert client.head("/results/results.js").status_code == 200
    asset = client.get("/results/results-user-modules.js")
    assert asset.status_code == 200
    assert asset.headers["cache-control"] == "no-store"
    assert client.get("/results/?view=user-modules").status_code == 200
    assert client.get("/results/module-assets/recording_upload/recording.js").status_code == 200
    assert client.get("/health/live").json() == {"status": "alive"}
    for path in ("/v1/me", "/v1/records/activity", "/health/ready", "/v1/recording-uploads"):
        assert client.get(path).status_code == 401
    for path in (
        "/unknown",
        "/results/.env",
        "/results/module-assets/recording_upload/secret.json",
        "/results/no-such-asset.js",
        "/plugins/",
        "/v1/not-a-route",
        "/v1/plugins",
        "/v1/module-center",
        "/v1/management/results",
        "/v1/settings/model",
        "/v1/actions/anything/execution",
        "/v1/location-uploads",
    ):
        for headers in ({}, auth(KEY_A), auth(KEY_B)):
            assert client.get(path, headers=headers).json() == {"code": "not_found"}
    assert a.requests == b.requests == []


def test_rejects_wrong_host_cross_origin_and_oversized_headers_before_dispatch(preview):
    client, a, b = preview
    for headers, status in (
        ({"Host": "wrong.invalid", "X-Forwarded-Host": "127.0.0.1:18286"}, 403),
        ([("Host", "127.0.0.1:18286")] * 2, 403),
        ({"Origin": "https://wrong.invalid"}, 403),
        ([("Origin", ORIGIN)] * 2, 403),
        ({"Sec-Fetch-Site": "cross-site"}, 403),
        ({"Cookie": "token=" + "x" * 16384}, 431),
    ):
        for path in ("/v1/me", "/results/"):
            request_headers = list(auth(KEY_A).items()) + (
                list(headers.items()) if isinstance(headers, dict) else headers
            )
            reply = client.get(path, headers=request_headers)
            assert reply.status_code == status
            assert "access-control-allow-origin" not in reply.headers
    assert a.requests == b.requests == []


@pytest.mark.parametrize(
    "change",
    [
        {"public_origin": None},
        {"public_origin": "http://127.0.0.1:28286"},
        {"static_dir": None},
        {"storage_url": "http://STORAGE-A.:8000/"},
        {"storage_url": "https://storage-a:8000/"},
        {"test_no_auth": True},
        {"execution_journal": "/state/journal"},
        {"execution_action_v2": True},
        {"module_settings_file": "/state/modules.json"},
        {"model_settings_file": "/state/model.json"},
        {"external_modules_directory": "/"},
        {"location_upload_owner": "preview-b", "location_upload_storage_token": "C" * 43},
    ],
)
def test_config_rejects_mixed_scope_or_shared_storage(change):
    config = configuration()
    config["accounts"][1].update(change)
    with pytest.raises(ValidationError):
        MultiuserSettings.model_validate(config)


@pytest.mark.parametrize(
    "change",
    [
        {"subject": "preview-a"},
        {"role": "admin"},
        {"token": None},
        {"token": KEY_A},
        {"token": STORAGE_USER},
        {"storage_token": KEY_A},
        {"storage_token": STORAGE_USER},
    ],
)
def test_config_rejects_aliased_or_elevated_bindings(change):
    config = configuration()
    config["accounts"][1]["bindings"][0].update(change)
    with pytest.raises(ValidationError) as error:
        MultiuserSettings.model_validate(config)
    assert all(
        value not in str(error.value) for value in (KEY_A, KEY_B, STORAGE_USER, STORAGE_ADMIN)
    )


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("http://storage-a", "http://Storage-A:80/"),
        ("http://127.0.0.1:2345", "http://localhost:2345/"),
        ("http://127.0.0.1:2345", "http://127.1:2345/"),
        ("http://127.0.0.1:2345", "http://0x7f000001:2345/"),
        ("http://[::1]:2345/", "http://[0:0:0:0:0:0:0:1]:2345"),
        ("http://127.0.0.1:2345", "http://[::ffff:127.0.0.1]:2345"),
    ],
)
def test_config_rejects_canonical_endpoint_aliases(left, right):
    with pytest.raises(ValidationError, match="distinct Storage endpoints"):
        MultiuserSettings.model_validate(configuration(left, right))


def test_config_rejects_overlapping_spools_and_extra_bindings(tmp_path):
    config = configuration()
    first, second = config["accounts"]
    spool = tmp_path / "account-a"
    spool.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(spool)
    first["recording_intake_root"] = str(spool)
    for directory in (spool, spool / "account-b", alias):
        second["recording_intake_root"] = str(directory)
        with pytest.raises(ValidationError, match="recording spools must be disjoint"):
            MultiuserSettings.model_validate(config)
    second["recording_intake_root"] = str(tmp_path / "account-b")
    assert len(MultiuserSettings.model_validate(config).accounts) == 2
    second["bindings"].append(
        {"subject": "extra", "role": "user", "token": "C" * 43, "storage_token": "D" * 43}
    )
    with pytest.raises(ValidationError):
        MultiuserSettings.model_validate(config)


def test_spools_cannot_bind_mount_same_backing_subtree(tmp_path, monkeypatch):
    config = configuration()
    a, b = (tmp_path / name for name in ("record-a", "record-b"))
    a.mkdir(mode=0o700)
    b.mkdir(mode=0o700)
    for account, directory in zip(config["accounts"], (a, b), strict=True):
        account["recording_intake_root"] = str(directory)
    original = interaction_paths._coordinates

    def simulate_mount(path, mounts, **kwargs):
        entry, scope = original(path, mounts, **kwargs)
        if path in (a, b):
            scope = ("0:123", Path("/synthetic-backing/shared"))
        return entry, scope

    monkeypatch.setattr(interaction_paths, "_coordinates", simulate_mount)
    with pytest.raises(ValidationError, match="recording spools must be disjoint"):
        MultiuserSettings.model_validate(config)


def test_cli_preview_only_uses_its_protected_config(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("EAR_API_MULTIUSER_CONFIG", raising=False)
    path = tmp_path / "preview.json"
    path.write_text(json.dumps(configuration()))
    path.chmod(0o600)
    argv = ["ear-api", "check-multiuser"]
    monkeypatch.setattr("sys.argv", argv)
    monkeypatch.setenv("EAR_API_CONFIG", str(path))
    assert main() == 1  # No fallback to the single-user environment variable.
    monkeypatch.setenv("EAR_API_MULTIUSER_CONFIG", str(path))
    assert main() == 0  # Config checks do not connect to Storage.
    argv[1] = "check"
    assert main() == 1  # No auto-selection of preview mode.
    argv[1] = "check-multiuser"
    path.chmod(0o644)
    assert main() == 1
    path.chmod(0o600)
    symlink = tmp_path / "alias.json"
    symlink.symlink_to(path)
    argv.extend(["--config", str(symlink)])
    assert main() == 1
    argv[-1] = str(path)
    path.write_text('{"accounts":' + json.dumps(configuration()["accounts"]) + ',"accounts":[]}')
    assert main() == 1
    stdout, stderr = capsys.readouterr()
    assert stdout.splitlines().count('{"status":"configuration_valid"}') == 1
    assert all(
        value not in stdout + stderr for value in (KEY_A, KEY_B, STORAGE_USER, STORAGE_ADMIN)
    )


def test_cli_launch_disables_proxy_identity_and_request_logging(tmp_path, monkeypatch):
    path = tmp_path / "preview.json"
    path.write_text(json.dumps(configuration()))
    path.chmod(0o600)
    monkeypatch.setattr("sys.argv", ["ear-api", "serve-multiuser", "--config", str(path)])
    captured = {}

    def run(app, **kwargs):
        captured.update(kwargs)
        with TestClient(app, base_url=ORIGIN) as client:
            assert client.get("/health/live").status_code == 200

    monkeypatch.setattr("uvicorn.run", run)
    assert main() == 0
    assert captured["host"] == "127.0.0.1"
    assert captured["workers"] == 1
    assert captured["proxy_headers"] is False
    assert captured["access_log"] is False
    assert captured["ws"] == "none"


def test_recording_receipts_stay_in_the_authenticated_accounts_spool(tmp_path):
    a, b = AccountStorage(STORAGE_USER), AccountStorage(STORAGE_ADMIN)
    with tcp_server(a.app) as url_a, tcp_server(b.app) as url_b:
        config = configuration(url_a, url_b)
        for i, account in enumerate(config["accounts"]):
            spool = tmp_path / f"spool-{i}"
            account["recording_intake_root"] = str(spool)
            RecordingIntake(spool).arm_new_uploads()
        with TestClient(
            create_multiuser_app(MultiuserSettings.model_validate(config)), base_url=ORIGIN
        ) as client:
            data = io.BytesIO()
            with wave.open(data, "wb") as writer:
                writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                writer.writeframes(b"\0" * 128_000)
            route = "/v1/recording-uploads"
            started = "2026-01-01T00:00:00Z"
            upload = {
                "Origin": ORIGIN,
                "Content-Type": "audio/wav",
                "X-Recording-Started-At": started,
            }
            first = client.post(route, headers={**auth(KEY_A), **upload}, content=data.getvalue())
            assert first.status_code == 202
            assert b.requests == []
            first_path = f"{route}/{first.json()['id']}"
            assert client.get(first_path, headers=auth(KEY_B)).status_code == 404
            before = list(a.requests)
            second = client.post(route, headers={**auth(KEY_B), **upload}, content=data.getvalue())
            assert second.status_code == 202  # Same bytes, not a cross-account duplicate.
            assert a.requests == before
            second_path = f"{route}/{second.json()['id']}"
            assert client.get(second_path, headers=auth(KEY_A)).status_code == 404
            assert client.get(first_path, headers=auth(KEY_A)).json()["state"] == "queued"
            assert client.get(second_path, headers=auth(KEY_B)).json()["state"] == "queued"
