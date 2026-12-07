"""One-shot, additive provisioning for the standalone synthetic preview only.

Mount beside preview.py in the matching lane's Storage tool. Provision with
stdout redirected *inside* that tool to a new owner-only file (no pipes). Never
log the file. No migrations, record rewrites, existing grants, or broker setup.
Keep other deployment operators and workers off during provisioning. The
rule_selection registration is the durable one-shot guard; operator primitives
commit separately. After registration, uncertainty needs operator recovery,
not automatic reissue, even if the output file is empty.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import re
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import preview
import psycopg
from ear_contracts import DEFAULT_REGISTRY, Registry
from ear_storage.auth import AuthOperator, IssuedPrincipal, authenticate, token_digest
from ear_storage.core_deployment import IdentityPolicy, core_identity_policies, core_mvp_registry
from ear_storage.recording_publish import RecordingPublishPolicy
from ear_storage.relay import RelayConfig, RelayStore, run_relay
from ear_storage.repository import registry_from_db
from ear_storage.scheduler_access import strict_profile
from ear_storage.schema import bootstrap, check_schema, connection, writer
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

PROFILE = "preview-synthetic"
SELECTION = "rule_selection"
CONSUMERS = ("extraction.jobs", "extraction.completion")
LOCK = 0x4541525052464C57  # Per database; only serializes this provisioner.
CLUSTER_DATABASES = frozenset(
    {"ear_preview_a", "ear_preview_b", "postgres", "template0", "template1"}
)
FEEDBACK_READS = frozenset({"feedback", "extraction_run", "artifact"})  # Also used by demo bridge.
BROWSER_READS = FEEDBACK_READS | {
    "activity",
    "action_suggestion",
    "audio_ref",
    "transcript_segment",
    "local_speaker",
    "person_attribution",
    "place_attribution",
    "person",
    "place",
    "rule",
    SELECTION,
}


class Refused(Exception):
    """Messages are fixed public diagnostics, never exception details or input."""


def require(ok: bool, reason: str) -> None:
    if not ok:
        raise Refused(reason)


def target(lane: str) -> str:
    require(lane in {"a", "b"}, "invalid preview lane")
    # libpq otherwise honors ambient service, hostaddr, options, etc. for keys
    # not set by preview.dsn. This is a standalone operator process.
    for key in tuple(os.environ):
        if key.startswith("PG"):
            del os.environ[key]
    dsn = preview.dsn(lane)
    params = conninfo_to_dict(dsn)
    password = params.get("password")
    require(
        params.keys() == {"host", "dbname", "user", "password", "connect_timeout"}
        and params["host"] == "postgres"
        and params["dbname"] == f"ear_preview_{lane}"
        and params["user"] == f"ear_preview_{lane}_owner"
        and params["connect_timeout"] == "4"
        and isinstance(password, str)
        and re.fullmatch(r"[a-f0-9]{64}", password) is not None,
        "preview DSN mismatch",
    )
    return dsn


def verify_target(conn: psycopg.Connection, lane: str) -> None:
    db, owner = f"ear_preview_{lane}", f"ear_preview_{lane}_owner"
    databases = conn.execute(
        """SELECT datname, pg_get_userbyid(datdba),
                  has_database_privilege(current_user, oid, 'CONNECT'),
                  NOT EXISTS (SELECT 1 FROM aclexplode(datacl)
                              WHERE grantee=0 AND privilege_type='CONNECT')
             FROM pg_database"""
    ).fetchall()
    require(
        conn.execute("SELECT current_database(), current_user, session_user").fetchone()
        == (db, owner, owner)
        and {row[0] for row in databases} == CLUSTER_DATABASES
        and all(row[2:] == (row[0] == db, True) for row in databases)
        and all(
            (name, name + "_owner", name == db, True) in databases
            for name in ("ear_preview_a", "ear_preview_b")
        ),
        "preview database boundary mismatch",
    )
    require(
        conn.execute(
            """SELECT rolcanlogin, rolinherit, rolsuper, rolcreatedb, rolcreaterole,
                      rolreplication, rolbypassrls, EXISTS
                      (SELECT 1 FROM pg_auth_members WHERE member = pg_roles.oid)
                 FROM pg_roles WHERE rolname=current_user"""
        ).fetchone()
        == (True, False, False, False, False, False, False, False),
        "preview owner privileges mismatch",
    )
    check_schema(conn)


def profiles() -> tuple[Registry, Registry, dict[str, IdentityPolicy]]:
    core = core_mvp_registry()
    selection = core.get(SELECTION)
    # A populated default store already has the run/completion contracts. Copy
    # only the new selection spec, not the full profile with altered old types.
    require(
        all(
            DEFAULT_REGISTRY.is_core(name) and DEFAULT_REGISTRY.get(name) == core.get(name)
            for name in ("extraction_run", "extraction_completion")
        ),
        "run or completion contract drift",
    )
    delta = Registry({SELECTION: selection}, core_types=frozenset({SELECTION}))
    expected = DEFAULT_REGISTRY.extend_core(selection)
    extraction = core_identity_policies()["extraction"]
    require(extraction.consumers == CONSUMERS, "extraction consumer contract drift")
    return (
        delta,
        expected,
        {
            "extraction": extraction,
            "recording": IdentityPolicy("adapter", frozenset()),
            "gateway": IdentityPolicy("llm_gateway", frozenset({"feedback", "llm_call"})),
            "feedback": IdentityPolicy("api", FEEDBACK_READS),
            "browser": IdentityPolicy("api", BROWSER_READS),
        },
    )


def verify_registry(conn: psycopg.Connection, expected: Registry) -> None:
    require(registry_from_db(conn) == expected, "unexpected preview registry")
    require(strict_profile(expected) is None, "strict scheduler not supported in this upgrade")


def preflight(conn: psycopg.Connection, lane: str) -> None:
    verify_target(conn, lane)
    if conn.execute("SELECT 1 FROM storage.registry WHERE name=%s", (SELECTION,)).fetchone():
        raise Refused("already registered; refusing issuance; preserve receipt and database")
    verify_registry(conn, DEFAULT_REGISTRY)
    aid, nid = preview.fixture_ids(lane)
    require(
        set(conn.execute("SELECT id,module,data_type,current_seq FROM storage.identity LIMIT 3"))
        == {(aid, "extraction", "activity", 1), (nid, "extraction", "artifact", 1)},
        "expected only the original lane fixtures",
    )
    require(
        not conn.execute("SELECT 1 FROM storage.module_lifecycle LIMIT 1").fetchone(),
        "managed preview modules not supported",
    )
    # A seed extraction bearer exists on the baseline; do not modify it. No
    # competing adapter/gateway identities or extraction consumer state allowed.
    require(
        not conn.execute(
            "SELECT 1 FROM storage.principals WHERE module IN ('adapter','llm_gateway') LIMIT 1"
        ).fetchone(),
        "adapter or gateway identity already exists",
    )
    seed = conn.execute(
        "SELECT id,admin,active FROM storage.principals WHERE module='extraction' LIMIT 2"
    ).fetchall()
    require(len(seed) == 1 and seed[0][1:] == (False, True), "legacy seed identity mismatch")
    require(
        set(
            conn.execute(
                "SELECT data_type,can_subscribe FROM storage.type_grants WHERE principal_id=%s",
                (seed[0][0],),
            )
        )
        == {(name, False) for name in preview.TYPES},
        "legacy seed scope mismatch",
    )
    for table, column in (
        ("consumer_identities", "name"),
        ("consumers", "name"),
        ("processed", "consumer"),
    ):
        require(
            not conn.execute(
                sql.SQL("SELECT 1 FROM storage.{} WHERE {}=ANY(%s) LIMIT 1").format(
                    sql.Identifier(table), sql.Identifier(column)
                ),
                (list(CONSUMERS),),
            ).fetchone(),
            "extraction consumer already used",
        )


def verify_issued(
    conn: psycopg.Connection,
    policies: dict[str, IdentityPolicy],
    issued: dict[str, IssuedPrincipal],
) -> None:
    require(
        len({entry.principal_id for entry in issued.values()}) == len(policies),
        "issuance identity collision",
    )
    for name, policy in policies.items():
        entry = issued[name]
        principal = authenticate(conn, token_digest(entry.token))
        require(
            principal.id == entry.principal_id
            and principal.module == policy.module
            and not principal.admin
            and principal.read_types == policy.reads
            and principal.subscribe_types == policy.subscriptions
            and conn.execute(
                "SELECT admin,active,credential_epoch FROM storage.principals WHERE id=%s",
                (principal.id,),
            ).fetchone()
            == (False, True, 0)
            and set(
                conn.execute(
                    "SELECT name FROM storage.consumer_identities WHERE principal_id=%s",
                    (principal.id,),
                )
            )
            == {(consumer,) for consumer in policy.consumers},
            "issued scope or reservation mismatch",
        )


@contextmanager
def private_stdout(fd: int) -> Iterator[Callable[[], None]]:
    def check() -> None:
        info = os.fstat(fd)
        require(
            stat.S_ISREG(info.st_mode)
            and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_uid == os.geteuid()
            and info.st_nlink == 1
            and info.st_size == 0
            and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_WRONLY
            and os.lseek(fd, 0, os.SEEK_CUR) == 0,
            "redirect stdout to a new empty owned 0600 file; no pipe or terminal",
        )

    check()
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    check()
    os.fsync(fd)
    yield check
    # Lock remains held until the CLI exits and closes the caller's descriptor.


def provision(lane: str, dsn: str, fd: int) -> None:
    delta, expected, policies = profiles()
    with private_stdout(fd) as check_output, connection(dsn) as conn:
        verify_target(conn, lane)
        require(
            conn.execute("SELECT pg_try_advisory_lock(%s)", (LOCK,)).fetchone() == (True,),
            "another flow provisioner is active",
        )
        with writer(conn):
            preflight(conn, lane)
        # There is no PostgresStorage.register_type at the pinned revision.
        # Trusted schema.bootstrap adds only the specified type and its revision;
        # it cannot overwrite existing types, ACLs, fixtures or event publishers.
        bootstrap(dsn, delta)
        with writer(conn):
            verify_registry(conn, expected)
        operator = AuthOperator(dsn)
        issued = {}
        for name, policy in policies.items():
            entry = operator.issue_principal(
                policy.module, read_types=policy.reads, subscribe_types=policy.subscriptions
            )
            issued[name] = entry
            for consumer in policy.consumers:
                operator.reserve_consumer_identity(consumer, entry.principal_id)
        with writer(conn):
            verify_registry(conn, expected)
            verify_issued(conn, policies, issued)
        bundle = {
            "lane": lane,
            "storage_env": {
                "EAR_RECORDING_PUBLISH_PRINCIPAL_ID": issued["recording"].principal_id,
                "EAR_RECORDING_PUBLISH_PROFILE": PROFILE,
            },
            "worker": {
                f"{name}_token": issued[name].token
                for name in ("recording", "extraction", "gateway", "feedback")
            },
            "api_binding": {
                "storage_url": preview.storage_url(lane),
                "storage_token": issued["browser"].token,
            },
        }
        check_output()
        data = (json.dumps(bundle, separators=(",", ":")) + "\n").encode()
        while data:
            written = os.write(fd, data)
            require(written > 0, "private receipt write failed")
            data = data[written:]
        os.fsync(fd)


def runtime(lane: str, dsn: str, mode: str) -> None:
    # Parent sets explicit, distinct broker config per lane on private networks.
    relay = RelayConfig(
        **RelayConfig.capacity_from_env(os.environ),
        servers=tuple(os.environ["EAR_NATS_SERVERS"].split(",")),
        token=os.environ["EAR_NATS_TOKEN"],
        stream=os.environ["EAR_NATS_STREAM"],
        prefix=os.environ["EAR_NATS_PREFIX"],
    )
    _, expected, _ = profiles()
    recording = RecordingPublishPolicy.from_env(os.environ) if mode == "serve" else None
    with connection(dsn) as conn, writer(conn):
        verify_target(conn, lane)
        verify_registry(conn, expected)
        if recording is not None:
            require(recording.profile == PROFILE, "recording profile must be preview-synthetic")
            require(
                conn.execute(
                    "SELECT id,admin,active FROM storage.principals WHERE module='adapter'"
                ).fetchall()
                == [(recording.principal_id, False, True)]
                and not conn.execute(
                    "SELECT 1 FROM storage.type_grants WHERE principal_id=%s LIMIT 1",
                    (recording.principal_id,),
                ).fetchone(),
                "recording publisher scope mismatch",
            )
    if mode == "relay":
        asyncio.run(run_relay(RelayStore(dsn, relay)))
    else:
        import uvicorn
        from ear_storage.http import create_app_from_dsn

        uvicorn.run(
            create_app_from_dsn(dsn, relay_config=relay, recording_publish_policy=recording),
            host="0.0.0.0",
            port=8000,
            access_log=False,
            log_level="critical",  # Keep unexpected runtime tracebacks out of preview logs.
            timeout_keep_alive=5,
            timeout_graceful_shutdown=35,
            limit_concurrency=64,
        )


def main() -> None:
    require(
        len(sys.argv) == 2 and sys.argv[1] in {"provision", "serve", "relay"},
        "expected provision, serve, or relay",
    )
    mode, lane = sys.argv[1], os.environ.get("PREVIEW_ACCOUNT", "")
    dsn = target(lane)
    if mode == "provision":
        provision(lane, dsn, 1)
    else:
        runtime(lane, dsn, mode)


if __name__ == "__main__":
    try:
        main()
    except Refused as exc:
        sys.exit(f"flow provisioning refused: {exc}")
    except (Exception, KeyboardInterrupt):
        sys.exit("preview flow command failed; preserve state and receipt; inspect privately")
