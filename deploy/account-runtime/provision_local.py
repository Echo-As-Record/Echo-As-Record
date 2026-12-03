"""Concrete loopback C32 backend: PostgreSQL, private JetStream, stock lane services."""

from __future__ import annotations

import asyncio
import json
import os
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
from ear_api.interaction_paths import require_private_settings_root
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
    UnknownOutcome,
    VerifiedLane,
    _file,
    child_directory,
    read_document,
    write_document,
    write_fixed,
)
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

_LABEL = "ear.c32.claim"
_POLICIES = {k: core_identity_policies()[k] for k in ("api_user", "extraction", "llm_gateway")}
_POLICIES["recording"] = IdentityPolicy("adapter", frozenset())


def relay_config(lane: Lane) -> RelayConfig:
    return RelayConfig(
        servers=(f"nats://127.0.0.1:{lane.plan.nats_port}",),
        token=lane.plan.nats_token,
        timeout=3,
        max_bytes=48 << 20,
        max_msgs=100_000,
    )


def admin_dsn(inventory: HostInventory) -> str:
    opts = conninfo_to_dict(inventory.postgres_admin_dsn.get_secret_value())
    port = opts.get("port")
    if (
        set(opts) != {"host", "port", "dbname", "user", "password"}
        or opts["host"] != "127.0.0.1"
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
        hostaddr="127.0.0.1",
        sslmode="disable",
        gssencmode="disable",
        connect_timeout=3,
    )


def _database(
    inventory: HostInventory, lane: Lane, check: Callable[[], None], *, resume: bool = False
) -> str:
    dsn = admin_dsn(inventory)
    plan = lane.plan
    role, db = plan.name + "_owner", plan.name
    owner, database = sql.Identifier(role), sql.Identifier(db)
    dsn_file = lane.root / "database.json"
    receipt = read_document(dsn_file)
    expected_receipt = {"database": db, "role": role}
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
        write_document(dsn_file, {"database": db, "role": role})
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
    for name, policy in _POLICIES.items():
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
    socket_identity: tuple[int, int] | None = None


def _system_docker() -> _DockerTarget:
    return _DockerTarget("system", _SYSTEM_DOCKER_SOCKET, f"{os.geteuid()}:{os.getegid()}")


def _docker(*args: str, target: _DockerTarget | None = None) -> subprocess.CompletedProcess[str]:
    target = _system_docker() if target is None else target
    if target.socket_identity is not None:
        current = target.socket.lstat()
        if (current.st_dev, current.st_ino) != target.socket_identity:
            raise RuntimeError("selected Docker socket changed")
    # /proc/self/fd cannot contain a Docker config.json. Neither a home config nor
    # an inherited environment, context, proxy, plugin path or PATH selects the endpoint.
    return _command(
        [str(_DOCKER_CLI), "--config", "/proc/self/fd", "--host", f"unix://{target.socket}", *args],
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
    )


def _broker_target(mode: NatsDockerMode) -> _DockerTarget:
    try:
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
        socket = target.socket.lstat()
        if (
            not stat.S_ISSOCK(socket.st_mode)
            or socket.st_uid != socket_uid
            or socket.st_mode & 0o007
        ):
            raise ValueError("untrusted Docker socket")
        target = _DockerTarget(
            mode, target.socket, target.broker_user, (socket.st_dev, socket.st_ino)
        )
        result = _docker(
            "info", "--format", "{{json .SecurityOptions}}\n{{json .Labels}}", target=target
        )
        if result.returncode:
            raise ValueError("Docker info unavailable")
        security, labels = (json.loads(line) for line in result.stdout.splitlines())
        if not isinstance(security, list) or not all(isinstance(item, str) for item in security):
            raise ValueError("Docker security options unavailable")
        options = {item.split(",", 1)[0] for item in security}
        if "name=userns" in options or ("name=rootless" in options) != (
            mode == "rootless-nats-test"
        ):
            raise ValueError("Docker namespace mode mismatch")
        if mode == "rootless-nats-test" and (
            not isinstance(labels, list) or _ROOTLESS_TEST_DAEMON_LABEL not in labels
        ):
            raise ValueError("Docker daemon is not designated for disposable NATS tests")
    except (OSError, ValueError, subprocess.TimeoutExpired):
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


