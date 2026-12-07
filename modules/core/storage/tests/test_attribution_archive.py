"""Two disposable databases and an actual isolated JetStream; no operator data."""

from __future__ import annotations

import asyncio
import json
from contextlib import ExitStack

import pytest
from ear_attribution.matching import MatchConfig
from ear_attribution.service import AttributionService
from ear_attribution.transactions import CommitJournal
from ear_contracts import Cause, SemanticRecord, new_id
from ear_recording_attribution.matching import MatchConfig as VoiceConfig
from ear_recording_attribution.service import AttributionService as VoiceService
from ear_storage import migrate
from ear_storage.attribution_archive import ArchiveRefused, import_frozen_archive
from ear_storage.core_deployment import bootstrap_core, init_core_identities
from ear_storage.http import create_app
from ear_storage.relay import RelayConfig, RelayStore, run_relay
from ear_storage.service import StorageService
from ear_storage_client import AppendRaw, Context, PublishReevaluation, Query
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.testing import make_raw, make_sequential
from ear_storage_client.worker_transactions import CommitJournal as VoiceJournal

from .conftest import isolated_database
from .test_api_gateway_integration import loopback

pytestmark = [pytest.mark.postgres, pytest.mark.nats]


@pytest.fixture
def second_db(postgres_server):
    yield from isolated_database(postgres_server)


def test_offline_archive_preserves_identity_protection_and_atomic_fences(
    pg_dsn, second_db, nats_server, tmp_path
):
    bundle = {}
    for dsn, mode in [(pg_dsn, False), (second_db, True)]:
        migrate(dsn)
        assert bootstrap_core(dsn, split=mode)
        dest = tmp_path / str(mode) / "bundle.json"
        assert init_core_identities(dsn, dest, split=mode)
        bundle[mode] = json.loads(dest.read_text())["credentials"]
    token = bundle[False]["attribution"]["token"]

    consent = {}

    def transfer(action):
        return import_frozen_archive(
            pg_dsn,
            second_db,
            retired_token=token,
            journal_directory=tmp_path / "old-journal",
            journal_namespace="test",
            action=action,
            **consent,
        )

    key = new_id().replace("-", "")
    cfg = RelayConfig(
        servers=(nats_server.url,),
        token=nats_server.token,
        stream="EAR_ARCHIVE_" + key,
        prefix="archive_" + key,
        max_bytes=1024 * 1024,
        max_msgs=1000,
    )
    # Only normal authorized storage calls create the source records and the
    # protection. A real relay must settle the outbox; no fabricated markers.
    with ExitStack() as stack:
        url = stack.enter_context(loopback(create_app(StorageService(pg_dsn, relay_config=cfg))))

        def client(role):
            return stack.enter_context(RemoteStorageClient(bundle[False][role]["token"], url))

        adapter = client("adapter")
        api = client("api_user")
        owner = client("attribution")
        journal = CommitJournal(tmp_path / "old-journal", namespace="test")
        stack.callback(journal.close)
        service = AttributionService.business(owner, config=MatchConfig(0.9, 100), journal=journal)
        raw = make_sequential(
            "voiceprint",
            {"embedding": {"values": [1.0, 0.0], "shape": [2]}, "model_version": "synthetic"},
            start="2026-11-05T00:00:00Z",
        )
        event = adapter.write([AppendRaw(raw)], Context.system()).check().events[0]
        with pytest.raises(BlockingIOError):
            transfer("freeze")
        service.handle(event)
        row = owner.query(Query("attribution")).items[0]
        fb = make_raw(
            "feedback",
            {
                "module": "attribution",
                "command": {
                    "kind": "confirm_attribution",
                    "subject_id": raw.id,
                    "target_id": row.payload["target_id"],
                },
            },
            start="2026-11-05T00:00:00Z",
        )
        event = api.write([AppendRaw(fb)], Context.system()).check().events[0]
        service.handle(event)
        sealed = owner.get(row.id)
        assert isinstance(sealed, SemanticRecord) and sealed.payload["user_protected"] is True
        target = owner.get(sealed.payload["target_id"])
        assert isinstance(target, SemanticRecord)
        request = (
            client("dependency")
            .write(
                [
                    PublishReevaluation(
                        "attribution",
                        row.id,
                        Cause(
                            data_type="person",
                            data_id=target.id,
                            old_version=None,
                            new_version=target.version,
                        ),
                        "synthetic rejudge",
                    )
                ],
                Context.system().deeper(),
            )
            .check()
            .events[0]
        )
        pending = asyncio.run(run_relay(RelayStore(pg_dsn, cfg), once=True))
        assert pending.status == "idle"
        journal.close()
        with pytest.raises(ArchiveRefused):
            transfer("check")
        # Finish under the original authority before attempting the transition.
        journal = CommitJournal(tmp_path / "old-journal", namespace="test")
        stack.callback(journal.close)
        service = AttributionService.business(owner, config=MatchConfig(0.9, 100), journal=journal)
        service.handle(request)
        delivery = asyncio.run(run_relay(RelayStore(pg_dsn, cfg), once=True))
        assert delivery.status == "idle"
    with pytest.raises(ArchiveRefused):
        transfer("apply")
    rehearsal = transfer("check")
    assert rehearsal["objects"] >= 5
    with pytest.raises(ArchiveRefused):
        transfer("freeze")
    consent.update(
        confirm_source=rehearsal["target_binding"],
        confirm_target=rehearsal["source_binding"],
        backup_verified=True,
    )
    with pytest.raises(ArchiveRefused):
        transfer("freeze")
    consent.update(
        confirm_source=rehearsal["source_binding"], confirm_target=rehearsal["target_binding"]
    )
    assert transfer("freeze")["target_commit"] == rehearsal["target_commit"]
    assert transfer("apply")["target_commit"] == rehearsal["target_commit"]
    with pytest.raises(ArchiveRefused):
        transfer("apply")
    with ExitStack() as stack:
        url = stack.enter_context(loopback(create_app(StorageService(second_db))))
        new = stack.enter_context(
            RemoteStorageClient(bundle[True]["recording_attribution"]["token"], url)
        )
        saved = new.get(row.id)
        assert isinstance(saved, SemanticRecord) and saved.data_type == "person_attribution"
        assert (saved.version, saved.payload) == (sealed.version, sealed.payload)
        # Old history is addressable in the new projection at the same version.
        old = new.get_version(row.id, 1)
        assert isinstance(old, SemanticRecord) and old.payload["user_protected"] is False
        journal = VoiceJournal(tmp_path / "new-journal", namespace="new")
        stack.callback(journal.close)
        voice = VoiceService.business(new, config=VoiceConfig(0.9), journal=journal)
        ref = make_sequential("voiceprint", raw.payload, start="2026-11-05T00:01:00Z")
        adapter = stack.enter_context(RemoteStorageClient(bundle[True]["adapter"]["token"], url))
        voice.handle(adapter.write([AppendRaw(ref)], Context.system()).check().events[0])
        matched = new.query(Query("person_attribution", where={"subject_id": ref.id})).items[0]
        assert matched.payload["target_id"] == sealed.payload["target_id"]


