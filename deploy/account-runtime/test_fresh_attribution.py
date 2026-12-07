"""Fresh C32 split ownership: opt-in only; synthetic standalone and real HTTP/PG/NATS tests."""

from __future__ import annotations

import asyncio
import secrets
import sys
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import cast

import pytest
from ear_contracts import new_id
from ear_storage.http import create_app
from ear_storage.relay import RelayStore, run_relay
from ear_storage.service import StorageService
from ear_storage_client import AppendRaw, Context, Query
from ear_storage_client.testing import make_sequential
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from modules.core.storage.tests.conftest import nats_server as nats_server
from modules.core.storage.tests.conftest import postgres_server as postgres_server
from modules.core.storage.tests.test_api_gateway_integration import loopback

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import managed_runtime as runtime
    import provision_accounts as pa
    import provision_local as local
    import standby_db
    from test_provision_accounts import config
finally:
    sys.path.pop(0)

OPTIONS = pa.FreshAttribution(cosine_threshold=0.8, gps_threshold_m=10)


def test_existing_plan_never_adopts_new_profile(tmp_path):
    inv = config(tmp_path).inventory
    assert inv is not None
    root = pa.child_directory(inv.managed_runtime_resources_directory, "old")
    old = pa._plan(root / "plan.json", "old", inv)
    saved = pa.read_document(root / "plan.json")
    assert saved is not None and "fresh_attribution" not in saved
    assert old == pa._plan(root / "plan.json", "old", inv, fresh_attribution=OPTIONS)
    assert not set(local._OWNERS).intersection(local.lane_policies(pa.Lane(old, root)))
    fresh = pa.child_directory(inv.managed_runtime_resources_directory, "new")
    plan = pa._plan(fresh / "plan.json", "new", inv, fresh_attribution=OPTIONS)
    roles = local.lane_policies(pa.Lane(plan, fresh))
    assert set(local._OWNERS) <= set(roles) and "attribution" not in roles
    assert "gps_point" not in roles["recording_attribution"].reads
    assert "voiceprint" not in roles["location_attribution"].reads


def test_unassigned_standby_and_disabled_dispatch_never_open_state(tmp_path):
    inv = config(tmp_path).inventory
    assert inv is not None
    subject = "earslot_" + "c" * 24
    root = pa.child_directory(inv.managed_runtime_resources_directory, subject)
    lane = pa.Lane(pa._plan(root / "plan.json", subject, inv, fresh_attribution=OPTIONS), root)
    report = runtime.Report("done")
    for option in (None, OPTIONS):
        host = cast(
            runtime.Runtime, SimpleNamespace(config=SimpleNamespace(fresh_attribution=option))
        )
        directory = SimpleNamespace(slot_bindings=lambda: {})
        assert (
            runtime.Runtime._attribution_pass(host, report, {subject: lane}, directory, Event())
            == report
        )
    assert not (root / "identities").exists()


@pytest.mark.postgres
def test_uncalibrated_fresh_database_has_domain_owners_but_no_worker_tokens(
    tmp_path, postgres_server
):
    from ear_storage.repository import registry_from_db
    from ear_storage.schema import connection

    opts = conninfo_to_dict(postgres_server)
    opts.pop("connect_timeout")
    inv = config(tmp_path, dsn=make_conninfo("", **{k: str(v) for k, v in opts.items()})).inventory
    assert inv is not None
    root = pa.child_directory(inv.managed_runtime_resources_directory, "uncalibrated")
    lane = pa.Lane(pa._plan(root / "plan.json", "uncalibrated", inv), root)
    dsn = local._database(inv, lane, lambda: None)
    entries = local._identities(dsn, lane, lambda: None)
    assert not set(local._OWNERS).intersection(entries)
    with connection(dsn) as conn:
        registry = registry_from_db(conn)
        for dtype, owner in (
            ("person_attribution", "recording_attribution"),
            ("place_attribution", "location_attribution"),
        ):
            assert registry.get(dtype).writer == owner
            assert not conn.execute(
                "SELECT 1 FROM storage.principals WHERE module=%s", (owner,)
            ).fetchone()
    receipt = pa.read_document(root / "database.json")
    assert receipt is not None and receipt["profile"] == "mvp-core-split-v1"


