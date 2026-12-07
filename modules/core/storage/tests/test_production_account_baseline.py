"""Opt-in formal routing over real loopback API/Storage and one disposable PostgreSQL.

The populated lane is a stand-in, seeded only through local Storage and spool
interfaces. No production endpoints, backup tools, providers or workers are used.
"""

from __future__ import annotations

import hashlib
import io
import secrets
import stat
import wave
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from ear_adapter.recording_intake import RecordingIntake
from ear_api.config import Settings
from ear_api.multiuser import MultiuserSettings, create_multiuser_app
from ear_contracts import new_id
from ear_contracts.location_upload import CHANNEL
from ear_storage import AuthOperator, StorageService, migrate
from ear_storage.auth import IssuedPrincipal
from ear_storage.core_deployment import bootstrap_core, core_identity_policies
from ear_storage.http import create_app as storage_app
from ear_storage.location_upload import READ_TYPES, LocationUploadPolicy, bootstrap_location_upload
from ear_storage.schema import connection
from ear_storage_client import Context, Create, PermissionDenied, PutSystemRecord, Query, Update
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.remote_errors import AuthenticationError
from ear_storage_client.testing import ts
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import ValidationError

from .conftest import TestDsn
from .test_account_event_isolation import _database
from .test_api_gateway_integration import loopback

pytestmark = pytest.mark.postgres
START, END = "2026-11-05T09:00:00Z", "2026-11-05T09:01:00Z"
RECORDINGS = "/v1/recording-uploads"
LOCATIONS = "/v1/location-uploads"
MODEL = "/v1/settings/model"


@dataclass(frozen=True)
class Lane:
    subject: str
    dsn: TestDsn
    url: str
    user: IssuedPrincipal
    gps: IssuedPrincipal
    spool: Path
    bearer: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)

    def config(self, origin: str) -> dict[str, Any]:
        return {
            "public_origin": origin,
            "storage_url": self.url,
            "bindings": [
                {
                    "subject": self.subject,
                    "role": "user",
                    "token": self.bearer,
                    "storage_token": self.user.token,
                },
            ],
            "recording_intake_root": str(self.spool),
            "recording_intake_owner": self.subject,
            "location_upload_owner": self.subject,
            "location_upload_storage_token": self.gps.token,
        }


def _provision(stack: ExitStack, postgres_server: TestDsn, root: Path, subject: str) -> Lane:
    dsn = stack.enter_context(_database(postgres_server))
    migrate(dsn)
    assert bootstrap_core(dsn)
    bootstrap_location_upload(dsn)
    operator = AuthOperator(dsn)
    policy = core_identity_policies()["api_user"]
    user = operator.issue_principal(policy.module, read_types=policy.reads)
    gps = operator.issue_principal(CHANNEL, read_types=READ_TYPES)
    service = StorageService(dsn, location_upload_policy=LocationUploadPolicy(gps.principal_id))
    url = stack.enter_context(loopback(storage_app(service)))
    spool = root / subject
    RecordingIntake(spool).arm_new_uploads()
    return Lane(subject, dsn, url, user, gps, spool)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": "Bearer " + token}


def _seed_existing(lane: Lane) -> tuple[str, str, str]:
    activity_id = new_id()
    writer = AuthOperator(lane.dsn).issue_principal("extraction", read_types={"activity"})
    with RemoteStorageClient(writer.token, lane.url, module="extraction") as storage:
        storage.write(
            [
                Create(
                    "activity",
                    activity_id,
                    {"title_md": "Fixture activity v1"},
                    event_start=ts(START),
                    event_end=ts(END),
                )
            ],
            Context.system(),
            request_id=new_id(),
        ).check()
        storage.write(
            [
                Update("activity", activity_id, 1, {"title_md": "Fixture activity v2"}),
                PutSystemRecord("extraction_run", new_id(), {"state": "fixture"}),
            ],
            Context.system(),
            request_id=new_id(),
        ).check()
    with httpx.Client(base_url=lane.url, trust_env=False, timeout=5) as client:
        accepted = client.post(
            "/v1/location-intake",
            headers=_auth(lane.gps.token),
            json={"points": [{"sampled_at": START, "latitude": 10, "longitude": 20}]},
        )
    assert accepted.status_code == 201, accepted.text

    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x00\x00" * 32000)
    audio.seek(0)
    recording = RecordingIntake(lane.spool).accept(
        audio,
        collection_channel_id="web:manual-upload",
        source="web",
        source_id=None,
        started_at=START,
        media_type="audio/wav",
    )
    assert recording.state == "queued"
    return activity_id, accepted.json()["id"], recording.id


