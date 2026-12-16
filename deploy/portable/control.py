"""Owner-side activation and reconciliation for both portable packages."""

from __future__ import annotations

import asyncio
import platform
import signal
import sys
import threading
import time
from collections.abc import Callable
from contextlib import closing, contextmanager, nullcontext, suppress
from functools import partial
from pathlib import Path

import provision_accounts as pa
import uvicorn
from ear_api.account_directory import AccountDirectory
from ear_api.interaction_paths import require_private_settings_root
from ear_api.multiuser import ManagedServerSettings, MultiuserSettings, create_multiuser_app
from ear_api.portable_bootstrap import _read

from . import modules
from .isolation import jail
from .link import compose_worker, ping
from .runtime import Backend, native_worker

NATS_SHA256 = {
    "x86_64": "d3b195ee2263456a0b1e9fa4b5b36780ce89d88b7e4d167686237a557b59d4eb",
    "aarch64": "30dec2d598e18bcd0df4665c0ad1212dafae1440c911a4d47c3bb9397f0d4a1a",
}


class WebServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self):
        # Uvicorn's default re-raises SIGTERM before outer resources can close.
        previous = {
            sig: signal.signal(sig, self.handle_exit) for sig in (signal.SIGTERM, signal.SIGINT)
        }
        try:
            yield
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)


def _restore(backend: Backend, subject: str):
    inv = backend.inventory
    root = inv.managed_runtime_resources_directory / subject
    require_private_settings_root(root)
    plan = pa.Plan.model_validate(pa.read_document(root / "plan.json"))
    if plan.subject != subject:
        raise pa.UnknownOutcome("missing account binding")
    lane = pa.Lane(plan, root)
    pa._intake_receipt(lane)
    descriptor = pa.read_document(inv.managed_runtime_directory / (subject + ".json"))
    if descriptor is None:
        raise pa.UnknownOutcome("missing account descriptor")
    verified = backend(lane, lambda: None, resume=True)
    if descriptor != pa._dto(lane, inv, verified):
        raise pa.UnknownOutcome("changed account descriptor")
    pa.restore_modules(lane)


