"""Concrete loopback C32 backend: PostgreSQL, private JetStream, stock lane services."""

from __future__ import annotations

import asyncio
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
import psycopg
from ear_adapter.native_worker_cli import _settings
from ear_adapter.recording_intake import RecordingIntake
from ear_api.interaction_paths import _directory, require_private_settings_root
from ear_api.upstream import GatewayError
from ear_contracts import SemanticRecord, is_id, new_id
from ear_extraction.domain import Rule
from ear_extraction.orchestration import CONSUMER
from ear_storage import migrate
from ear_storage.auth import AuthOperator, authenticate, token_digest
from ear_storage.consumers import ConsumerPolicy, approved_filters
from ear_storage.core_deployment import IdentityPolicy, bootstrap_core, core_identity_policies
from ear_storage.relay import RelayConfig, validate_stream
from ear_storage.repository import registry_from_db
from ear_storage.schema import check_schema, connection
from ear_storage.service import StorageService
from ear_storage_client import Context, Create
from ear_storage_client.remote import RemoteStorageClient
from nats.aio.client import Client
from nats.js.api import AckPolicy, DeliverPolicy
from nats.js.errors import NotFoundError
from provision_accounts import (
    HostInventory,
    Lane,
    NatsDockerMode,
    PortableInventory,
    UnknownOutcome,
    VerifiedLane,
    _file,
    child_directory,
    read_document,
    write_document,
    write_fixed,
)
from provision_lane_socket import SocketSpec, require_socket_root
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

_LABEL = "ear.c32.claim"
_POLICIES = {k: core_identity_policies()[k] for k in ("api_user", "extraction", "llm_gateway")}
_POLICIES["recording"] = IdentityPolicy("adapter", frozenset())
_OWNERS = ("recording_attribution", "location_attribution")


def lane_policies(lane):
    if lane.plan.fresh_attribution is None:
        return _POLICIES
    selected = core_identity_policies()
    return {key: selected[key] for key in ("api_user", "extraction", "llm_gateway", *_OWNERS)} | {
        "recording": _POLICIES["recording"]
    }


def _stock_worker():
    # The restricted rootfs installs tools/mvp_worker.py in site-packages. A
    # direct host script instead runs from deploy/account-runtime in a trusted
    # release checkout. Never import the host scheduler to obtain this module.
    script_dir = Path(__file__).resolve().parent
    if script_dir.parts[-2:] == ("deploy", "account-runtime"):
        sys.path.insert(0, str(script_dir.parents[1]))
        try:
            from tools import mvp_worker
        finally:
            sys.path.pop(0)
    else:
        from tools import mvp_worker
    return mvp_worker


def attribution_config(lane, owner, token):
    mvp_worker = _stock_worker()

    options = lane.plan.fresh_attribution
    if options is None or owner not in _OWNERS:
        raise UnknownOutcome("no fresh attribution binding")
    field = "cosine_threshold" if owner == "recording_attribution" else "gps_threshold_m"
    return mvp_worker.Settings.model_validate(
        {
            "module": owner,
            "consumer": owner,
            "storage_token": token,
            "storage_url": lane.plan.storage_url,
            "state_dir": str(lane.root / (owner + "-state")),
            "journal_namespace": lane.plan.claim + ":" + owner,
            field: getattr(options, field),
        }
    )


def _attribution_files(lane, owner, entries, *, prepare):
    from ear_storage_client.worker_transactions import CommitJournal

    mvp_worker = _stock_worker()
    cfg = attribution_config(lane, owner, entries[owner]["token"])
    root = Path(cfg.state_dir)
    receipt = lane.root / (owner + "-state.json")
    saved = read_document(receipt)
    if prepare and saved is None:
        child_directory(lane.root, root.name)
        state = mvp_worker.State(cfg)
        try:
            namespace = json.dumps([cfg.journal_namespace, owner, owner, cfg.storage_url])
            journal = CommitJournal(root / "journal", namespace=namespace)
            journal.close()
        finally:
            state.close()
    require_private_settings_root(root)
    require_private_settings_root(root / "journal")
    expected = {
        "identity": entries[owner]["id"],
        "credential_digest": token_digest(entries[owner]["token"]),
        "binding": mvp_worker.state_binding(cfg),
        "inodes": {},
    }
    for name in ("identity.json", "runtime.lock", "journal/commits.sqlite3", "journal/worker.lock"):
        info = (root / name).lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or (name == "journal/commits.sqlite3" and info.st_size == 0)
        ):
            raise UnknownOutcome("invalid attribution state file")
        expected["inodes"][name] = [info.st_dev, info.st_ino]
    if read_document(root / "identity.json") != {"binding": expected["binding"]}:
        raise UnknownOutcome("attribution worker binding differs")
    if saved is None and prepare:
        write_document(receipt, expected)
    elif expected != saved:
        raise UnknownOutcome("attribution state receipt differs")
    return cfg


def verify_blank_attribution(lane, entries):
    from ear_storage_client.worker_transactions import CommitJournal

    for owner in _OWNERS:
        cfg = _attribution_files(lane, owner, entries, prepare=False)
        namespace = json.dumps([cfg.journal_namespace, owner, owner, cfg.storage_url])
        with CommitJournal.hold_drained(Path(cfg.state_dir) / "journal", namespace=namespace):
            pass


def _check_attribution_consumers(dsn, lane, entries, check):
    if lane.plan.fresh_attribution is None:
        return
    broker = relay_config(lane)
    events = ["data_changed", "reevaluation_requested"]
    for owner in _OWNERS:
        check()
        with connection(dsn) as conn:
            principal = authenticate(conn, token_digest(entries[owner]["token"]))
            row = conn.execute(
                "SELECT principal_id,module,generation,config_text,destination,ready,enabled "
                "FROM storage.consumers WHERE name=%s",
                (owner,),
            ).fetchone()
            filters = approved_filters(principal, registry_from_db(conn), events, broker.prefix)
        if (
            not row
            or row[:2] != (principal.id, owner)
            or row[4:] != (broker.destination, True, True)
            or not re.fullmatch(r"c_[a-f0-9]{48}", row[2])
        ):
            raise UnknownOutcome("attribution consumer differs")
        settings = json.loads(row[3])
        start = settings.get("start_seq")
        if (
            type(start) is not int
            or start < 1
            or settings.get("filters") != filters
            or settings.get("from_beginning") is not False
            or settings.get("event_types") != events
        ):
            raise UnknownOutcome("attribution consumer policy differs")
        asyncio.run(_stream(broker, may_create=False, consumer=(row[2], start, filters)))
        _attribution_files(lane, owner, entries, prepare=False)


def relay_config(lane: Lane) -> RelayConfig:
    return RelayConfig(
        servers=(f"nats://127.0.0.1:{lane.plan.nats_port}",),
        token=lane.plan.nats_token,
        timeout=3,
        max_bytes=48 << 20,
        max_msgs=100_000,
    )