def test_split_managed_ticks_register_before_intake_and_consume_once(pg_dsn, nats_server, tmp_path):
    from threading import Event

    from tools.mvp_worker import Settings, run_attribution_tick

    migrate(pg_dsn)
    bootstrap_core(pg_dsn, split=True)
    dest = tmp_path / "split" / "bundle.json"
    init_core_identities(pg_dsn, dest, split=True)
    creds = json.loads(dest.read_text())["credentials"]
    key = new_id().replace("-", "")
    cfg = RelayConfig(
        servers=(nats_server.url,),
        token=nats_server.token,
        stream="EAR_TICK_" + key,
        prefix="tick_" + key,
        max_bytes=1024 * 1024,
        max_msgs=1000,
    )
    stop = Event()
    with (
        loopback(create_app(StorageService(pg_dsn, relay_config=cfg))) as url,
        ExitStack() as stack,
    ):
        settings = {}
        for module, opts in [
            ("recording_attribution", {"cosine_threshold": 0.9}),
            ("location_attribution", {"gps_threshold_m": 100.0}),
        ]:
            state = tmp_path / module
            state.mkdir(mode=0o700)
            config = Settings.model_validate(
                dict(
                    module=module,
                    consumer=module,
                    storage_url=url,
                    storage_token=creds[module]["token"],
                    state_dir=str(state),
                    journal_namespace="synthetic",
                    **opts,
                )
            )
            settings[module] = config
            assert run_attribution_tick(config, stop, admit=lambda: False) is False
            assert not (state / "runtime.lock").exists()
            assert run_attribution_tick(config, stop, admit=lambda: True) is True
        adapter = stack.enter_context(RemoteStorageClient(creds["adapter"]["token"], url))
        ui = stack.enter_context(RemoteStorageClient(creds["api_user"]["token"], url))
        for i, kind, payload in [
            (
                0,
                "voiceprint",
                {"embedding": {"values": [1.0, 0.0], "shape": [2]}, "model_version": "synthetic"},
            ),
            (
                1,
                "voiceprint",
                {"embedding": {"values": [1.0, 0.0], "shape": [2]}, "model_version": "synthetic"},
            ),
            (2, "gps_point", {"latitude": 1.0, "longitude": 2.0}),
        ]:
            adapter.write(
                [AppendRaw(make_sequential(kind, payload, start=f"2026-11-05T00:0{i}:00Z"))],
                Context.system(),
            ).check()
        assert asyncio.run(run_relay(RelayStore(pg_dsn, cfg), once=True)).delivered == 3
        assert run_attribution_tick(settings["location_attribution"], stop, admit=lambda: True)
        assert (
            ui.count(Query("place_attribution")) == 1 and ui.count(Query("person_attribution")) == 0
        )
        for n in (1, 2):
            assert run_attribution_tick(settings["recording_attribution"], stop, admit=lambda: True)
            assert ui.count(Query("person_attribution")) == n
