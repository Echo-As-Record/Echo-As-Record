"""Real per-account event stacks, bound explicitly by the test (not account routing).

Both accounts use the same consumer, stream and subject names. The brokers are
separate because RelayConfig accepts a server-wide token, not scoped NATS users.
Only disposable loopback fixtures and synthetic data are used.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import socket
import subprocess
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import ExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass

import psycopg
import pytest
from ear_contracts import DEFAULT_REGISTRY, DataChanged, DataTypeSpec, Event, new_id
from ear_storage import PostgresStorage, bootstrap, migrate
from ear_storage.auth import AuthOperator, IssuedPrincipal
from ear_storage.relay import RelayConfig, RelayStore, run_relay
from ear_storage.service import StorageService
from ear_storage_client import Context, Create, MarkProcessed, PutSystemRecord, Update
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.remote_errors import AuthenticationError
from nats.aio.client import Client as NatsClient
from nats.errors import Error as NatsError
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from .conftest import TestDsn, docker
from .test_http_postgres import live_server

pytestmark = [pytest.mark.postgres, pytest.mark.nats]
CONSUMER = "recording_attribution"
RESULT_TYPE = "account_event_result"
SYSTEM = Context.system()


@contextmanager
def _database(admin_dsn: str) -> Iterator[TestDsn]:
    name = "ear_account_it_" + uuid.uuid4().hex
    role = name + "_owner"
    db, owner = sql.Identifier(name), sql.Identifier(role)
    password = secrets.token_urlsafe(32)
    with psycopg.connect(admin_dsn, autocommit=True) as admin, ExitStack() as cleanup:
        admin.execute(
            sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}").format(
                owner, sql.Literal(password)
            )
        )
        cleanup.callback(admin.execute, sql.SQL("DROP ROLE {}").format(owner))
        admin.execute(
            sql.SQL("CREATE DATABASE {} OWNER {} ALLOW_CONNECTIONS false").format(db, owner)
        )
        cleanup.callback(admin.execute, sql.SQL("DROP DATABASE {} WITH (FORCE)").format(db))
        admin.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(db))
        admin.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS true").format(db))
        yield TestDsn(make_conninfo(admin_dsn, dbname=name, user=role, password=password))


@contextmanager
def _broker() -> Iterator[RelayConfig]:
    label = uuid.uuid4().hex
    name = "ear-account-nats-it-" + label
    token = secrets.token_urlsafe(32)
    try:
        docker(
            "run",
            "--detach",
            "--rm",
            "--pull=never",
            "--name",
            name,
            "--label",
            "ear-account-nats-it=" + label,
            "--memory",
            "128m",
            "--cpus",
            "1",
            "--tmpfs",
            "/data:rw,noexec,nosuid,size=64m",
            "-p",
            "127.0.0.1::4222",
            "--entrypoint",
            "sh",
            "nats:2.11-alpine",
            "-c",
            "while [ ! -f /data/server.conf ]; do sleep 0.1; done; "
            "exec nats-server -c /data/server.conf",
        )
        # Send the disposable token on stdin, never through argv or logs.
        configured = subprocess.run(
            [
                "docker",
                "exec",
                "-i",
                name,
                "sh",
                "-c",
                "cat > /data/server.tmp && mv /data/server.tmp /data/server.conf",
            ],
            input=f'port: 4222\nauthorization {{ token: "{token}" }}\n'
            'jetstream { store_dir: "/data/js", max_file_store: 48MB, max_memory_store: 8MB }\n',
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        if configured.returncode:
            raise RuntimeError("isolated account NATS configuration failed")
        port = int(docker("port", name, "4222/tcp").rsplit(":", 1)[1])
        for _ in range(100):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            raise RuntimeError("isolated account NATS did not become ready")
        yield RelayConfig(
            servers=(f"nats://127.0.0.1:{port}",),
            token=token,
            stream="EAR_ACCOUNT_IT",
            prefix="ear.account_it",
            timeout=2,
            max_bytes=1024 * 1024,
            max_msgs=1000,
        )
    finally:
        probe = subprocess.run(
            [
                "docker",
                "inspect",
                "--format",
                '{{index .Config.Labels "ear-account-nats-it"}}',
                name,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        if probe.returncode == 0:
            if probe.stdout.strip() != label:
                raise RuntimeError("refusing unrelated NATS container cleanup")
            docker("rm", "--force", name)


@dataclass(frozen=True)
class AccountScope:
    dsn: TestDsn
    broker: RelayConfig
    store: PostgresStorage
    relay: RelayStore
    principal: IssuedPrincipal
    url: str
    client: RemoteStorageClient


@pytest.fixture
def account_scopes(request: pytest.FixtureRequest) -> Iterator[tuple[AccountScope, AccountScope]]:
    if os.environ.get("EAR_RUN_NATS_TESTS") != "1":
        pytest.skip("requires EAR_RUN_NATS_TESTS=1 (isolated Docker)")
    if os.environ.get("EAR_RUN_POSTGRES_TESTS") != "1":
        pytest.fail("NATS tests require EAR_RUN_POSTGRES_TESTS=1")
    if os.environ.get("EAR_NATS_TEST_DSN"):
        pytest.fail("external NATS is forbidden; use the isolated fixture")
    admin_dsn = request.getfixturevalue("postgres_server")
    registry = DEFAULT_REGISTRY.extend(DataTypeSpec(RESULT_TYPE, "system_record", CONSUMER))
    with ExitStack() as stack:

        def make_scope() -> AccountScope:
            dsn = stack.enter_context(_database(admin_dsn))
            cfg = stack.enter_context(_broker())
            migrate(dsn)
            bootstrap(dsn, registry)
            operator = AuthOperator(dsn)
            principal = operator.issue_principal(
                CONSUMER, read_types=["person", RESULT_TYPE], subscribe_types=["person"]
            )
            operator.reserve_consumer_identity(CONSUMER, principal.principal_id)
            url = stack.enter_context(live_server(StorageService(dsn, relay_config=cfg)))
            client = stack.enter_context(RemoteStorageClient(principal.token, url, module=CONSUMER))
            return AccountScope(
                dsn, cfg, PostgresStorage(dsn), RelayStore(dsn, cfg), principal, url, client
            )

        yield make_scope(), make_scope()


@asynccontextmanager
async def _connect(broker: RelayConfig, *, token: str | None) -> AsyncIterator[NatsClient]:
    nc = NatsClient()

    async def quiet(_error: Exception) -> None:
        pass

    try:
        await nc.connect(
            servers=list(broker.servers),
            token=token,
            connect_timeout=2,
            allow_reconnect=False,
            error_cb=quiet,
        )
        yield nc
    finally:
        await nc.close()


def _assert_cross_credentials_denied(
    source: AccountScope, target: AccountScope, person_id: str
) -> None:
    # Keep source role/password but select the target DB on the same daemon. An
    # explicit CONNECT denial is stronger than a generic connection failure.
    wrong_db = TestDsn(make_conninfo(source.dsn, dbname=conninfo_to_dict(target.dsn)["dbname"]))
    with (
        pytest.raises(psycopg.OperationalError, match="permission denied for database"),
        psycopg.connect(wrong_db),
    ):
        pytest.fail("a runtime role connected to the other account's database")

    with RemoteStorageClient(source.principal.token, target.url) as foreign:
        with pytest.raises(AuthenticationError):
            foreign.get(person_id)
        with pytest.raises(AuthenticationError):
            foreign.subscribe(CONSUMER, lambda _: None, event_types=["data_changed"])

    async def connect_foreign() -> None:
        # Must be a server auth rejection, not simply a missing stream or a timeout.
        with pytest.raises(NatsError, match="Authorization Violation"):
            async with _connect(target.broker, token=source.broker.token):
                pytest.fail("a runtime token connected to the other account's broker")

    asyncio.run(connect_foreign())


def _handler(
    client: RemoteStorageClient, result_id: str, seen: list[Event]
) -> Callable[[Event], None]:
    def handle(event: Event) -> None:
        assert isinstance(event, DataChanged)
        person = client.get(event.data_id)
        assert person is not None and person.version == event.new_version
        previous = client.get_system_record(result_id)
        client.write(
            [
                PutSystemRecord(
                    RESULT_TYPE,
                    result_id,
                    {"name": person.payload["name"], "event": event.event_id},
                    expected_revision=previous.revision if previous else None,
                ),
                MarkProcessed(CONSUMER, event.event_id),
            ],
            SYSTEM,
        ).check()
        seen.append(event)

    return handle


def _assert_output(
    scope: AccountScope, result_id: str, name: str, event: Event, revision: int
) -> None:
    result = scope.client.get_system_record(result_id)
    assert result is not None
    assert (result.writer, result.revision, result.payload) == (
        CONSUMER,
        revision,
        {"name": name, "event": event.event_id},
    )
    assert scope.client.is_processed(CONSUMER, event.event_id)


async def _assert_broker(scope: AccountScope, *expected: Event) -> None:
    async with _connect(scope.broker, token=scope.broker.token) as nc:
        js = nc.jetstream(timeout=2)
        stream = scope.broker.stream
        info = await js.stream_info(stream)
        assert (info.state.messages, info.state.last_seq) == (len(expected), len(expected))
        for seq, event in enumerate(expected, 1):
            message = await js.get_msg(stream, seq=seq)
            assert (
                message.subject
                == f"{scope.broker.prefix}.data_changed.person.recording_attribution"
            )
            assert message.data is not None
            assert json.loads(message.data) == event.model_dump(mode="json")
        (consumer,) = await js.consumers_info(stream)
        assert consumer.ack_floor is not None
        assert consumer.ack_floor.stream_seq == len(expected)
        assert consumer.num_ack_pending == 0


def test_account_event_isolation(account_scopes: tuple[AccountScope, AccountScope]) -> None:
    a, b = account_scopes
    person_id, result_id, request_id = new_id(), new_id(), new_id()
    seen_a: list[Event] = []
    seen_b: list[Event] = []
    for scope, seen in ((a, seen_a), (b, seen_b)):
        scope.client.subscribe(
            CONSUMER, _handler(scope.client, result_id, seen), event_types=["data_changed"]
        )
        assert scope.store.commit_seq == 0
        assert scope.store.outbox() == ()

    # Both writes reuse exactly the same record and request IDs with different payloads.
    (created_a,) = (
        a.client.write(
            [Create("person", person_id, {"name": "synthetic A"})], SYSTEM, request_id=request_id
        )
        .check()
        .events
    )
    (created_b,) = (
        b.client.write(
            [Create("person", person_id, {"name": "synthetic B"})], SYSTEM, request_id=request_id
        )
        .check()
        .events
    )
    assert a.store.outbox() == ((1, (created_a,)),)
    assert b.store.outbox() == ((1, (created_b,)),)

    assert asyncio.run(run_relay(a.relay, once=True)).delivered == 1
    assert b.relay.health()["pending"] == 1
    # B has a committed write but nothing on its broker yet, despite identical subject names.
    assert b.client.run_until_idle() == 0
    assert b.client.get_system_record(result_id) is None
    assert a.client.run_until_idle() == 1
    _assert_output(a, result_id, "synthetic A", created_a, 1)
    assert not b.client.is_processed(CONSUMER, created_a.event_id)

    (updated_a,) = (
        a.client.write([Update("person", person_id, 1, {"name": "synthetic A updated"})], SYSTEM)
        .check()
        .events
    )
    assert asyncio.run(run_relay(b.relay, once=True)).delivered == 1
    assert b.client.run_until_idle() == 1
    _assert_output(b, result_id, "synthetic B", created_b, 1)
    assert a.client.run_until_idle() == 0  # A's update has not been relayed.
    _assert_output(a, result_id, "synthetic A", created_a, 1)
    assert not a.client.is_processed(CONSUMER, created_b.event_id)

    assert asyncio.run(run_relay(a.relay, once=True)).delivered == 1
    assert a.client.run_until_idle() == 1
    assert b.client.run_until_idle() == 0
    assert seen_a == [created_a, updated_a]
    assert seen_b == [created_b]
    _assert_output(a, result_id, "synthetic A updated", updated_a, 2)
    _assert_output(b, result_id, "synthetic B", created_b, 1)
    assert a.store.outbox(after=1) == ((3, (updated_a,)),)  # commit 2 was the handler write
    assert b.store.outbox(after=1) == ()
    assert (a.store.commit_seq, b.store.commit_seq) == (4, 2)
    asyncio.run(_assert_broker(a, created_a, updated_a))
    asyncio.run(_assert_broker(b, created_b))
    _assert_cross_credentials_denied(a, b, person_id)
    _assert_cross_credentials_denied(b, a, person_id)