def admin_dsn(inventory: HostInventory | PortableInventory) -> str:
    opts = conninfo_to_dict(inventory.postgres_admin_dsn.get_secret_value())
    port = opts.get("port")
    root = inventory.postgres_socket_root if isinstance(inventory, PortableInventory) else None
    expected_host = "127.0.0.1"
    if root is not None:
        require_private_settings_root(root)
        expected_host = str(root)
        alias = opts.get("host")
        if isinstance(alias, str) and re.fullmatch(r"/proc/self/fd/[0-9]+/run", alias):
            if Path(alias).resolve(strict=True) != root:
                raise ValueError("wrong pinned private database socket")
            expected_host = alias
        if (
            "," in expected_host
            or not str(root).isprintable()
            or any(k.startswith("PG") for k in os.environ)
        ):
            raise ValueError("private database socket needs one trusted path and clean environment")
    if (
        set(opts) != {"host", "port", "dbname", "user", "password"}
        or opts["host"] != expected_host
        or opts["dbname"] != "postgres"
        or not isinstance(port, str)
        or not re.fullmatch(r"[0-9]{1,5}", port)
        or not 1 <= int(port) <= 65535
        or not opts["password"]
    ):
        raise ValueError("a dedicated loopback postgres admin DSN is required")
    return make_conninfo(
        "",
        **opts,
        **({"hostaddr": "127.0.0.1"} if root is None else {}),
        sslmode="disable",
        gssencmode="disable",
        connect_timeout=3,
    )


def _database(
    inventory: HostInventory | PortableInventory,
    lane: Lane,
    check: Callable[[], None],
    *,
    resume: bool = False,
    create_only: bool = False,
) -> str:
    dsn = admin_dsn(inventory)
    plan = lane.plan
    standby = not create_only and plan.standby_database is True
    if standby:
        from standby_db import verify_seed

        verify_seed(lane)
    role, db = plan.name + "_owner", plan.name
    owner, database = sql.Identifier(role), sql.Identifier(db)
    dsn_file = lane.root / "database.json"
    receipt = read_document(dsn_file)
    # A database always has domain owners. Thresholds govern provisioning the
    # pumps, never the registry or the authority to adopt an old database.
    expected_receipt = {"database": db, "role": role, "profile": "mvp-core-split-v1"}
    if resume and receipt != expected_receipt:
        raise UnknownOutcome("database receipt missing or changed")
    with psycopg.connect(
        dsn,
        autocommit=True,
        options=(
            "-c lock_timeout=3000 -c statement_timeout=15000 -c search_path=pg_catalog"
            + (" -c default_transaction_read_only=on" if resume else "")
        ),
    ) as admin:
        # One-time host pin: a replacement local cluster is not an empty retry.
        cluster = admin.execute(
            "SELECT system_identifier::text FROM pg_control_system()"
        ).fetchone()
        if cluster is None:
            raise RuntimeError("database cluster unavailable")
        expected_cluster = {"system_identifier": cluster[0]}
        cluster_path = lane.root / "postgres-cluster.json"
        if resume:
            if read_document(cluster_path) != expected_cluster:
                raise UnknownOutcome("database cluster receipt missing or changed")
        else:
            write_document(cluster_path, expected_cluster)
        check()
        row = admin.execute(
            "SELECT shobj_description(oid, 'pg_authid'), rolcanlogin, rolinherit, "
            "rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, "
            "EXISTS (SELECT 1 FROM pg_auth_members WHERE member=pg_roles.oid) "
            "FROM pg_roles WHERE rolname=%s",
            (role,),
        ).fetchone()
        if create_only and (
            row is not None
            or receipt is not None
            or admin.execute("SELECT 1 FROM pg_database WHERE datname=%s", (db,)).fetchone()
        ):
            raise UnknownOutcome("standby database name is in use")
        if row is None:
            if receipt is not None:
                raise UnknownOutcome("database role disappeared")
            # Commit the claim with role creation. PostgreSQL receives a SCRAM
            # verifier rather than a plaintext password in DDL.
            verifier = admin.pgconn.encrypt_password(
                plan.pg_password.encode(), role.encode(), b"scram-sha-256"
            ).decode()
            with admin.transaction():
                admin.execute(
                    sql.SQL(
                        "CREATE ROLE {} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE "
                        "NOREPLICATION NOBYPASSRLS PASSWORD {}"
                    ).format(owner, sql.Literal(verifier))
                )
                admin.execute(
                    sql.SQL("COMMENT ON ROLE {} IS {}").format(owner, sql.Literal(plan.claim))
                )
        elif row != (plan.claim, True, False, False, False, False, False, False, False):
            raise UnknownOutcome("database role claim mismatch")
        check()

        def probe():
            return admin.execute(
                "SELECT pg_get_userbyid(datdba), datallowconn, NOT EXISTS "
                "(SELECT 1 FROM aclexplode(coalesce(datacl,acldefault('d', datdba))) "
                "WHERE grantee=0 AND privilege_type='CONNECT') "
                "FROM pg_database WHERE datname=%s",
                (db,),
            ).fetchone()

        row = probe()
        if create_only and row is not None:
            raise UnknownOutcome("standby database already exists")
        if row is None:
            if receipt is not None:
                raise UnknownOutcome("database disappeared")
            admin.execute(
                sql.SQL(
                    "CREATE DATABASE {} OWNER {} ALLOW_CONNECTIONS false TEMPLATE template0"
                ).format(database, owner)
            )
            row = probe()
        if row is None or row[0] != role or (receipt is not None and row != (role, True, True)):
            raise UnknownOutcome("database claim mismatch")
        if row[1:] != (True, True):
            if row[1]:
                raise UnknownOutcome("database was opened without a verified ACL")
            with admin.transaction():
                admin.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(database))
                admin.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS true").format(database))
        if probe() != (role, True, True):
            raise UnknownOutcome("database boundary mismatch")
        if standby and admin.execute(
            "SELECT EXISTS(SELECT 1 FROM pg_database d, "
            "LATERAL aclexplode(coalesce(d.datacl,acldefault('d',d.datdba))) a "
            "WHERE d.datname=%s AND a.grantee<>d.datdba) "
            "OR EXISTS(SELECT 1 FROM pg_auth_members WHERE roleid=%s::regrole)",
            (db, role),
        ).fetchone() != (False,):
            raise UnknownOutcome("standby database privileges changed")
    lane_dsn = make_conninfo(dsn, dbname=db, user=role, password=plan.pg_password)
    with connection(lane_dsn) as conn:
        if conn.execute("SELECT current_database(), current_user, session_user").fetchone() != (
            db,
            role,
            role,
        ):
            raise UnknownOutcome("runtime database identity mismatch")
        if receipt is not None:
            check_schema(conn)
    check()
    if receipt is None:
        migrate(lane_dsn)
        bootstrap_core(lane_dsn)
        write_document(dsn_file, expected_receipt)
    elif receipt != expected_receipt:
        raise UnknownOutcome("database receipt mismatch")
    return lane_dsn


