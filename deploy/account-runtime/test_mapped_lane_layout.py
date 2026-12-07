"""Disposable layout, real SQLite/directory/ASGI and fake Storage; no services."""

from __future__ import annotations

import fcntl
import io
import json
import os
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from ear_adapter.recording_intake import RecordingIntake
from ear_api.managed_accounts_http import ACCOUNT_RUNTIME
from ear_api.multiuser import MultiuserSettings
from ear_api.private_settings import PrivateSettingsFile
from ear_api.upstream import GatewayError
from ear_contracts import new_id
from fastapi.testclient import TestClient
from pydantic import ValidationError

from modules.core.api.tests.test_dynamic_accounts import (
    FRONT_C,
    STORE_C,
    URLS,
    C,
    D,
    Environment,
)
from modules.core.api.tests.test_dynamic_accounts import env as env
from modules.core.api.tests.test_dynamic_accounts import terminals as terminals
from modules.core.api.tests.test_managed_accounts_http import MODEL, fail, write_headers
from modules.core.api.tests.test_managed_only_multiuser import fresh_env as fresh_env
from modules.core.api.tests.test_multiuser import ORIGIN, auth

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import mapped_lane_layout as layout
finally:
    sys.path.pop(0)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux mapped layout")

CLAIM = "a" * 24


def request(subject=C, claim=CLAIM):
    return layout.LaneRequest(version=1, subject=subject, claim=claim)


def publication(req, **overrides):
    fields = dict(
        **req.model_dump(),
        storage_port=int(URLS[2].split(":")[-1]),
        binding_token=FRONT_C,
        storage_token=STORE_C,
    )
    return layout.PublishRequest.model_validate(fields | overrides)


def settings(env: Environment):
    return MultiuserSettings.model_validate(env.config)


def test_real_asgi_exact_dto_and_resume_after_descriptor_before_cas(env, terminals, monkeypatch):
    config = settings(env)
    req = request()
    root = env.resources / C
    spool = root / "spool"
    profile = root / "model-profile/profile.json"
    db = spool / "intake.sqlite3"
    run = layout.run
    put = PrivateSettingsFile.write
    static_a, _, dynamic_c, _ = terminals
    identifier = new_id()
    static_a.seed([identifier], "static")
    dynamic_c.seed([identifier], "mapped")
    route = f"/v1/records/activity/{identifier}"
    both_locked = []
    directory_file = config.account_directory_file
    assert directory_file is not None

    def write(file, fd, data):
        if file.path == env.target(C):
            for path in (directory_file.parent, env.registry):
                probe = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
                try:
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
                finally:
                    os.close(probe)
            both_locked.append(True)
            put(file, fd, data)
            raise OSError  # Replace landed; do not mark ready or retract the descriptor.
        return put(file, fd, data)

    with TestClient(env.app(), base_url=ORIGIN) as web:
        assert (
            web.get(route, headers=auth(env.static_user)).json()["payload"]["title_md"]
            == "static-0"
        )
        issued = web.post(
            "/v1/settings/accounts", headers=write_headers(env.admin), json={"subject": C}
        )
        assert issued.status_code == 201
        login = issued.json()["credential"]
        with pytest.raises(layout.LayoutError):
            run(config, "prepare", req)
        assert not root.exists()
        reject = web.post(ACCOUNT_RUNTIME, headers=write_headers(login), json={"storage_port": 1})
        fail(reject, 422, "invalid_input")
        queued = web.post(ACCOUNT_RUNTIME, headers=write_headers(login), json={})
        assert queued.status_code == 202 and queued.json() == {"state": "pending"}
        assert run(config, "prepare", req) == "prepared"
        assert run(config, "verify", req) == "verified"
        assert not profile.exists() and not env.target(C).exists()
        assert all(
            p.stat().st_mode & 0o777 == 0o700
            for p in (root, spool, spool / "blobs", profile.parent)
        )
        assert db.stat().st_mode & 0o777 == 0o600
        watermark = RecordingIntake(spool)._cutover()
        old_db = db.stat()
        assert watermark == 0

        with monkeypatch.context() as patch:
            patch.setattr(PrivateSettingsFile, "write", write)
            with pytest.raises(GatewayError, match="mapped_layout_unavailable"):
                run(config, "publish", publication(req))
        assert both_locked == [True]
        assert env.directory.runtime_status(C) == ("active", "pending")
        assert env.target(C).stat().st_mode & 0o777 == 0o600
        assert json.loads(env.target(C).read_bytes()) == {
            "version": 1,
            "account": {
                "public_origin": ORIGIN,
                "storage_url": URLS[2],
                "recording_intake_root": str(spool),
                "recording_intake_owner": C,
                "bindings": [
                    {"subject": C, "role": "user", "token": FRONT_C, "storage_token": STORE_C}
                ],
            },
            "model_profile_file": str(profile),
        }
        fail(web.get(route, headers=auth(login)), 503, "personal_lane_unavailable")
        assert not dynamic_c.requests
        for token in (FRONT_C, STORE_C):
            fail(web.get(ACCOUNT_RUNTIME, headers=auth(token)), 401, "unauthenticated")

        published = env.target(C).stat()
        assert run(config, "publish", publication(req)) == "ready"
        assert run(config, "publish", publication(req)) == "ready"
        assert env.target(C).stat().st_ino == published.st_ino
        assert web.get(ACCOUNT_RUNTIME, headers=auth(login)).json() == {"state": "ready"}
        assert web.get(route, headers=auth(login)).json()["payload"]["title_md"] == "mapped-0"
        assert {token for _, _, token in dynamic_c.requests} == {STORE_C}
        assert web.get(MODEL, headers=auth(login)).json()["configured"] is False
        assert "recording_upload" not in web.get("/v1/session", headers=auth(login)).json()
        assert not web.get(
            "/v1/settings/module-controls/recording_upload", headers=auth(login)
        ).json()["enabled"]
        assert db.stat().st_ino == old_db.st_ino and RecordingIntake(spool)._cutover() == watermark