@contextmanager
def activate(
    bundle: Path,
    data: Path,
    config: Path,
    open_cluster,
    *,
    compose: bool,
    restricted: Path | None = None,
    external_origin: str | None = None,
    listener_origin: str | None = None,
    device_compose: bool = False,
    device_bind: str = "127.0.0.1:0",
    check_starting: Callable[[], None] = lambda: None,
):
    # The old immutable bootstrap file is still the exact identity and origin
    # binding. Add a versioned runtime alongside it; never edit or reset a login.
    base = MultiuserSettings.model_validate_json(_read(config) or b"")
    if restricted is not None and compose:
        raise ValueError("conflicting isolation profiles")
    intake = data if restricted is None else restricted / "device/state/data"
    identity = intake / "identity/accounts.json"
    if (
        not base.account_directory_only
        or base.account_directory_file != identity
        or base.server is None
        or base.server.external_https_origin is not None
    ):
        raise ValueError("unexpected installation profile")
    # Site presentation is Web-scoped. Keep the loopback origin in all
    # persisted provisioning plans and receipts, even behind a TLS proxy.
    server = ManagedServerSettings.model_validate(
        {**base.server.model_dump(), "external_https_origin": external_origin}
    )
    marker = _read(intake / ".ear-portable-instance-v1")
    if marker is None or marker != _read(config.parent / ".ear-portable-instance-v1"):
        raise ValueError("installation markers disagree")
    instance = marker.decode("ascii").strip()
    directory = AccountDirectory(identity)
    rows = directory.runtime_snapshot()
    check_starting()
    root = data / "personal"
    receipt = data / "personal.json"
    expected = {
        "version": 1,
        "instance": instance,
        "boundary": "restricted-uid-v1"
        if restricted
        else ("compose-uid-v1" if compose else "native-namespace-v1"),
    }
    prior = pa.read_document(receipt)
    if prior is None:
        if any(status in ("ready", "pending") for _, _, status in rows) or root.exists():
            raise pa.UnknownOutcome("refusing to adopt incomplete personal runtime")
        pa.write_document(receipt, expected)
    elif prior != expected:
        raise pa.UnknownOutcome("personal runtime binding changed")
    active = data / "personal-active.json"
    binding = pa.read_document(active)
    names = ("resources", "registry", "policy", "pg", "sockets", "brokers")
    if binding is None:
        if any(status in ("ready", "pending") for _, _, status in rows):
            raise pa.UnknownOutcome("missing personal runtime receipt")
        pa.child_directory(data, "personal")
        for name in names:
            pa.child_directory(root, name)
    else:
        if binding != expected:
            raise pa.UnknownOutcome("wrong personal runtime receipt")
        for path in (root, *(root / name for name in names)):
            require_private_settings_root(path)
        if not (root / "pg/cluster.json").is_file():
            raise pa.UnknownOutcome("missing private cluster")
    origin = base.server.public_origin
    from .model_policy import ModelPolicyFile

    policy_path = config.parent / "model-policy.json"
    access = ModelPolicyFile.compose(root, policy_path) if compose else ModelPolicyFile(policy_path)
    settings = MultiuserSettings.model_validate(
        dict(
            mode="production",
            managed_accounts_only=True,
            server=server,
            accounts=[],
            account_directory_file=identity,
            managed_runtime_resources_directory=root / "resources",
            managed_runtime_directory=root / "registry",
            account_module_settings_directory=root / "policy",
            # Static settings are never a fallback permission. The API and
            # provider ports consult the same host-only live store.
            account_models_disabled=True,
            approved_model_base_urls=(),
            portable_storage_socket_directory=root / "sockets",
            **modules.extension_snapshot(data),
            **modules.query_grants(data),
        )
    )
    pg = root / "pg/run"
    if compose or restricted is not None:
        endpoint = restricted / "link/control.sock" if restricted else Path("/link/control.sock")
        ping(endpoint)
        worker = partial(compose_worker, pg, endpoint=endpoint)
    else:
        helper, rootfs = bundle / "bwrap", bundle / "rootfs"
        probe = pa.child_directory(root, "probe")
        with jail.start_worker(
            helper,
            jail.Lane(rootfs, probe),
            ("/python/bin/python3.12", "-IBc", "import ear_storage, ear_llm_gateway, uvicorn"),
        ) as child:
            try:
                if child.wait(timeout=12):
                    raise RuntimeError("native process confinement unavailable")
            finally:
                if child.poll() is None:
                    child.kill()
        worker = partial(native_worker, helper, rootfs, pg)
    check_starting()
    with open_cluster(bundle / "postgresql", root / "pg", instance) as admin:
        check_starting()
        inv = pa.PortableInventory.model_validate(
            dict(
                instance_id=instance,
                boundary=expected["boundary"],
                account_directory_file=identity,
                managed_runtime_directory=root / "registry",
                managed_runtime_resources_directory=root / "resources",
                policy_root=root / "policy",
                public_origin=origin,
                postgres_socket_root=pg,
                postgres_admin_dsn=admin,
                nats_server_sha256=NATS_SHA256[platform.machine()],
            )
        )
        with closing(
            Backend(
                inv,
                bundle / "nats/nats-server",
                root / "brokers",
                root / "sockets",
                worker,
                model_policy=access,
            )
        ) as backend:
            installed = device_compose if compose else (bundle / "device-packages").is_dir()
            reader_source = modules.material_source(
                intake, enabled=bool(installed and external_origin) or (intake / "devices").is_dir()
            )
            source = reader_source if installed and external_origin else None
            plan = modules.configure(backend, data, source=source, bundle=bundle)
            # Let one admitted restore finish or fail. Do not interrupt a claim or
            # image transition; unwind its owners before attempting any further work.
            for subject, state, status in rows:
                if state == "active" and status == "ready":
                    check_starting()
                    _restore(backend, subject)
            check_starting()
            from .devices import attach

            context = (
                attach(
                    bundle,
                    intake,
                    external_origin,
                    compose=compose or restricted is not None,
                    audio_route=partial(modules.audio_route, backend, plan),
                    bind="0.0.0.0:0" if compose else device_bind,
                )
                if installed and external_origin
                else nullcontext({})
            )
            with context as devices:
                check_starting()
                if reader_source is not None:

                    def admitted(operation, subject: str, argument):
                        with directory.device_admission(subject, prebound=False) as allowed:
                            if not allowed:
                                raise PermissionError("inactive account material route")
                            return operation(subject, argument)

                    async def receipt_reader(subject: str, before: int | None):
                        return await asyncio.to_thread(
                            admitted, reader_source.receipts, subject, before
                        )

                    def material_intake(subject: str):
                        live = backend.live.get(subject)
                        matches = [i for i in plan[1] if i.source is reader_source]
                        if live is None or len(matches) != 1:
                            return None
                        inbox = reader_source.account_inbox(subject)
                        if inbox is None:
                            return None
                        return matches[0].adapter.material_intake(
                            live[0].root / "spool", subject, inbox
                        )

                    def original(subject: str, request):
                        def finished(source, receipt_id):
                            intake = material_intake(subject)
                            return intake is not None and intake.material_finished(
                                source, receipt_id
                            )

                        return reader_source.originals(subject, request, finished=finished)

                    async def original_port(subject: str, request):
                        return await asyncio.to_thread(admitted, original, subject, request)

                    devices = {
                        **devices,
                        "receipt_reader": receipt_reader,
                        "original_port": original_port,
                    }
                configured = settings.model_dump() | {
                    "trusted_worker_grants": tuple(i.identifier for i in plan[1])
                }

                def make_app(*, listener_origin=None, https_origin=external_origin):
                    # Only Web changes. The device worker pins its own enrollment
                    # URL for the full activation, including while disabled.
                    if installed and https_origin != external_origin:
                        raise ValueError("device origin change requires full restart")
                    presentation = server.model_dump() | {"external_https_origin": https_origin}
                    return create_multiuser_app(
                        MultiuserSettings.model_validate(configured | {"server": presentation}),
                        site_model_policy=access,
                        listener_origin=listener_origin,
                        **devices,
                    )

                app = make_app(listener_origin=listener_origin)
                pa.write_document(active, expected)
                yield app, partial(_watch, backend, directory, data=data, plan=plan), make_app