@pytest.mark.postgres
def test_blank_seed_pins_profile_and_recovers_exact_six_scoped_identities(
    tmp_path, postgres_server
):
    opts = conninfo_to_dict(postgres_server)
    opts.pop("connect_timeout")
    cfg = config(
        tmp_path, dsn=make_conninfo("", **{k: str(v) for k, v in opts.items()})
    ).model_copy(update={"standby_database": True, "fresh_attribution": OPTIONS})
    assert standby_db.fill(cfg) == "prepared"
    inv = cfg.inventory
    assert inv is not None
    root = pa.child_directory(inv.managed_runtime_resources_directory, "example")
    with pytest.raises(pa.UnknownOutcome, match="profile mismatch"):
        pa._plan(root / "plan.json", "example", inv, standby_database=True)
    assert not (root / "plan.json").exists()
    plan = pa._plan(
        root / "plan.json", "example", inv, standby_database=True, fresh_attribution=OPTIONS
    )
    lane = pa.Lane(plan, root)
    assert plan.standby_database is True
    dsn, entries, _ = local._standby_resources(inv, lane, lambda: None)
    assert len(entries) == len({e["token"] for e in entries.values()}) == 6
    assert set(local._OWNERS) <= set(entries)
    assert local._standby_resources(inv, lane, lambda: None)[0] == dsn


@pytest.mark.postgres
@pytest.mark.nats
def test_fresh_storage_provision_issues_scoped_tokens_then_host_processes_both_events(
    tmp_path, postgres_server, nats_server, monkeypatch
):
    opts = conninfo_to_dict(postgres_server)
    opts.pop("connect_timeout")
    inv = config(tmp_path, dsn=make_conninfo("", **{k: str(v) for k, v in opts.items()})).inventory
    assert inv is not None
    root = pa.child_directory(inv.managed_runtime_resources_directory, "example")
    claim = secrets.token_hex(12)
    directory = SimpleNamespace(runtime_status=lambda subject: ("active", "ready"))
    host = cast(runtime.Runtime, SimpleNamespace(config=SimpleNamespace(fresh_attribution=OPTIONS)))
    ctx = {}

    def build(url):
        lane = pa.Lane(
            pa.Plan(
                subject="example",
                claim=claim,
                fingerprint=inv.fingerprint(),
                binding_token=secrets.token_urlsafe(32),
                pg_password=secrets.token_urlsafe(32),
                nats_token=nats_server.token,
                nats_port=int(nats_server.url.rsplit(":", 1)[1]),
                storage_port=int(url.rsplit(":", 1)[1]),
                gateway_port=9899,
                fresh_attribution=OPTIONS,
            ),
            root,
        )
        pa.write_document(root / "plan.json", lane.plan.model_dump(mode="json"))
        check = lambda: None  # noqa: E731
        dsn = local._database(inv, lane, check)
        entries = local._identities(dsn, lane, check)
        relay = local.relay_config(lane)
        service = StorageService(dsn, relay_config=relay)
        ctx.update(lane=lane, entries=entries, dsn=dsn, relay=relay, service=service)
        return create_app(service)

    with loopback(app_for_origin=build):
        lane, entries, dsn, relay, service = (
            ctx[k] for k in ("lane", "entries", "dsn", "relay", "service")
        )
        asyncio.run(local._stream(relay, may_create=True))
        backend = local.LocalLaneBackend(inv)
        # This integration isolates the new path; no model gateway or systemd service is started.
        monkeypatch.setattr(backend, "_verify_http", lambda *args: None)
        backend._verify(lane, entries, lambda: None, service_pid=None)
        local._check_attribution_consumers(dsn, lane, entries, lambda: None)
        producer = service.client(entries["recording"]["token"])
        voice = make_sequential(
            "voiceprint",
            {"embedding": {"values": [1.0, 0.0], "shape": [2]}, "model_version": "synthetic/v1"},
            start="2026-11-05T09:00:00Z",
        )
        point = make_sequential(
            "gps_point", {"latitude": 0.0, "longitude": 0.0}, start="2026-11-05T09:00:01Z"
        )
        producer.write(
            [AppendRaw(voice), AppendRaw(point)], Context.system(), request_id=new_id()
        ).check()
        asyncio.run(run_relay(RelayStore(dsn, relay), once=True))

        def run():
            return runtime.Runtime._attribution_pass(
                host, runtime.Report("done"), {"example": lane}, directory, Event()
            )

        assert run().modules == {"example": {owner: {"tick": "tick"} for owner in local._OWNERS}}
        reader = service.client(entries["api_user"]["token"])
        for dt, owner, subject in [
            ("person_attribution", "recording_attribution", voice.id),
            ("place_attribution", "location_attribution", point.id),
        ]:
            rows = reader.query(Query(dt)).items
            assert [(row.writer, row.payload["subject_id"]) for row in rows] == [(owner, subject)]
        local._check_attribution_consumers(dsn, lane, entries, lambda: None)
        # Losing one private binding must neither use the old writer nor invent a new credential.
        receipt = root / "identities" / "recording_attribution.json"
        assert receipt.resolve() == root.resolve() / "identities" / "recording_attribution.json"
        receipt.unlink()
        result = run()
        assert result.status == "degraded" and not receipt.exists()
        assert result.modules["example"] == {
            "recording_attribution": {"tick": "unavailable"},
            "location_attribution": {"tick": "tick"},
        }