@pytest.mark.parametrize("armed", [False, True])
def test_prepare_does_not_adopt_or_rearm_unknown_sqlite(env, armed):
    env.enroll(C)
    config = settings(env)
    req = request()
    root = env.resources / C
    root.mkdir(0o700)
    spool = root / "spool"
    intake = RecordingIntake(spool)
    if armed:
        intake.accept(
            io.BytesIO(b"RIFF\0\0\0\0WAVE"),
            collection_channel_id="fixture:recording",
            source="fixture",
            source_id=None,
            started_at="2026-01-01T00:00:00Z",
            media_type="audio/wav",
        )
        intake.arm_new_uploads()
        assert intake._cutover() == 1
    db_path = spool / "intake.sqlite3"
    before = db_path.read_bytes()
    for operation in ("prepare", "verify", "publish"):
        with pytest.raises((layout.LayoutError, GatewayError)):
            layout.run(config, operation, publication(req) if operation == "publish" else req)
    assert db_path.read_bytes() == before
    assert not (root / "model-profile").exists() and not env.target(C).exists()
    assert env.directory.runtime_status(C) == ("active", "pending")


@pytest.mark.parametrize(
    "defect", ["claim", "watermark", "lost-db", "new-db-inode", "profile-link", "public-profile"]
)
def test_rejects_changed_fixed_state(env, defect):
    env.enroll(C)
    config = settings(env)
    req = request()
    layout.run(config, "prepare", req)
    root = env.resources / C
    db_path = root / "spool/intake.sqlite3"
    profile = root / "model-profile/profile.json"
    if defect == "claim":
        req = request(claim="b" * 24)
    elif defect == "watermark":
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("UPDATE audio_cutover SET skip_through = 1 WHERE singleton = 1")
    elif defect == "lost-db":
        db_path.unlink()
    elif defect == "new-db-inode":
        fresh = db_path.with_suffix(".tmp")
        fresh.write_bytes(db_path.read_bytes())
        fresh.chmod(0o600)
        fresh.replace(db_path)
    elif defect == "profile-link":
        profile.symlink_to(db_path)
    else:
        profile.touch()
        profile.chmod(0o644)  # Make the test defect independent of the process umask.
    for operation in ("prepare", "verify", "publish"):
        with pytest.raises((layout.LayoutError, ValueError, GatewayError)):
            layout.run(config, operation, publication(req) if operation == "publish" else req)
    assert not env.target(C).exists()