_DRAIN_REPORT_SECONDS = 5


@contextmanager
def _watch(backend: Backend, directory: AccountDirectory, server, *, data: Path, plan):
    stop = threading.Event()
    failed = threading.Event()
    failures = []
    stage = "account-monitor"

    def stopping() -> bool:
        # Native passes the stable WebLoop, not the replaceable listener. A reload
        # must not withdraw admission. Keep the lanes alive until Web has drained.
        return stop.is_set() or server.should_exit

    def fail(exc: Exception):
        failures.append(exc.__traceback__)
        failed.set()
        server.should_exit = True

    def monitor():
        nonlocal stage
        try:
            with modules.running(backend, directory, data, plan, stopping):
                try:
                    reconcile()
                except Exception as exc:
                    # Notify Web before __exit__ waits for an admitted module.
                    fail(exc)
                finally:
                    stage = "module-drain"
        except Exception as exc:
            fail(exc)
        finally:
            # Linux PDEATHSIG follows the *thread* that launched Bubblewrap.
            # Drain its children cooperatively while that thread is still alive.
            stage = "account-close"
            try:
                backend.close()
            except Exception as exc:
                fail(exc)

    def reconcile():
        while not stop.wait(0.5):
            for subject, (_lane, owned, healthy, _) in list(backend.live.items()):
                state, status = directory.runtime_status(subject)
                if state != "active" or status not in ("pending", "ready"):
                    del backend.live[subject]
                    owned.close()
                else:
                    healthy()
            if stopping():
                continue  # Keep checking existing lanes during Web drain, but start no new ones.
            for subject, state, status in directory.runtime_snapshot():
                if stopping():
                    break
                if state == "active" and status == "ready" and subject not in backend.live:
                    _restore(backend, subject)
            if stopping():
                continue
            # Directory reads may have waited on a writer. Recheck before provisioning.
            if directory.pending_initializations() and not stopping():
                pa.reconcile_once(
                    pa.PortableConfig(backend.inventory),
                    directory,
                    backend,
                    stopping=stopping,
                )

    def inspect_runtime():
        # Owner-local, on demand. Never return subjects, credentials or exception bodies.
        import psycopg

        accounts: dict[str, int] = {
            key: 0 for key in ("uninitialized", "pending", "ready", "blocked")
        }
        for _, state, status in directory.runtime_snapshot():
            if state == "active":
                accounts[status] += 1
        try:
            with psycopg.connect(
                backend.inventory.postgres_admin_dsn.get_secret_value(),
                connect_timeout=2,
                options="-c statement_timeout=2000",
            ) as db:
                database = db.execute("SELECT 1").fetchone() == (1,)
        except psycopg.Error:
            database = False
        return accounts, database, thread.is_alive() and not failed.is_set()

    thread = threading.Thread(target=monitor, name="portable-provisioner")
    thread.start()
    try:
        yield inspect_runtime
    finally:
        stop.set()
        # Observe slow handoffs without imposing a new deadline or abandoning live owners.
        started = time.monotonic()
        reported = None
        while thread.is_alive():
            thread.join(timeout=_DRAIN_REPORT_SECONDS)
            current = stage
            if thread.is_alive() and current != reported:
                elapsed = int((time.monotonic() - started) * 1000)
                with suppress(OSError, ValueError):
                    print(f"shutdown waiting stage={current} elapsed_ms={elapsed}", file=sys.stderr)
                reported = current
        if failed.is_set():
            # Preserve the first failing location for the launcher's redacted diagnostic,
            # never the worker's exception message (which may contain account data).
            error = RuntimeError("account supervision stopped")
            raise error.with_traceback(failures[0]) from None