def _identities(dsn: str, lane: Lane, check: Callable[[], None], *, resume: bool = False) -> dict:
    root = lane.root / "identities"
    if resume:
        require_private_settings_root(root)
    else:
        child_directory(lane.root, "identities")
    operator = AuthOperator(dsn)
    entries = {}
    for name, policy in lane_policies(lane).items():
        check()
        path = root / (name + ".json")
        intent = root / (name + ".intent.json")
        marker = {"version": 1, "claim": lane.plan.claim, "identity": name}
        entry = read_document(path)
        stored_marker = read_document(intent)
        if entry is None:
            if resume or stored_marker is not None:
                raise UnknownOutcome("identity issuance may have committed")
            with connection(dsn) as conn:
                if conn.execute(
                    "SELECT 1 FROM storage.principals WHERE module=%s", (policy.module,)
                ).fetchone():
                    raise UnknownOutcome("unclaimed Storage identity")
            write_document(intent, marker)
            try:
                issued = operator.issue_principal(
                    policy.module,
                    read_types=policy.reads,
                    subscribe_types=policy.subscriptions,
                )
                entry = {"id": issued.principal_id, "token": issued.token}
                write_document(path, entry)
            except Exception:
                raise UnknownOutcome("identity issuance may have committed") from None
        elif stored_marker != marker:
            raise UnknownOutcome("identity receipt mismatch")
        if (
            set(entry) != {"id", "token"}
            or not is_id(entry["id"])
            or not isinstance(entry["token"], str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", entry["token"])
        ):
            raise UnknownOutcome("invalid Storage identity receipt")
        with connection(dsn) as conn:
            principal = authenticate(conn, token_digest(entry["token"]))
            if (
                principal.id != entry["id"]
                or principal.module != policy.module
                or principal.admin
                or principal.read_types != policy.reads
                or principal.subscribe_types != policy.subscriptions
                or conn.execute(
                    "SELECT id FROM storage.principals WHERE module=%s", (policy.module,)
                ).fetchall()
                != [(principal.id,)]
            ):
                raise UnknownOutcome("identity grants mismatch")
            if resume:
                for consumer in policy.consumers:
                    if conn.execute(
                        "SELECT principal_id FROM storage.consumer_identities WHERE name=%s",
                        (consumer,),
                    ).fetchone() != (principal.id,):
                        raise UnknownOutcome("consumer identity receipt mismatch")
        if not resume:
            for consumer in policy.consumers:
                check()
                operator.reserve_consumer_identity(consumer, entry["id"])
        entries[name] = entry
    if len({entry["token"] for entry in entries.values()}) != len(entries):
        raise UnknownOutcome("duplicate runtime identity")
    return entries


_DEFAULT_NOTES_RULE = Rule(
    scope="Recorded activity",
    instruction=(
        "Write a concise Markdown note in the main language of the transcript. "
        "Use only the supplied transcript; distinguish stated decisions from open questions. "
        "Include explicitly stated follow-ups only as notes, and do not propose external actions."
    ),
)


def _notes_rule(dsn: str, lane: Lane, token: str, check: Callable[[], None]) -> str:
    # Persist one ID before the write. The authenticated Storage write uses it
    # as a replay key, so reconciliation never creates a second default rule.
    path = lane.root / "managed-notes-rule.json"
    receipt = read_document(path)
    if receipt is None:
        receipt = {"rule_id": new_id()}
        write_document(path, receipt)
    if set(receipt) != {"rule_id"} or not is_id(receipt["rule_id"]):
        raise UnknownOutcome("invalid managed notes rule receipt")
    rule_id = receipt["rule_id"]
    check()
    client = StorageService(dsn).client(token)
    payload = _DEFAULT_NOTES_RULE.model_dump(mode="json")
    client.write([Create("rule", rule_id, payload)], Context.system(), request_id=rule_id).check()
    rule = client.get(rule_id)
    if (
        not isinstance(rule, SemanticRecord)
        or rule.data_type != "rule"
        or rule.writer != "extraction"
        or rule.superseded
        or rule.payload != payload
    ):
        raise UnknownOutcome("managed notes rule mismatch")
    return rule_id


def verify_notes_rule(dsn: str, lane: Lane, entries: dict) -> None:
    receipt = read_document(lane.root / "managed-notes-rule.json")
    if receipt is None or set(receipt) != {"rule_id"} or not is_id(receipt["rule_id"]):
        raise UnknownOutcome("managed notes rule receipt missing or changed")
    rule = StorageService(dsn).client(entries["extraction"]["token"]).get(receipt["rule_id"])
    if (
        not isinstance(rule, SemanticRecord)
        or rule.data_type != "rule"
        or rule.writer != "extraction"
        or rule.superseded
        or rule.payload != _DEFAULT_NOTES_RULE.model_dump(mode="json")
    ):
        raise UnknownOutcome("managed notes rule mismatch")


def registered_consumer(dsn: str, lane: Lane, entries: dict) -> tuple[str, int, list[str]]:
    broker = relay_config(lane)
    with connection(dsn) as conn:
        principal = authenticate(conn, token_digest(entries["extraction"]["token"]))
        row = conn.execute(
            "SELECT principal_id,module,generation,config_text,destination,ready,enabled "
            "FROM storage.consumers WHERE name=%s",
            (CONSUMER,),
        ).fetchone()
        filters = approved_filters(
            principal,
            registry_from_db(conn),
            ["data_changed", "reevaluation_requested"],
            broker.prefix,
        )
    if (
        row is None
        or row[:2] != (principal.id, "extraction")
        or row[4:] != (broker.destination, True, True)
        or not re.fullmatch(r"c_[a-f0-9]{48}", row[2])
    ):
        raise UnknownOutcome("registered extraction consumer mismatch")
    config = json.loads(row[3])
    start = config.get("start_seq")
    if (
        type(start) is not int
        or start < 1
        or config.get("filters") != filters
        or config.get("from_beginning") is not False
        or config.get("event_types") != ["data_changed", "reevaluation_requested"]
    ):
        raise UnknownOutcome("registered extraction configuration mismatch")
    return row[2], start, filters


def _standby_resources(
    inventory: HostInventory, lane: Lane, check: Callable[[], None]
) -> tuple[str, dict, str]:
    """Verify the consumed reserve live; never repair or reissue missing grants."""
    dsn = _database(inventory, lane, check, resume=True)
    entries = _identities(dsn, lane, check, resume=True)
    receipt = read_document(lane.root / "managed-notes-rule.json")
    if receipt is None or set(receipt) != {"rule_id"} or not is_id(receipt["rule_id"]):
        raise UnknownOutcome("standby rule receipt differs")
    check()
    rule_id = receipt["rule_id"]
    rule = StorageService(dsn).client(entries["extraction"]["token"]).get(rule_id)
    if (
        not isinstance(rule, SemanticRecord)
        or rule.data_type != "rule"
        or rule.writer != "extraction"
        or rule.superseded
        or rule.payload != _DEFAULT_NOTES_RULE.model_dump(mode="json")
    ):
        raise UnknownOutcome("standby rule differs")
    with connection(dsn) as conn:
        if (
            conn.execute("SELECT id,module FROM storage.identity LIMIT 2").fetchall()
            != [(rule_id, "extraction")]
            or {row[0] for row in conn.execute("SELECT id FROM storage.principals LIMIT 16")}
            != {entry["id"] for entry in entries.values()}
            or set(
                conn.execute("SELECT name,principal_id FROM storage.consumer_identities LIMIT 16")
            )
            != {
                (name, entries[role]["id"])
                for role, policy in lane_policies(lane).items()
                for name in policy.consumers
            }
        ):
            raise UnknownOutcome("standby database is not exclusive or blank")
    check()
    return dsn, entries, rule_id


def _command(
    argv: list[str], *, timeout: float = 12, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv, capture_output=True, text=True, timeout=timeout, check=False, env=env
    )


_DOCKER_CLI = Path("/usr/bin/docker")
_SYSTEM_DOCKER_SOCKET = Path("/var/run/docker.sock")
_ROOTLESS_TEST_DAEMON_LABEL = "ear.c32.disposable=nats-only"


@dataclass(frozen=True)
class _DockerTarget:
    mode: NatsDockerMode
    socket: Path
    broker_user: str
    socket_identity: tuple[int, ...] | None = None
    client: Path | None = None
    client_identity: tuple[int, ...] | None = None
    fresh: bool = False  # Only the protected fresh mapped binding can select this posture.


def _system_docker() -> _DockerTarget:
    return _DockerTarget("system", _SYSTEM_DOCKER_SOCKET, f"{os.geteuid()}:{os.getegid()}")


def _octopus_paths(uid: int) -> tuple[Path, Path]:
    # Resolve $HOME from the host account, never from the process environment.
    if not uid:
        raise ValueError("Octopus Docker requires its non-root host account")
    home = Path(pwd.getpwuid(uid).pw_dir)
    if home == Path("/") or home.resolve(strict=True) != home:
        raise ValueError("invalid Octopus host home")
    return (
        home / ".local/state/ear-octopus-parallel/bin/docker",
        Path(f"/run/user/{uid}/docker.sock"),
    )


def _octopus_identity(path: Path, *, client: bool) -> tuple[int, ...]:
    uid, gid = os.geteuid(), os.getegid()
    # On Octopus .local/state is group-writable, but is below an owner-only
    # .local. Verify that barrier as well as the installation and runtime roots.
    private = (path.parent, path.parents[1], path.parents[3]) if client else (path.parent,)
    for parent in private:
        with _directory(parent, metadata_only=True) as fd:
            info = os.fstat(fd)
            if info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700:
                raise ValueError("untrusted Octopus Docker directory")
    # Validate all ancestors of that barrier, rejecting symlinks. Descendants
    # behind it are inaccessible to other users even if state has mode 0775.
    barrier = private[-1]
    with _directory(barrier, trusted_parents=True, metadata_only=True):
        pass
    if client:
        with _directory(path.parents[2], metadata_only=True) as fd:
            state = os.fstat(fd)
            if state.st_uid != uid or state.st_mode & 0o002:
                raise ValueError("untrusted Octopus Docker state directory")
    with _directory(path.parent, metadata_only=True) as fd:
        info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
    mode = stat.S_IMODE(info.st_mode)
    if (
        info.st_uid != uid
        or info.st_gid != gid
        or info.st_nlink != 1
        or (
            (not stat.S_ISREG(info.st_mode) or mode not in {0o700, 0o755})
            if client
            else (not stat.S_ISSOCK(info.st_mode) or mode not in {0o600, 0o660, 0o1660})
        )
    ):
        raise ValueError("untrusted Octopus Docker client or socket")
    return (info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode, info.st_ctime_ns)


def _check_octopus_target(target: _DockerTarget) -> None:
    try:
        identity = _octopus_identity
        if target.fresh:
            # Host supervisor only. Restricted mapped workers never resolve Docker.
            from fresh_docker_target import fresh_identity

            identity = fresh_identity
        if (
            target.client is None
            or identity(target.client, client=True) != target.client_identity
            or identity(target.socket, client=False) != target.socket_identity
        ):
            raise ValueError("identity mismatch")
    except (OSError, ValueError):
        raise RuntimeError("pinned Octopus Docker client or socket changed") from None


def _docker(*args: str, target: _DockerTarget | None = None) -> subprocess.CompletedProcess[str]:
    target = _system_docker() if target is None else target
    if target.mode == "octopus-rootless":
        _check_octopus_target(target)
    elif target.socket_identity is not None:
        current = target.socket.lstat()
        if (current.st_dev, current.st_ino) != target.socket_identity:
            raise RuntimeError("selected Docker socket changed")
    # /proc/self/fd cannot contain a Docker config.json. Neither a home config nor
    # an inherited environment, context, proxy, plugin path or PATH selects the endpoint.
    result = _command(
        [
            str(target.client or _DOCKER_CLI),
            "--config",
            "/proc/self/fd",
            "--host",
            f"unix://{target.socket}",
            *args,
        ],
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
    )
    if target.mode == "octopus-rootless":
        _check_octopus_target(target)
    return result


def _broker_target(mode: NatsDockerMode, *, fresh: dict | None = None) -> _DockerTarget:
    try:
        expected_name = "vm-octopus"
        if fresh is not None:
            from fresh_docker_target import canonical_path, capture_fresh_docker

            client, socket = (canonical_path(fresh[k]) for k in ("client", "socket"))
            expected_name = fresh["daemon_name"]
            if (
                mode != "octopus-rootless"
                or capture_fresh_docker(client, socket, expected_name) != fresh
            ):
                raise ValueError("fresh Docker binding mismatch")
            target = _DockerTarget(
                mode,
                socket,
                "0:0",
                tuple(fresh["socket_identity"]),
                client,
                tuple(fresh["client_identity"]),
                fresh=True,
            )
        elif mode == "octopus-rootless":
            client, socket = _octopus_paths(os.geteuid())
            target = _DockerTarget(
                mode,
                socket,
                "0:0",
                _octopus_identity(socket, client=False),
                client,
                _octopus_identity(client, client=True),
            )
        else:
            if mode == "system":
                target = _system_docker()
                socket_uid = 0
            elif mode == "rootless-nats-test" and (socket_uid := os.geteuid()) != 0:
                # Deliberately not the user's normal rootless socket or any production path.
                runtime = Path(f"/run/user/{socket_uid}")
                lab = runtime / "ear-c32-nats-test"
                require_private_settings_root(runtime)
                require_private_settings_root(lab)
                target = _DockerTarget(mode, lab / "docker.sock", "0:0")
            else:
                raise ValueError("invalid broker Docker mode or rootless host UID")
            executable = _DOCKER_CLI.lstat()
            if (
                _DOCKER_CLI.resolve(strict=True) != _DOCKER_CLI
                or not stat.S_ISREG(executable.st_mode)
                or executable.st_uid != 0
                or executable.st_mode & (stat.S_ISUID | stat.S_ISGID | 0o022)
                or not executable.st_mode & stat.S_IXUSR
            ):
                raise ValueError("untrusted Docker client")
            sock = target.socket.lstat()
            if not stat.S_ISSOCK(sock.st_mode) or sock.st_uid != socket_uid or sock.st_mode & 0o007:
                raise ValueError("untrusted Docker socket")
            target = _DockerTarget(
                mode, target.socket, target.broker_user, (sock.st_dev, sock.st_ino)
            )
        fmt = "{{json .SecurityOptions}}\n{{json .Labels}}"
        if mode == "octopus-rootless":
            fmt += "\n{{json .Name}}"
        result = _docker("info", "--format", fmt, target=target)
        if result.returncode:
            raise ValueError("Docker info unavailable")
        security, labels, *name = (json.loads(line) for line in result.stdout.splitlines())
        if mode != "octopus-rootless" and name:
            raise ValueError("unexpected Docker info response")
        if not isinstance(security, list) or not all(isinstance(item, str) for item in security):
            raise ValueError("Docker security options unavailable")
        options = {item.split(",", 1)[0] for item in security}
        if "name=userns" in options or ("name=rootless" in options) != (mode != "system"):
            raise ValueError("Docker namespace mode mismatch")
        if mode == "rootless-nats-test" and (
            not isinstance(labels, list) or _ROOTLESS_TEST_DAEMON_LABEL not in labels
        ):
            raise ValueError("Docker daemon is not designated for disposable NATS tests")
        if mode == "octopus-rootless" and (
            name != [expected_name]
            or not (
                labels is None
                or (isinstance(labels, list) and all(isinstance(label, str) for label in labels))
            )
            or _ROOTLESS_TEST_DAEMON_LABEL in (labels or [])
        ):
            raise ValueError("Docker daemon is not the Octopus runtime daemon")
    except (KeyError, OSError, ValueError, subprocess.TimeoutExpired):
        raise RuntimeError(f"{mode} Docker unavailable or does not match the NATS mode") from None
    return target


def _inspect(name: str, *, target: _DockerTarget | None = None) -> dict | None:
    result = _docker("container", "inspect", name, target=target)
    if result.returncode == 0:
        return json.loads(result.stdout)[0]
    if "No such container:" in result.stderr or "No such object:" in result.stderr:
        return None
    raise RuntimeError("local container lookup failed")


async def _stream(
    cfg: RelayConfig, *, may_create: bool, consumer: tuple[str, int, list[str]] | None = None
) -> None:
    nc = Client()

    async def quiet(_error: Exception) -> None:
        pass

    try:
        async with asyncio.timeout(cfg.timeout):
            await nc.connect(
                servers=list(cfg.servers),
                token=cfg.token,
                connect_timeout=2,
                allow_reconnect=False,
                error_cb=quiet,
            )
            js = nc.jetstream(timeout=cfg.timeout)
            try:
                info = await js.stream_info(cfg.stream)
            except NotFoundError:
                if not may_create:
                    raise UnknownOutcome("JetStream stream disappeared") from None
                info = await js.add_stream(config=cfg.stream_config())
            validate_stream(info.config, cfg)
            if consumer is not None:
                durable, start, filters = consumer
                try:
                    current = (await js.consumer_info(cfg.stream, durable)).config
                except NotFoundError:
                    raise UnknownOutcome("JetStream durable disappeared") from None
                if (
                    current.durable_name != durable
                    or current.deliver_policy != DeliverPolicy.BY_START_SEQUENCE
                    or current.opt_start_seq != start
                    or current.ack_policy != AckPolicy.EXPLICIT
                    or current.ack_wait != ConsumerPolicy().ack_wait
                    or current.max_deliver != -1
                    or current.max_ack_pending != 1
                    or current.filter_subjects != filters
                    or current.deliver_subject
                    or current.filter_subject
                ):
                    raise UnknownOutcome("JetStream durable mismatch")
    finally:
        await nc.close()


_OCTOPUS_LABEL = "ear.c32.topology"
_DOCKER_ID = re.compile(r"[a-f0-9]{64}")
_OCTOPUS_NETWORK_OPTIONS = {
    # Internal/isolated bridges do not publish the host port on Octopus.
    "com.docker.network.bridge.gateway_mode_ipv4": "nat",
    "com.docker.network.bridge.host_binding_ipv4": "127.0.0.1",
    "com.docker.network.bridge.enable_ip_masquerade": "false",
}


def _octopus_names(lane: Lane) -> tuple[str, str]:
    return lane.plan.name + "_nats", lane.plan.name + "_nats_net"


def _octopus_labels(lane: Lane) -> dict[str, str]:
    return {_LABEL: lane.plan.claim, _OCTOPUS_LABEL: "octopus-rootless"}


def _labels_argv(labels: dict[str, str]) -> list[str]:
    return [arg for key, value in labels.items() for arg in ("--label", f"{key}={value}")]


def _resource_id(value: object) -> str:
    if not isinstance(value, str) or not _DOCKER_ID.fullmatch(value):
        raise UnknownOutcome("invalid Docker resource ID")
    return value


def _inspect_network(ref: str, target: _DockerTarget) -> dict | None:
    result = _docker("network", "inspect", ref, target=target)
    if not result.returncode:
        return json.loads(result.stdout)[0]
    if result.stderr.strip() == f"Error response from daemon: network {ref} not found":
        return None
    raise RuntimeError("local network lookup failed")


def _verify_octopus_network(
    target: _DockerTarget,
    lane: Lane,
    name: str,
    network_id: str,
    current: dict | None,
) -> None:
    # Verify the network by full ID and the exact set of live endpoints. A
    # created or stopped broker may have a declared network but no endpoint.
    network = _inspect_network(network_id, target)
    if network is None or any(
        network.get(k) != v
        for k, v in {
            "Id": network_id,
            "Name": name,
            "Labels": _octopus_labels(lane),
            "Driver": "bridge",
            "Scope": "local",
            "Internal": False,
            "EnableIPv4": True,
            "EnableIPv6": False,
            "Ingress": False,
            "Attachable": False,
            "ConfigOnly": False,
            "Options": _OCTOPUS_NETWORK_OPTIONS,
        }.items()
    ):
        raise UnknownOutcome("Octopus JetStream network topology mismatch")
    members = network.get("Containers")
    if not isinstance(members, dict):
        raise UnknownOutcome("Octopus JetStream network membership unavailable")
    if current is None or not current["State"]["Running"]:
        if members:
            raise UnknownOutcome("Octopus JetStream network is not empty before start")
        return
    current_id = current["Id"]
    if set(members) != {current_id}:
        raise UnknownOutcome("Octopus JetStream network membership mismatch")
    member = members[current_id]
    endpoint = current["NetworkSettings"]["Networks"][name]
    if (
        member["Name"] != current["Name"][1:]
        or member["EndpointID"] != _resource_id(endpoint["EndpointID"])
        or member["IPv6Address"] != ""
        or endpoint["GlobalIPv6Address"] != ""
    ):
        raise UnknownOutcome("Octopus JetStream network endpoint mismatch")


def _octopus_network(
    target: _DockerTarget,
    lane: Lane,
    name: str,
    *,
    may_create: bool,
    check: Callable[[], None],
) -> str:
    path = lane.root / "nats" / "network.json"
    receipt = read_document(path)
    if receipt is None:
        if not may_create or _inspect_network(name, target) is not None:
            raise UnknownOutcome("Octopus JetStream network receipt missing")
        check()
        options = [
            arg for k, v in _OCTOPUS_NETWORK_OPTIONS.items() for arg in ("--opt", f"{k}={v}")
        ]
        result = _docker(
            "network",
            "create",
            "--driver=bridge",
            "--ipv4=true",
            "--ipv6=false",
            *options,
            *_labels_argv(_octopus_labels(lane)),
            name,
            target=target,
        )
        if result.returncode:
            raise RuntimeError("Octopus JetStream network unavailable")
        network_id = _resource_id(result.stdout.strip())
        _verify_octopus_network(target, lane, name, network_id, None)
        check()
        write_document(path, {"network_id": network_id})
        return network_id
    if set(receipt) != {"network_id"}:
        raise UnknownOutcome("invalid Octopus JetStream network receipt")
    return _resource_id(receipt["network_id"])


def _verify_broker_container(
    current: dict,
    inventory: HostInventory,
    lane: Lane,
    target: _DockerTarget,
    receipt: dict | None,
    *,
    octopus: tuple[str, str, str] | None = None,
) -> None:
    spec = current["Config"]
    host = current["HostConfig"]
    networks = current["NetworkSettings"]["Networks"] or {}
    root = lane.root / "nats"
    if octopus is not None:
        name, network_name, network_id = octopus
        _resource_id(current["Id"])
        labels = spec["Labels"] or {}
        if (
            current["Name"] != "/" + name
            or {k: v for k, v in labels.items() if k.startswith("ear.c32.")}
            != _octopus_labels(lane)
            or current["State"]["Status"]
            not in ({"running"} if current["State"]["Running"] else {"created", "exited"})
            or set(networks) != {network_name}
            or networks[network_name]["NetworkID"]
            not in ({network_id} if current["State"]["Running"] else {"", network_id})
            or host["RestartPolicy"] != {"Name": "no", "MaximumRetryCount": 0}
            or host["AutoRemove"] is not False
        ):
            raise UnknownOutcome("Octopus JetStream container topology mismatch")
        expected_modes = {network_id}
    else:
        expected_modes = {"default", "bridge"}
    if (
        (spec["Labels"] or {}).get(_LABEL) != lane.plan.claim
        or current["Image"] != inventory.nats_image
        or spec["Entrypoint"] != ["nats-server"]
        or spec["Cmd"] != ["-c", "/lane-nats.conf"]
        or spec["User"] != target.broker_user
        or host["Privileged"]
        or host["UsernsMode"]
        or host["CapAdd"]
        or host["CapDrop"] != ["ALL"]
        or host["SecurityOpt"] not in (["no-new-privileges"], ["no-new-privileges=true"])
        or not host["ReadonlyRootfs"]
        or host["NetworkMode"] not in expected_modes
        or host["PublishAllPorts"]
        or (octopus is None and set(networks) - {"bridge"})
        or host["PortBindings"] != _broker_bindings(lane)
        or {(m["Type"], m["Source"], m["Destination"], m["RW"]) for m in current["Mounts"]}
        != {
            ("bind", str(root / "server.conf"), "/lane-nats.conf", False),
            ("bind", str(root / "data"), "/jetstream", True),
        }
        or (receipt is not None and receipt != {"container_id": current["Id"]})
    ):
        raise UnknownOutcome("JetStream container claim mismatch")


def _broker_bindings(lane: Lane) -> dict:
    return {"4222/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(lane.plan.nats_port)}]}


def _broker(
    inventory: HostInventory,
    lane: Lane,
    check: Callable[[], None],
    *,
    target: _DockerTarget,
    consumer: tuple[str, int, list[str]] | None = None,
) -> None:
    if target.mode != inventory.nats_docker_mode or target.socket_identity is None:
        raise ValueError("JetStream requires a verified Docker target for the inventory mode")
    if (
        lane.plan.fingerprint != inventory.fingerprint()
        or lane.root != inventory.managed_runtime_resources_directory / lane.plan.subject
    ):
        raise UnknownOutcome("JetStream lane inventory binding mismatch")
    plan = lane.plan
    on_octopus = target.mode == "octopus-rootless"
    name, network_name = _octopus_names(lane) if on_octopus else (plan.name + "_nats", "bridge")
    root, data = lane.root / "nats", lane.root / "nats" / "data"
    if any(c in str(root) for c in ",\n\r"):
        raise ValueError("invalid broker mount path")
    config = (
        f'port: 4222\nauthorization {{ token: "{plan.nats_token}" }}\n'
        'jetstream { store_dir: "/jetstream", max_file_store: 64MB, max_memory_store: 8MB }\n'
    ).encode()
    path = root / "server.conf"
    receipt_path = lane.root / "broker.json"
    receipt = read_document(receipt_path)
    if receipt is None and consumer is None:
        child_directory(lane.root, "nats")
        child_directory(root, "data")
        write_fixed(path, config)
    else:
        if receipt is None:
            raise UnknownOutcome("JetStream receipt missing")
        require_private_settings_root(root)
        require_private_settings_root(data)
        if not any(data.iterdir()):
            raise UnknownOutcome("JetStream persisted data missing")
        file = _file(path)
        with file.locked(write=False) as fd:
            if file.read(fd) != config:
                raise UnknownOutcome("JetStream fixed configuration changed")
    check()
    current = _inspect(name, target=target)
    network_id = "bridge"
    octopus = None
    created_path = root / "container.json"
    if on_octopus:
        created = read_document(created_path)
        if created is None:
            if current is not None or receipt is not None or any(data.iterdir()):
                raise UnknownOutcome("Octopus JetStream container receipt missing")
        elif (
            set(created) != {"container_id"}
            or current is None
            or current.get("Id") != _resource_id(created["container_id"])
            or (receipt is not None and receipt != created)
        ):
            raise UnknownOutcome("Octopus JetStream container receipt mismatch")
        network_id = _octopus_network(
            target,
            lane,
            network_name,
            may_create=current is None,
            check=check,
        )
        octopus = (name, network_name, network_id)
        if current is None:
            _verify_octopus_network(target, lane, network_name, network_id, None)
    if current is None:
        if receipt is not None or any(data.iterdir()):
            raise UnknownOutcome("JetStream container disappeared")
        check()
        result = _docker(
            "create",
            "--pull=never",
            f"--network={network_id}",
            "--name",
            name,
            *_labels_argv(_octopus_labels(lane) if on_octopus else {_LABEL: plan.claim}),
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user",
            target.broker_user,
            "--read-only",
            "--memory",
            "128m",
            "--cpus",
            "1",
            "--pids-limit",
            "64",
            "--log-driver=none",
            "-p",
            f"127.0.0.1:{plan.nats_port}:4222",
            "--mount",
            f"type=bind,src={root / 'server.conf'},dst=/lane-nats.conf,readonly",
            "--mount",
            f"type=bind,src={data},dst=/jetstream",
            "--entrypoint",
            "nats-server",
            inventory.nats_image,
            "-c",
            "/lane-nats.conf",
            target=target,
        )
        if on_octopus:
            if result.returncode:
                raise RuntimeError("Octopus JetStream container unavailable")
            container_id = _resource_id(result.stdout.strip())
            current = _inspect(container_id, target=target)
            if current is None or current["State"]["Status"] != "created":
                raise UnknownOutcome("Octopus JetStream container not in created state")
            created = {"container_id": container_id}
            _verify_broker_container(current, inventory, lane, target, created, octopus=octopus)
            _verify_octopus_network(target, lane, network_name, network_id, current)
            check()
            write_document(created_path, created)
        else:
            current = _inspect(name, target=target)
    if current is None:
        raise RuntimeError("JetStream container unavailable")
    _verify_broker_container(current, inventory, lane, target, receipt, octopus=octopus)
    if on_octopus and not current["State"]["Running"]:
        _verify_octopus_network(target, lane, network_name, network_id, current)
    check()
    container_id = current["Id"]
    start_attempted = False
    try:
        if not current["State"]["Running"]:
            start_attempted = True
            if _docker("start", container_id, target=target).returncode:
                raise RuntimeError("JetStream container unavailable")
            current = _inspect(container_id, target=target)
            if current is None or not current["State"]["Running"]:
                raise RuntimeError("JetStream container not running")
            _verify_broker_container(
                current,
                inventory,
                lane,
                target,
                {"container_id": container_id},
                octopus=octopus,
            )
        # Inspect effective state rather than trusting the requested PortBindings alone.
        network = current["NetworkSettings"]
        bindings = {k: v for k, v in (network["Ports"] or {}).items() if v}
        if not bindings:
            raise RuntimeError("JetStream loopback publication unavailable")
        if bindings != _broker_bindings(lane) or set(network["Networks"] or {}) != {network_name}:
            raise UnknownOutcome("JetStream effective network mismatch")
        if on_octopus:
            _verify_octopus_network(target, lane, network_name, network_id, current)
            check()
    except Exception:
        # Stop only the previously verified ID we attempted to start. Do not
        # leave an unexpected publication active or remove lane data.
        if (
            on_octopus
            and start_attempted
            and _docker("stop", "--time", "3", container_id, target=target).returncode
        ):
            raise UnknownOutcome("could not stop unverified Octopus JetStream") from None
        raise
    cfg = relay_config(lane)
    check()
    asyncio.run(_stream(cfg, may_create=receipt is None, consumer=consumer))
    require_private_settings_root(data)
    if on_octopus:
        check()
    if consumer is None:
        write_document(receipt_path, {"container_id": current["Id"]})


class SystemdServices:
    """Fixed user unit; no arbitrary command or per-subject operator settings."""

    @staticmethod
    def unit(lane: Lane) -> str:
        return lane.plan.name + ".service"

    @staticmethod
    def argv(lane: Lane) -> list[str]:
        return [
            sys.executable,
            "-E",
            "-s",
            "-B",
            str(Path(__file__).with_name("provision_lane.py").resolve()),
            str(lane.root),
        ]

    def _verify_unit(self, unit: str, lane: Lane) -> None:
        # Read the structured argv rather than accepting a matching Description or
        # parsing the human-oriented, whitespace-delimited systemctl output.
        bus = ["/usr/bin/busctl", "--user", "--json=short"]
        service = "org.freedesktop.systemd1"
        lookup = _command(
            [
                *bus,
                "call",
                service,
                "/org/freedesktop/systemd1",
                service + ".Manager",
                "GetUnit",
                "s",
                unit,
            ]
        )
        if lookup.returncode:
            raise RuntimeError("lane unit lookup failed")
        (path,) = json.loads(lookup.stdout)["data"]
        details = _command(
            [
                *bus,
                "get-property",
                service,
                path,
                service + ".Service",
                "ExecStart",
            ]
        )
        if details.returncode:
            raise RuntimeError("lane unit entrypoint unavailable")
        (command,) = json.loads(details.stdout)["data"]
        if command[:3] != [sys.executable, self.argv(lane), False]:
            raise UnknownOutcome("lane service entrypoint mismatch")

    def verify_listener(self, lane: Lane, pid: int) -> None:
        state = _command(
            ["/usr/bin/systemctl", "--user", "show", "--property=MainPID", self.unit(lane)]
        )
        if state.returncode or state.stdout.strip() != f"MainPID={pid}":
            raise UnknownOutcome("Storage socket does not belong to the lane service")

    def __call__(self, lane: Lane) -> None:
        unit = self.unit(lane)
        label = "Ear C32 lane " + lane.plan.claim
        state = _command(
            [
                "/usr/bin/systemctl",
                "--user",
                "show",
                "--property=LoadState,ActiveState,Description,Transient,DropInPaths",
                unit,
            ]
        )
        captured = dict(line.split("=", 1) for line in state.stdout.splitlines() if "=" in line)
        if captured.get("LoadState") == "not-found":
            result = _command(
                [
                    "/usr/bin/systemd-run",
                    "--user",
                    "--quiet",
                    "--unit",
                    unit,
                    "--description",
                    label,
                    "--property=UMask=0077",
                    "--property=StandardOutput=null",
                    "--property=StandardError=null",
                    "--property=TimeoutStopSec=20s",
                    "--property=MemoryMax=384M",
                    "--property=TasksMax=64",
                    "--property=NoNewPrivileges=yes",
                    "--property=Restart=on-failure",
                    "--property=RestartSec=2s",
                    "--property=CPUQuota=100%",
                    "--property=StartLimitIntervalSec=60",
                    "--property=StartLimitBurst=3",
                    *self.argv(lane),
                ]
            )
        elif state.returncode or captured.get("LoadState") != "loaded":
            raise RuntimeError("local lane supervisor unavailable")
        else:
            if (
                captured.get("Description") != label
                or captured.get("Transient") != "yes"
                or captured.get("DropInPaths") != ""
            ):
                raise UnknownOutcome("lane service claim mismatch")
            self._verify_unit(unit, lane)
            if captured.get("ActiveState") in {"active", "activating"}:
                return
            result = _command(["/usr/bin/systemctl", "--user", "start", unit])
        if result.returncode:
            raise RuntimeError("local lane supervisor did not start")


class LocalLaneBackend:
    def __init__(
        self, inventory: HostInventory, *, services: Callable[[Lane], int | None] | None = None
    ):
        # A trusted alternate supervisor must return its listener's host PID in socket mode.
        inventory.require_managed_nats()
        self.inventory = inventory
        self.services = SystemdServices() if services is None else services

    def _socket_spec(self, lane: Lane, *, create: bool = False) -> SocketSpec | None:
        root, uid = self.inventory.storage_socket_root, self.inventory.api_host_uid
        path = lane.root / "storage-socket.json"
        try:
            existing = read_document(path)
            if root is None:
                if existing is not None:
                    raise UnknownOutcome("unexpected Storage socket spec")
                return None
            assert uid is not None  # HostInventory validates the pair.
            # Host-side recording and extraction still use the existing lane
            # loopback. Only the managed API view is bound to the shared UDS.
            expected = SocketSpec(root, uid, storage_loopback=True).document()
            spec = SocketSpec.from_document(expected, lane.root)
            require_socket_root(root, uid)
            if create and existing is None:
                spec.require_unbound(lane.plan.subject)
                write_document(path, expected)
                existing = read_document(path)
            if existing is None or SocketSpec.from_document(existing, lane.root) != spec:
                raise UnknownOutcome("Storage socket spec missing or changed")
            return spec
        except (GatewayError, ValueError) as exc:
            raise UnknownOutcome("unsafe Storage socket binding") from exc

    def _verify_socket(self, lane: Lane, service_pid: int | None) -> None:
        spec = self._socket_spec(lane)
        if spec is not None:
            try:
                pid = spec.listener_pid(lane.plan.subject)
            except ValueError as exc:
                raise UnknownOutcome("unsafe Storage socket binding") from exc
            if isinstance(self.services, SystemdServices):
                self.services.verify_listener(lane, pid)
            elif type(service_pid) is not int or pid != service_pid:
                raise UnknownOutcome("Storage socket does not belong to the lane service")

    def __call__(self, lane: Lane, check: Callable[[], None]) -> VerifiedLane:
        profile = self.inventory.recording
        check()
        self._socket_spec(lane, create=True)
        check()
        target = _broker_target(self.inventory.nats_docker_mode)
        check()
        on_octopus = target.mode == "octopus-rootless"
        if on_octopus:
            _broker(self.inventory, lane, check, target=target)
        if lane.plan.standby_database:
            dsn, entries, rule_id = _standby_resources(self.inventory, lane, check)
        else:
            dsn = _database(self.inventory, lane, check)
            entries = _identities(dsn, lane, check)
            rule_id = _notes_rule(dsn, lane, entries["extraction"]["token"], check)
        if not on_octopus:
            _broker(self.inventory, lane, check, target=target)
        write_document(
            lane.root / "recording.json",
            {
                "spool_root": str(lane.root / "spool"),
                "scratch_dir": str(lane.root / "scratch"),
                "module_state_dir": str(lane.root / "worker-policy"),
                "offline_isolated": True,
                "adapter_version": profile.adapter_version,
                "launcher_argv": list(profile.launcher_argv),
                "ffmpeg_path": profile.ffmpeg_path,
                "ffprobe_path": profile.ffprobe_path,
                "storage_url": lane.plan.storage_url,
                "storage_token": entries["recording"]["token"],
            },
        )
        _settings(str(lane.root / "recording.json"))
        write_document(
            lane.root / "extraction.json",
            {
                "module": "extraction",
                "storage_url": lane.plan.storage_url,
                "storage_token": entries["extraction"]["token"],
                "consumer": CONSUMER,
                "journal_namespace": lane.plan.subject,
                "state_dir": str(lane.root / "extraction-state"),
                "gateway_url": lane.plan.gateway_url,
                "model": "default",
                "activity_min_duration_minutes": 1,
                "managed_recording_notes": {
                    "rule_id": rule_id,
                    "adapter_version": profile.adapter_version,
                },
            },
        )
        write_document(
            lane.root / "services.json",
            {
                "dsn": dsn,
                **self.inventory.lane_model_policy(),
                "recording_profile": profile.adapter_version.split("+", 1)[1],
            },
        )
        check()
        self._socket_spec(lane)
        check()
        pid = self.services(lane)
        self._verify(lane, entries, check, service_pid=pid)
        return VerifiedLane(entries["api_user"]["token"])

    def resume(self, lane: Lane, check: Callable[[], None]) -> VerifiedLane:
        """Verify a previously ready isolated lane without provisioning replacements."""
        check()
        require_private_settings_root(lane.root)
        if (
            lane.root != self.inventory.managed_runtime_resources_directory / lane.plan.subject
            or lane.plan.fingerprint != self.inventory.fingerprint()
        ):
            raise UnknownOutcome("lane inventory binding mismatch")
        self._socket_spec(lane)
        target = _broker_target(self.inventory.nats_docker_mode)
        check()
        dsn = _database(self.inventory, lane, check, resume=True)
        entries = _identities(dsn, lane, check, resume=True)
        expected = {
            "dsn": dsn,
            **self.inventory.lane_model_policy(),
            "recording_profile": self.inventory.recording.adapter_version.split("+", 1)[1],
        }
        if read_document(lane.root / "services.json") != expected:
            raise UnknownOutcome("lane service receipt missing or changed")
        # The service body can initialize a new journal in provision mode. Do
        # not let an absent or empty journal be silently recreated at restart.
        journal = lane.root / "gateway" / "journal.sqlite3"
        require_private_settings_root(journal.parent)
        info = journal.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or info.st_size == 0
        ):
            raise UnknownOutcome("existing gateway journal unavailable")
        if read_document(lane.root / "intake.json") != {"version": 1, "claim": lane.plan.claim}:
            raise UnknownOutcome("recording intake receipt mismatch")
        RecordingIntake(lane.root / "spool")._cutover()
        check()
        verify_notes_rule(dsn, lane, entries)
        consumer = registered_consumer(dsn, lane, entries)
        _broker(self.inventory, lane, check, target=target, consumer=consumer)
        _check_attribution_consumers(dsn, lane, entries, check)
        check()
        self._socket_spec(lane)
        check()
        pid = self.services(lane)
        self._verify(lane, entries, check, service_pid=pid, register=False)
        return VerifiedLane(entries["api_user"]["token"])

    @staticmethod
    def _verify_http(lane: Lane, entries: dict, check: Callable[[], None]) -> None:
        def headers(role: str) -> dict[str, str]:
            return {"Authorization": "Bearer " + entries[role]["token"]}

        with httpx.Client(trust_env=False, timeout=2) as http:
            deadline = time.monotonic() + 9
            while time.monotonic() < deadline:
                check()
                try:
                    ready = http.get(lane.plan.storage_url + "/health/ready")
                    ownership = http.get(
                        lane.plan.storage_url + "/v1/identity", headers=headers("api_user")
                    )
                    native = http.get(
                        lane.plan.storage_url + "/v1/recording-publish/identity",
                        headers=headers("recording"),
                    )
                    gateway = http.get(
                        lane.plan.gateway_url + "/v1/stats", headers=headers("llm_gateway")
                    )
                    if (
                        ready.status_code
                        == ownership.status_code
                        == native.status_code
                        == gateway.status_code
                        == 200
                        and ownership.json() == {"codec": 1, "module": "api"}
                        and native.json() == {"codec": 1, "scope": "recording_publish"}
                    ):
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.2)
            else:
                raise RuntimeError("stock lane HTTP unavailable")

    def _verify(
        self,
        lane: Lane,
        entries: dict,
        check: Callable[[], None],
        *,
        service_pid: int | None,
        register: bool = True,
    ) -> None:
        self._verify_http(lane, entries, check)
        check()
        self._verify_socket(lane, service_pid)
        check()
        if not register:
            return
        # Stock register only, no fetch and no jobs before the lifecycle fence.
        with RemoteStorageClient(
            entries["extraction"]["token"], lane.plan.storage_url, timeout=5
        ) as storage:
            storage.subscribe(CONSUMER, lambda _: None)
        if lane.plan.fresh_attribution is not None:
            for owner in _OWNERS:
                check()
                _attribution_files(lane, owner, entries, prepare=True)
                with RemoteStorageClient(
                    entries[owner]["token"], lane.plan.storage_url, module=owner, timeout=5
                ) as storage:
                    storage.subscribe(owner, lambda _: None, from_beginning=False)

        if self.inventory.storage_socket_root is not None:
            # Registration does network I/O; recheck before publishing readiness.
            check()
            self._verify_socket(lane, service_pid)