def test_verify_preserves_post_cutover_jobs_and_atomic_profile_replacement(env, monkeypatch):
    env.enroll(C)
    config = settings(env)
    req = request()
    layout.run(config, "prepare", req)
    root = env.resources / C
    spool = RecordingIntake(root / "spool")
    job = spool.accept(
        io.BytesIO(b"RIFF\0\0\0\0WAVE"),
        collection_channel_id="fixture:recording",
        source="fixture",
        source_id=None,
        started_at="2026-01-01T00:00:00Z",
        media_type="audio/wav",
    )
    profile = PrivateSettingsFile(root / "model-profile/profile.json", 4096, "test")
    with profile.locked(write=True) as fd:
        profile.write(fd, b"{}\n")
        before = profile.path.stat().st_ino
        profile.write(fd, b'{"revision":2}\n')
    assert profile.path.stat().st_ino != before

    def forbidden(*_args):
        pytest.fail("existing spool must not be opened with the stock constructor or re-armed")

    monkeypatch.setattr(RecordingIntake, "__init__", forbidden)
    monkeypatch.setattr(RecordingIntake, "arm_new_uploads", forbidden)
    assert layout.run(config, "prepare", req) == "prepared"
    assert layout.run(config, "verify", req) == "verified"
    assert layout.run(config, "publish", publication(req)) == "ready"
    assert spool._cutover() == 0 and spool.recent_receipts()[0]["id"] == job.id
    assert profile.path.read_bytes() == b'{"revision":2}\n'


def test_publication_conflict_and_disable_leave_no_new_descriptor(env):
    env.enroll(C)
    env.enroll(D)
    config = settings(env)
    c, d = request(), request(D, "b" * 24)
    for req in (c, d):
        assert layout.run(config, "prepare", req) == "prepared"
    for fields in (
        {"storage_port": int(ORIGIN.split(":")[-1])},
        {"storage_token": env.static_user},
    ):
        with pytest.raises(layout.LayoutError):
            layout.run(config, "publish", publication(c, **fields))
    assert not env.target(C).exists()
    layout.run(config, "publish", publication(c))
    original = env.target(C).read_bytes()
    for req in (publication(d, binding_token="D" * 43), publication(d, storage_port=18293)):
        with pytest.raises(layout.LayoutError):
            layout.run(config, "publish", req)
    with pytest.raises(layout.LayoutError):
        layout.run(config, "publish", publication(c, storage_port=18293))
    env.directory.disable(env.admin, subject=D, expected_revision=1)
    with pytest.raises(layout.LayoutError):
        layout.run(
            config,
            "publish",
            publication(d, storage_port=18293, binding_token="D" * 43, storage_token="d" * 43),
        )
    assert env.directory.runtime_status(D) == ("disabled", "pending")
    assert env.target(C).read_bytes() == original and not env.target(D).exists()


def test_ready_readback_requires_exact_descriptor_and_never_recreates_it(env, monkeypatch):
    env.enroll(C)
    config = settings(env)
    req = request()
    layout.run(config, "prepare", req)
    put = PrivateSettingsFile.write

    def lose_cas_reply(file, fd, data):
        put(file, fd, data)
        if file.path == config.account_directory_file:
            raise OSError

    with monkeypatch.context() as patch:
        patch.setattr(PrivateSettingsFile, "write", lose_cas_reply)
        with pytest.raises(GatewayError, match="mapped_layout_unavailable"):
            layout.run(config, "publish", publication(req))
    assert env.directory.runtime_status(C) == ("active", "ready")
    assert layout.run(config, "publish", publication(req)) == "ready"
    env.target(C).unlink()
    with pytest.raises(layout.LayoutError):
        layout.run(config, "publish", publication(req))
    assert not env.target(C).exists()


@pytest.fixture
def cli_process_state():
    # main() is a one-shot CLI, but this test calls it inside pytest. Keep its
    # real umask/timeout behavior without leaking process state to later tests.
    previous_mask = os.umask(0o077)
    os.umask(previous_mask)
    previous_alarm = signal.getsignal(signal.SIGALRM)
    try:
        yield
    finally:
        os.umask(previous_mask)
        signal.signal(signal.SIGALRM, previous_alarm)


