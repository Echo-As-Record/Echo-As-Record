"""Opt-in registration and least-privilege reads against isolated PostgreSQL."""

import pytest
from ear_contracts import DEFAULT_REGISTRY
from ear_contracts.optional_sources import CHAT_TYPES, chat_source_registry
from ear_storage import AuthOperator, StorageService, bootstrap, migrate
from ear_storage.health import HealthProbe
from ear_storage_client import AppendRaw, Context, PermissionDenied, Query
from ear_storage_client.testing import make_sequential

from .test_relay import env as env

pytestmark = pytest.mark.postgres


def test_optional_registry_retains_default_health_and_requires_explicit_acl(pg_dsn):
    migrate(pg_dsn)
    bootstrap(pg_dsn)
    assert not set(CHAT_TYPES) & DEFAULT_REGISTRY.data_types.keys()
    assert HealthProbe(pg_dsn).ready()
    op, service = AuthOperator(pg_dsn), StorageService(pg_dsn)
    preexisting = op.issue_principal("extraction", read_types=("transcript_segment",))
    bootstrap(pg_dsn, chat_source_registry())
    bootstrap(pg_dsn, chat_source_registry())
    bootstrap(pg_dsn)
    assert HealthProbe(pg_dsn).ready()
    importer = op.issue_principal("adapter", read_types=CHAT_TYPES)
    channel = service.client(importer.token)
    record = make_sequential(
        "chat_message",
        {"text": "fixture", "conversation_id": "c", "message_id": "m", "role": "user"},
        start="2026-11-22T01:00:00Z",
    )
    channel.write([AppendRaw(record)], Context.system()).check()
    existing = service.client(preexisting.token)
    with pytest.raises(PermissionDenied):
        existing.query(Query("chat_message"))
    authorized = service.client(op.issue_principal("extraction", read_types=CHAT_TYPES).token)
    assert [r.id for r in authorized.query(Query("chat_message")).items] == [record.id]
    with pytest.raises(PermissionDenied):
        authorized.write([AppendRaw(record)], Context.system()).check()


@pytest.mark.nats
def test_archived_chat_emits_metadata_only_over_real_http_and_jetstream(env):
    import asyncio

    from ear_storage.relay import RelayStore, run_relay
    from ear_storage_client.remote import RemoteStorageClient

    from .test_http_postgres import live_server
    from .test_relay import reader

    dsn, _, broker = env
    bootstrap(dsn, chat_source_registry())
    principal = AuthOperator(dsn).issue_principal("adapter", read_types=CHAT_TYPES)
    stamp = "2026-11-22T14:00:00Z"
    records = [
        make_sequential(
            kind,
            {
                "conversation_id": "c",
                "message_id": "m",
                "file_id": "f",
                "role": "user",
                "text": "test-private-body",
            },
            start=stamp,
        )
        for kind in ("chat_message", "chat_attachment")
    ]
    with (
        live_server(StorageService(dsn)) as address,
        RemoteStorageClient(principal.token, address) as storage,
    ):
        storage.write([AppendRaw(item) for item in records], Context.system()).check()

    async def published():
        assert (await run_relay(RelayStore(dsn, broker), once=True)).delivered == 2
        async with reader(broker) as js:
            for seq in (1, 2):
                event = await js.get_msg(broker.stream, seq=seq)
                assert event.data is not None and b"test-private-body" not in event.data
                assert event.subject in {
                    broker.prefix + ".data_changed.chat_attachment.adapter",
                    broker.prefix + ".data_changed.chat_message.adapter",
                }

    asyncio.run(published())
