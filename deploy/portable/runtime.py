"""Stock portable account backend. Keep ownership until the supervisor stops."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

import httpx
import provision_local as local
from ear_api.account_directory import AccountDirectory
from ear_api.interaction_paths import require_private_settings_root
from ear_storage_client.remote import RemoteStorageClient
from provision_accounts import (
    Lane,
    PortableInventory,
    UnknownOutcome,
    VerifiedLane,
    child_directory,
    read_document,
    write_document,
)

from .bridge import Bridge, broker_socket, listener, peer, unix
from .isolation import jail
from .jetstream import managed_broker
from .model_policy import ModelPolicyFile, serve_account_provider
from .ports import MODEL, PUBLISH, LanePorts, authorized_writer


def _worker_peer(state: Path, process: subprocess.Popen, name: str) -> socket.socket:
    # The outer private parent is never mounted inside a jail. Check the
    # connected peer, not just the pathname in the worker-writable volume.
    sock = unix(state / (name + ".sock"), uid=os.getuid())
    try:
        pid, _, _ = peer(sock)
        for _ in range(5):
            if pid == process.pid and process.poll() is None:
                return sock
            if pid <= 1:
                break
            pid = int(Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[1].split()[1])
        raise ValueError("unexpected worker peer")
    except BaseException:
        sock.close()
        raise


@contextmanager
def native_worker(
    helper: Path,
    rootfs: Path,
    pg: Path,
    lane: Lane,
    grant: dict,
    resume: bool,
    broker: subprocess.Popen,
    storage: socket.socket,
    gateway: socket.socket,
    *,
    publication: tuple[str, str] | None = None,
    model_endpoint: Path | None = None,
):
    root = lane.root
    state = root / "worker"
    config = root / "lane.json"
    if resume:
        require_private_settings_root(state)
        require_private_settings_root(state / "journal")
        info = (state / "journal/journal.sqlite3").lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
            or not info.st_size
            or read_document(config) != grant
        ):
            raise UnknownOutcome("service grant or journal mismatch")
    else:
        child_directory(root, "worker")
        write_document(config, grant)
    endpoint = root / "broker.sock"
    with listener(endpoint) as inbound, Bridge() as bridge:
        bridge.route(inbound, lambda: broker_socket(broker, lane.plan.nats_port), uid=os.getuid())
        worker = jail.start_worker(
            helper,
            jail.Lane(
                rootfs,
                state,
                secrets=(("lane.json", config),),
                endpoints=((".s.PGSQL.5432", pg / ".s.PGSQL.5432"), ("broker.sock", endpoint))
                + ((("model.sock", model_endpoint),) if model_endpoint is not None else ()),
            ),
            (
                "/python/bin/python3.12",
                "-IB",
                "/service.py",
                *(("--publication", *publication) if publication else ()),
            ),
        )

        def check():
            exited = worker.poll() is not None
            if exited or bridge.failed.is_set():
                # Unlike Compose/restricted, there is no separate lease owner to report exit.
                with suppress(OSError, ValueError):
                    print(
                        "account worker-exited" if exited else "account bridge-stopped",
                        file=sys.stderr,
                    )
                raise RuntimeError("isolated account service stopped")

        try:
            bridge.route(storage, lambda: _worker_peer(state, worker, "storage"), uid=os.getuid())
            bridge.route(gateway, lambda: _worker_peer(state, worker, "gateway"), uid=os.getuid())
            yield check
        finally:
            if worker.poll() is None:
                try:
                    with _worker_peer(state, worker, "control") as sock:
                        sock.sendall(b"stop\n")
                    worker.wait(timeout=12)
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    worker.terminate()
                    worker.wait(timeout=5)
            if worker.returncode != 0:
                raise RuntimeError("unclean account service shutdown")


@contextmanager
def http(path: Path):
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    try:
        with httpx.HTTPTransport(uds=f"/proc/self/fd/{fd}", retries=0, trust_env=False) as tr:
            yield tr
    finally:
        os.close(fd)


def _verify(
    lane: Lane,
    entries: dict,
    storage: Path,
    gateway: Path,
    check: Callable[[], None],
    *,
    resume: bool,
):
    def auth(role: str):
        return {"Authorization": "Bearer " + entries[role]["token"]}

    started = time.monotonic()
    attempts = 0
    stage, last_ok = "setup", "none"
    result, reason, last_retry = "readiness-failed", "error", "none"

    def supervise():
        nonlocal stage, last_ok
        stage = "supervision"
        check()
        last_ok = stage

    def probe(client: httpx.Client, model: httpx.Client) -> str | None:
        # Return only retryable failures. Identity HTTP/decoding errors still escape.
        nonlocal stage, last_ok
        stage = "storage-health"
        if client.get("/health/ready").status_code != 200:
            return "http-status"
        last_ok, stage = stage, "storage-identity"
        identity = client.get("/v1/identity", headers=auth("api_user")).raise_for_status().json()
        if identity != {"codec": 1, "module": "api"}:
            return "mismatch"
        last_ok, stage = stage, "gateway-stats"
        if model.get("/v1/stats", headers=auth("llm_gateway")).status_code != 200:
            return "http-status"
        last_ok, stage = stage, "close-probes"
        return None

    try:
        with (
            http(storage) as st,
            http(gateway) as gw,
            httpx.Client(transport=st, base_url=lane.plan.storage_url, timeout=3) as client,
            httpx.Client(transport=gw, base_url=lane.plan.gateway_url, timeout=3) as model,
        ):
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                attempts += 1
                supervise()
                try:
                    retry = probe(client, model)
                except httpx.TransportError as exc:
                    retry = _http_failure(exc)
                if retry is None:
                    break
                last_retry = f"{stage}:{retry}"
                time.sleep(0.1)
            else:
                reason = "deadline"
                raise RuntimeError("account service verification failed")
        supervise()
        if not resume:
            stage = "subscribe"
            with (
                http(storage) as tr,
                RemoteStorageClient(
                    entries["extraction"]["token"], lane.plan.storage_url, timeout=5, transport=tr
                ) as remote,
            ):
                remote.subscribe(local.CONSUMER, lambda _: None)
            last_ok = stage
        result, stage, reason = "ready", "complete", "ok"
    except (httpx.HTTPError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        reason = _http_failure(exc)
        raise
    finally:
        # Emit once, never per poll. No exception strings, peer data or identifiers.
        elapsed = int((time.monotonic() - started) * 1000)
        with suppress(OSError, ValueError):
            print(
                f"account {result} elapsed_ms={elapsed} attempts={attempts} stage={stage} "
                f"last_ok={last_ok} reason={reason} last_retry={last_retry}",
                file=sys.stderr,
            )


def _http_failure(exc: Exception) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.TransportError):
        return "transport"
    if isinstance(exc, httpx.HTTPStatusError):
        return "http-status"
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        return "invalid-json"
    return "error"


class Backend:
    def __init__(
        self,
        inventory: PortableInventory,
        binary: Path,
        pool: Path,
        sockets: Path,
        worker: Callable,
        *,
        model_policy: ModelPolicyFile | None = None,
    ):
        self.inventory, self.binary, self.pool = inventory, binary, pool
        self.sockets, self.worker = sockets, worker
        self.live: dict[str, tuple[Lane, ExitStack, Callable, VerifiedLane]] = {}
        self.publication_profile: str | None = None
        self.model_policy = model_policy
        self.model_approved = False
        self.roles: dict[str, str] = {}
        self.lane_ports: dict[str, LanePorts] = {}
        with binary.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != inventory.nats_server_sha256:
                raise ValueError("unexpected broker executable")
        for path in (pool, sockets):
            require_private_settings_root(path)

    def authorize(self, installation):
        role = authorized_writer(installation.identifier, installation.granted)
        if role is not None:
            if role in self.roles.values():
                raise ValueError("duplicate writer authorization")
            self.roles[installation.identifier] = role
        if role == "extraction" and installation.granted.get(MODEL) == 1:
            from ear_api.module_manifests import discover_internal_modules
            from ear_module_sdk.bindings import Service

            # Stock service route is installed independently of the consumer. A site
            # destination allowlist or inventory entry alone must not open the port.
            model = discover_internal_modules().get("llm_gateway")
            if (
                model
                and model.bindings
                and Service(name=MODEL, version=1) in model.bindings.provides
            ):
                self.model_approved = True
        if PUBLISH in installation.granted:
            self.publication_profile = installation.adapter.publication_profile(
                installation.options
            )
        return True

    def ports(self, installation, lane, sockets, stack):
        return self.lane_ports[lane.plan.subject].bind(installation, lane, sockets, stack)

    def close(self):
        with ExitStack() as stack:
            for _, owned, _, _ in self.live.values():
                stack.callback(owned.close)
            self.live.clear()

    def __call__(
        self, lane: Lane, check: Callable[[], None], *, resume: bool = False
    ) -> VerifiedLane:
        plan = lane.plan
        check()
        if (
            lane.root != self.inventory.managed_runtime_resources_directory / plan.subject
            or plan.fingerprint != self.inventory.fingerprint()
        ):
            raise UnknownOutcome("wrong lane binding")
        require_private_settings_root(lane.root)
        AccountDirectory(self.inventory.account_directory_file).verify_personal_lease(plan.subject)
        if plan.subject in self.live:
            prior, _, healthy, result = self.live[plan.subject]
            if prior != lane:
                raise UnknownOutcome("changed lane")
            healthy()
            return result
        dsn = local._database(self.inventory, lane, check, resume=resume)
        entries = local._identities(dsn, lane, check, resume=resume)
        if resume:
            local.verify_notes_rule(dsn, lane, entries)
        else:
            local._notes_rule(dsn, lane, entries["extraction"]["token"], check)
        grant = {
            "database": plan.name,
            "password": plan.pg_password,
            "port": plan.nats_port,
            "broker": plan.nats_token,
            "writer": entries["llm_gateway"]["token"],
        }
        check()
        with ExitStack() as stack:
            control = lane.root / "broker"
            if not resume:
                child_directory(lane.root, "broker")
            process = stack.enter_context(
                managed_broker(self.binary, self.pool, control, plan, resume=resume)
            )
            cfg = local.relay_config(lane)
            asyncio.run(
                local._stream(
                    cfg,
                    may_create=not resume,
                    consumer=local.registered_consumer(dsn, lane, entries) if resume else None,
                )
            )
            check()
            storage = self.sockets / (plan.subject + ".sock")
            gateway = lane.root / "gateway.sock"
            model_args = {}
            if self.model_policy is not None and self.model_approved:
                model_args["model_endpoint"] = stack.enter_context(
                    serve_account_provider(lane, self.model_policy)
                )
            running = stack.enter_context(
                self.worker(
                    lane,
                    grant,
                    resume,
                    process,
                    stack.enter_context(listener(storage)),
                    stack.enter_context(listener(gateway)),
                    **model_args,
                    **(
                        {"publication": (entries["recording"]["id"], self.publication_profile)}
                        if self.publication_profile
                        else {}
                    ),
                )
            )

            def healthy():
                if process.poll() is not None:
                    raise RuntimeError("broker stopped")
                running()

            def fence():
                check()
                healthy()

            _verify(lane, entries, storage, gateway, fence, resume=resume)
            fence()
            asyncio.run(
                local._stream(
                    cfg, may_create=False, consumer=local.registered_consumer(dsn, lane, entries)
                )
            )
            fence()
            verified = VerifiedLane(entries["api_user"]["token"])
            # Only release-approved publication identities; never expose the API,
            # account login, database, gateway or administrative credentials.
            receipt = read_document(lane.root / "managed-notes-rule.json")
            assert receipt is not None  # created/verified before account service start
            self.lane_ports[plan.subject] = LanePorts(
                {name: entries[role]["token"] for name, role in self.roles.items()},
                receipt["rule_id"],
                bool(model_args),
            )
            stack.callback(self.lane_ports.pop, plan.subject, None)
            self.live[plan.subject] = (lane, stack.pop_all(), healthy, verified)
            return verified