@pytest.mark.usefixtures("cli_process_state")
def test_cli_fixed_protected_config_and_bounded_frames(env, tmp_path, monkeypatch, capsys):
    env.enroll(C)
    config = tmp_path / "api.json"
    config.write_text(json.dumps(env.config, default=str))
    config.chmod(0o600)
    path, req = str(config), request()
    raw = req.model_dump_json().encode()
    wrong_uid = subprocess.run(
        [sys.executable, str(HERE / "mapped_lane_layout.py"), "prepare", path],
        input=raw,
        capture_output=True,
        timeout=5,
        check=False,
    )
    if os.getresuid() != (10001,) * 3:
        assert wrong_uid.returncode == 1 and wrong_uid.stdout == b'{"status":"unavailable"}\n'
        assert not wrong_uid.stderr and not (env.resources / C).exists()
    # Here only the identity gate is mocked. Filesystem ownership stays real;
    # test_real_asgi_* exercises the existing API/defaults, not a mocked ASGI app.
    ids = (10001,) * 3
    monkeypatch.setattr(
        layout,
        "os",
        SimpleNamespace(
            **(
                vars(os)
                | {"getresuid": lambda: ids, "getresgid": lambda: ids, "getgroups": lambda: []}
            )
        ),
    )

    def call(operation, body):
        monkeypatch.setattr(sys, "argv", ["mapped_lane_layout.py", operation, path])
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(body)))
        code = layout.main()
        out, err = capsys.readouterr()
        assert not err
        return code, json.loads(out)["status"]

    for bad in (b"x" * 1025, b'{"version":1,"version":1}', raw[:-1] + b',"argv":["no"]}'):
        assert call("prepare", bad) == (1, "unavailable")
    config.chmod(0o644)
    assert call("prepare", raw) == (1, "unavailable")
    config.chmod(0o600)
    assert call("prepare", raw) == (0, "prepared")
    assert call("verify", raw) == (0, "verified")
    payload = req.model_dump() | {
        "storage_port": 18292,
        "binding_token": FRONT_C,
        "storage_token": STORE_C,
    }
    assert call("publish", json.dumps(payload).encode()) == (0, "ready")
    assert call("publish", json.dumps(payload | {"storage_token": "bad"}).encode()) == (
        1,
        "unavailable",
    )
    for fields in ({"version": True}, {"subject": "../alpha"}, {"command": "sh"}):
        with pytest.raises(ValidationError):
            layout.LaneRequest.model_validate(req.model_dump() | fields)


def test_fresh_zero_static_real_layout_publication_and_asgi(fresh_env, terminals):
    env = fresh_env
    config = settings(env)
    assert not config.accounts
    token = env.enroll(C)
    req = request()
    with TestClient(env.app(), base_url=ORIGIN) as web:
        assert layout.run(config, "prepare", req) == "prepared"
        assert layout.run(config, "verify", req) == "verified"
        assert layout.run(config, "publish", publication(req)) == "ready"
        assert layout.run(config, "publish", publication(req)) == "ready"
        assert web.get(ACCOUNT_RUNTIME, headers=auth(token)).json() == {"state": "ready"}
        assert web.get(MODEL, headers=auth(token)).json()["configured"] is False
        assert not web.get(
            "/v1/settings/module-controls/recording_upload", headers=auth(token)
        ).json()["enabled"]
        dto = json.loads(env.target(C).read_bytes())
        assert dto["account"]["public_origin"] == ORIGIN
        assert not Path(dto["model_profile_file"]).exists()
        assert not config.accounts


@pytest.mark.parametrize("fault", ["unknown-root", "unknown-registry", "api-endpoint"])
def test_fresh_layout_preserves_unknown_resource_and_collision_checks(fresh_env, fault):
    env = fresh_env
    env.enroll(C)
    config, req = settings(env), request()
    if fault == "unknown-root":
        (env.resources / C).mkdir(mode=0o700)
        marker = env.resources / C / "unclaimed.txt"
        marker.write_text("synthetic unknown data")
        with pytest.raises(GatewayError, match="mapped_layout_unavailable"):
            layout.run(config, "prepare", req)
        assert marker.read_text() == "synthetic unknown data"
    else:
        assert layout.run(config, "prepare", req) == "prepared"
        if fault == "unknown-registry":
            marker = env.registry / "unknown.json"
            marker.write_text("{}")
            marker.chmod(0o600)
        port = int(ORIGIN.rsplit(":", 1)[1]) if fault == "api-endpoint" else 18292
        with pytest.raises(layout.LayoutError):
            layout.run(config, "publish", publication(req, storage_port=port))
        if fault == "unknown-registry":
            assert (env.registry / "unknown.json").read_text() == "{}"
    assert not env.target(C).exists()
    assert env.directory.runtime_status(C) == ("active", "pending")