def _verify_broker_container(
    current: dict,
    inventory: HostInventory,
    lane: Lane,
    target: _DockerTarget,
    receipt: dict | None,
) -> None:
    spec = current["Config"]
    host = current["HostConfig"]
    networks = current["NetworkSettings"]["Networks"] or {}
    root = lane.root / "nats"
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
        or host["NetworkMode"] not in {"default", "bridge"}
        or host["PublishAllPorts"]
        or set(networks) - {"bridge"}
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
    name = plan.name + "_nats"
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
    if current is None:
        if receipt is not None or any(data.iterdir()):
            raise UnknownOutcome("JetStream container disappeared")
        check()
        _docker(
            "create",
            "--pull=never",
            "--network=bridge",
            "--name",
            name,
            "--label",
            f"{_LABEL}={plan.claim}",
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
        current = _inspect(name, target=target)
    if current is None:
        raise RuntimeError("JetStream container unavailable")
    _verify_broker_container(current, inventory, lane, target, receipt)
    check()
    if not current["State"]["Running"]:
        container_id = current["Id"]
        if _docker("start", container_id, target=target).returncode:
            raise RuntimeError("JetStream container unavailable")
        current = _inspect(container_id, target=target)
        if current is None or not current["State"]["Running"]:
            raise RuntimeError("JetStream container not running")
        _verify_broker_container(current, inventory, lane, target, {"container_id": container_id})
    # Inspect effective state rather than trusting the requested PortBindings alone.
    network = current["NetworkSettings"]
    bindings = {k: v for k, v in (network["Ports"] or {}).items() if v}
    if not bindings:
        raise RuntimeError("JetStream loopback publication unavailable")
    if bindings != _broker_bindings(lane) or set(network["Networks"] or {}) != {"bridge"}:
        raise UnknownOutcome("JetStream effective network mismatch")
    cfg = relay_config(lane)
    check()
    asyncio.run(_stream(cfg, may_create=receipt is None, consumer=consumer))
    require_private_settings_root(data)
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
    def __init__(self, inventory: HostInventory, *, services: Callable[[Lane], None] | None = None):
        inventory.require_managed_nats()
        self.inventory = inventory
        self.services = SystemdServices() if services is None else services

    def __call__(self, lane: Lane, check: Callable[[], None]) -> VerifiedLane:
        profile = self.inventory.recording
        check()
        target = _broker_target(self.inventory.nats_docker_mode)
        check()
        dsn = _database(self.inventory, lane, check)
        entries = _identities(dsn, lane, check)
        rule_id = _notes_rule(dsn, lane, entries["extraction"]["token"], check)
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
                "approved_base_urls": list(self.inventory.approved_model_base_urls),
                "recording_profile": profile.adapter_version.split("+", 1)[1],
            },
        )
        check()
        self.services(lane)
        self._verify(lane, entries, check)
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
        target = _broker_target(self.inventory.nats_docker_mode)
        check()
        dsn = _database(self.inventory, lane, check, resume=True)
        entries = _identities(dsn, lane, check, resume=True)
        expected = {
            "dsn": dsn,
            "approved_base_urls": list(self.inventory.approved_model_base_urls),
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
        _broker(self.inventory, lane, check, target=target, consumer=(row[2], start, filters))
        check()
        self.services(lane)
        self._verify(lane, entries, check, register=False)
        return VerifiedLane(entries["api_user"]["token"])

    @staticmethod
    def _verify(
        lane: Lane, entries: dict, check: Callable[[], None], *, register: bool = True
    ) -> None:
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
        check()
        if not register:
            return
        # Stock register only, no fetch and no jobs before the lifecycle fence.
        with RemoteStorageClient(
            entries["extraction"]["token"], lane.plan.storage_url, timeout=5
        ) as storage:
            storage.subscribe(CONSUMER, lambda _: None)