def _rows(dsn: TestDsn) -> dict[tuple[str, str], tuple[int, str]]:
    """Fingerprint each application table, including empty tables, in memory only."""
    with connection(dsn) as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        tables = conn.execute(
            "SELECT schemaname, tablename FROM pg_tables "
            "WHERE schemaname !~ '^pg_' AND schemaname <> 'information_schema'"
        ).fetchall()
        result = {}
        for schema, table in tables:
            records = conn.execute(
                sql.SQL("SELECT row_to_json(t)::text FROM {} AS t").format(
                    sql.Identifier(schema, table)
                )
            )
            values = sorted(text for (text,) in records)
            result[schema, table] = (
                len(values),
                hashlib.sha256("\n".join(values).encode()).hexdigest(),
            )
        return result


def _private_files(root: Path) -> dict[Path, tuple[int, int, str]]:
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    files = {}
    for path in root.rglob("*"):
        info = path.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISDIR(info.st_mode):
            assert mode == 0o700
        else:
            assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and mode in {0o400, 0o600}
            files[path.relative_to(root)] = (
                info.st_ino,
                mode,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
    return files


def _assert_credential_isolation(existing: Lane, fresh: Lane, activity_id: str) -> None:
    for source, target in ((existing, fresh), (fresh, existing)):
        own = conninfo_to_dict(source.dsn)
        other = conninfo_to_dict(target.dsn)
        assert (own["host"], own["port"]) == (other["host"], other["port"])
        assert own["dbname"] != other["dbname"] and own["user"] != other["user"]
        with connection(source.dsn) as conn:
            assert conn.execute("SELECT current_database(), current_user").fetchone() == (
                own["dbname"],
                own["user"],
            )
        foreign_dsn = TestDsn(make_conninfo(source.dsn, dbname=other["dbname"]))
        with (
            pytest.raises(psycopg.OperationalError, match="permission denied for database"),
            connection(foreign_dsn),
        ):
            pytest.fail("account role connected to the other database")
        with (
            RemoteStorageClient(source.user.token, source.url, module="api") as local,
            RemoteStorageClient(source.user.token, target.url) as foreign,
            RemoteStorageClient(source.bearer, source.url) as api_bearer,
        ):
            assert (local.get(activity_id) is not None) == (source is existing)
            with pytest.raises(AuthenticationError):
                foreign.get(activity_id)
            with pytest.raises(AuthenticationError):
                api_bearer.get(activity_id)
            with pytest.raises(PermissionDenied):
                local.list_plugin_directory()
        with httpx.Client(base_url=target.url, trust_env=False, timeout=5) as http:
            assert (
                http.get("/v1/location-intake", headers=_auth(source.gps.token)).status_code == 401
            )


def _api_reads(
    http: httpx.Client,
    existing: Lane,
    fresh: Lane,
    admin_bearer: str,
    activity_id: str,
    gps_id: str,
    receipt: str,
) -> None:
    owner, new, admin = map(_auth, (existing.bearer, fresh.bearer, admin_bearer))
    detail = f"/v1/records/activity/{activity_id}"
    gps = f"{LOCATIONS}/{gps_id}"
    job = f"{RECORDINGS}/{receipt}"

    def get(path: str, headers: dict[str, str], *, status: int = 200, **params: str) -> Any:
        response = http.get(path, headers=headers, params=params)
        assert response.status_code == status, (path, response.text)
        return response.json()

    neutral = {"multiuser": True, "test_no_auth": False}
    assert get("/v1/session", {}) == get("/v1/session", admin) == neutral
    for lane, headers in ((existing, owner), (fresh, new)):
        assert get("/v1/me", headers) == {"subject": lane.subject, "role": "user"}
        assert get("/v1/session", headers) == neutral | {
            "recording_upload": True,
            "location_upload": True,
        }
        assert get("/health/ready", headers)["status"] == "ready"
    assert get("/v1/me", admin) == {"subject": "operator", "role": "admin"}

    history = get(detail + "/history", owner)["items"]
    assert [(r["version"], r["payload"]["title_md"]) for r in history] == [
        (1, "Fixture activity v1"),
        (2, "Fixture activity v2"),
    ]
    assert get(detail, owner, version="1") == history[0]
    assert get(detail, owner) == history[1]
    assert get("/v1/timeline", owner)["items"] == [history[1]]
    assert get("/v1/timeline", new)["items"] == []

    assert [r["id"] for r in get(LOCATIONS, owner)["items"]] == [gps_id]
    assert get(gps, owner)["points"][0]["sampled_at"] == START
    assert [r["id"] for r in get(RECORDINGS, owner)["items"]] == [receipt]
    assert get(job, owner)["state"] == "queued"
    for path in (LOCATIONS, RECORDINGS):
        assert get(path, new)["items"] == []
    for path in (detail, detail + "/history", gps, job):
        assert get(path, new, status=404) == {"code": "not_found"}
        assert get(path, admin, status=403) == {"code": "user_required"}
        assert get(path, {}, status=401) == {"code": "unauthenticated"}
    for lane in (existing, fresh):
        for principal in (lane.user, lane.gps):
            assert get("/v1/me", _auth(principal.token), status=401) == {"code": "unauthenticated"}


def test_production_account_baseline(postgres_server: TestDsn, tmp_path: Path) -> None:
    with ExitStack() as stack:
        existing = _provision(stack, postgres_server, tmp_path, "existing")
        operator = AuthOperator(existing.dsn).issue_principal("api", admin=True)
        operator_bearer = secrets.token_urlsafe(32)
        activity_id, gps_id, receipt = _seed_existing(existing)
        model_file = tmp_path / "private" / "model.json"
        model_file.parent.mkdir(mode=0o700)
        model_file.touch(mode=0o600, exist_ok=False)
        model_file.write_text('{"model":"default","revision":1}\n', encoding="ascii")
        before = _rows(existing.dsn)
        spool_before = _private_files(existing.spool)
        settings_before = _private_files(model_file.parent)
        assert before["storage", "outbox"][0] > 0
        assert before["storage", "idempotency"][0] > 0

        fresh = _provision(stack, postgres_server, tmp_path, "fresh")
        empty = _rows(fresh.dsn)
        fresh_files = _private_files(fresh.spool)
        # A usable account has schema/catalog/auth metadata, but no application rows:
        # raw, versioned and system records, receipts, events, jobs or idempotency keys.
        metadata = {
            "meta",
            "registry",
            "publishers",
            "modules",
            "principals",
            "type_grants",
            "type_revisions",
            "relay_state",
        }
        assert {key for key, (count, _) in empty.items() if count} == {
            ("storage", table) for table in metadata
        }
        with connection(fresh.dsn) as conn:
            assert conn.execute("SELECT commit_seq FROM storage.meta").fetchone() == (0,)
            assert (
                conn.execute("SELECT 1 FROM storage.type_revisions WHERE revision <> 0").fetchall()
                == []
            )
        assert not any((fresh.spool / "blobs").iterdir())

        def app_for_origin(origin: str):
            # Only stock wiring, paths and disposable credentials go into settings.
            # Business records and uploads were seeded separately, never through config.
            a, b = existing.config(origin), fresh.config(origin)
            a["bindings"].append(
                {
                    "subject": "operator",
                    "role": "admin",
                    "token": operator_bearer,
                    "storage_token": operator.token,
                }
            )
            a["model_settings_file"] = str(model_file)
            with pytest.raises(ValidationError, match="exactly one ordinary binding"):
                MultiuserSettings.model_validate({"accounts": [a, b]})
            no_auth = {**b, "test_no_auth": True}
            assert Settings.model_validate(no_auth).test_no_auth  # valid single-lane setting
            with pytest.raises(ValidationError, match="unsupported multiuser account"):
                MultiuserSettings.model_validate({"mode": "production", "accounts": [a, no_auth]})
            config = MultiuserSettings.model_validate({"mode": "production", "accounts": [a, b]})
            return create_multiuser_app(config)

        _assert_credential_isolation(existing, fresh, activity_id)
        with (
            RemoteStorageClient(operator.token, fresh.url) as foreign_admin,
            RemoteStorageClient(fresh.user.token, fresh.url) as fresh_reader,
        ):
            with pytest.raises(AuthenticationError):
                foreign_admin.list_plugin_directory()
            assert fresh_reader.query(Query("activity")).items == ()
            assert fresh_reader.query(Query("gps_point")).items == ()

        with (
            loopback(app_for_origin=app_for_origin) as api_url,
            httpx.Client(base_url=api_url, trust_env=False, timeout=10) as http,
        ):
            _api_reads(http, existing, fresh, operator_bearer, activity_id, gps_id, receipt)
            admin = _auth(operator_bearer)
            model = http.get(MODEL, headers=admin)
            assert model.status_code == 200 and model.json() == {"model": "default", "revision": 1}
            assert http.get("/v1/plugins", headers=admin).status_code == 200
            for headers, denied in (
                ({}, 401),
                (_auth(existing.bearer), 403),
                (_auth(fresh.bearer), 403),
            ):
                assert http.get(MODEL, headers=headers).status_code == denied
                assert http.get("/v1/plugins", headers=headers).status_code == denied
                change = http.put(
                    MODEL,
                    headers=headers | {"Origin": api_url},
                    json={"model": "denied", "revision": 1},
                )
                assert change.status_code == denied
            assert http.get("/v1/me", headers=_auth(operator.token)).status_code == 401
            assert http.get("/v1/user-modules", headers=_auth(fresh.bearer)).status_code == 404

        assert _rows(existing.dsn) == before
        assert _rows(fresh.dsn) == empty
        assert _private_files(existing.spool) == spool_before
        assert _private_files(model_file.parent) == settings_before
        assert _private_files(fresh.spool) == fresh_files
