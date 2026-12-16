"""Run opt-in, release-trusted adapters. No command comes from a public manifest."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable, Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import Protocol

import provision_accounts as pa
from ear_api.account_module_controls import AccountModuleControls
from ear_api.application_policy import ACTIVITY_SERVICES, ACTIVITY_TOOL
from ear_api.builtins import provider
from ear_api.managed_extensions import load_managed_catalog
from ear_api.module_manifests import discover_internal_modules
from ear_api.official_apps import separate_activity
from ear_api.runtime_projection import RuntimeLane
from ear_api.storage_socket import PrivateStorageRoot
from ear_module_sdk.bindings import Bindings, MissingCapability, Service, resolve_bindings
from ear_module_sdk.lifecycle import ModuleContext, ServiceContext
from ear_module_sdk.module_contract import MaterialFormat, Preprocessing


def query_grants(data: Path) -> dict:
    """Optional full replacement of published application read ceilings. Empty means deny all."""
    doc = pa.read_document(data / "application-grants.json")
    if doc is None:
        return {}
    if (
        set(doc) != {"version", "applications"}
        or type(doc["version"]) is not int
        or doc["version"] != 1
        or not isinstance(doc["applications"], dict)
    ):
        raise ValueError("invalid application query policy")
    return {"application_query_grants": doc["applications"]}


def extension_snapshot(data: Path) -> dict:
    """A release directory plus an independent operator allowlist, never executable code."""
    from ear_api.interaction_paths import require_private_settings_root

    grant = pa.read_document(data / "module-installations.json")
    if grant is None:
        return {}
    if (
        set(grant) != {"version", "release", "grants"}
        or type(grant["version"]) is not int
        or grant["version"] != 1
        or not isinstance(grant["release"], str)
        or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", grant["release"])
        or not isinstance(grant["grants"], list)
    ):
        raise ValueError("invalid module installation snapshot")
    release = data / "extensions" / grant["release"]
    require_private_settings_root(release.parent)
    require_private_settings_root(release)
    # The existing managed catalog independently checks identity, dependencies,
    # the production allowlist, owner/mode, and every byte of the frozen assets.
    return {"managed_modules_directory": release, "managed_module_grants": grant["grants"]}


class MaterialSource(Protocol):
    def arm_inbox(self, subject: str): ...
    def account_inbox(self, subject: str): ...


@dataclass(frozen=True, repr=False)
class Installation:
    identifier: str
    adapter: ModuleType
    options: dict
    source: MaterialSource | None
    declaration: Bindings
    granted: Mapping[str, int]
    exports: Mapping[str, int] = field(default_factory=dict)


def material_source(data: Path, *, enabled: bool):
    """Trusted core source, explicitly installed by the device assembly. No external imports."""
    if not enabled:
        return None
    offers = [
        key
        for key, m in discover_internal_modules().items()
        if m.bindings and Service(name="material.recording_audio", version=1) in m.bindings.provides
    ]
    if len(offers) > 1:
        raise ValueError("ambiguous recording material route")
    impl = provider(offers[0]) if offers else None
    return impl.bind_material_source(data) if impl else None


def installations(config: dict, catalog, *, source):
    """An independent operator/release grant; manifests cannot issue these rights."""
    if (
        set(config) != {"version", "modules"}
        or type(config["version"]) is not int
        or config["version"] not in (1, 2)
    ):
        raise ValueError("invalid module runtime profile")
    grants = config["modules"]
    if not isinstance(grants, dict) or len(grants) > 32:
        raise ValueError("invalid module grants")
    legacy = config["version"] == 1
    for name, grant in grants.items():
        if (
            not re.fullmatch(r"[a-z][a-z0-9_]{0,54}", name)
            or not isinstance(grant, dict)
            or set(grant)
            - (
                {"options", "accept_new", "materials"}
                if legacy
                else {"options", "accept_new", "materials", "services", "exports"}
            )
            or grant.get("accept_new") is not True
            or type(grant.get("materials", False)) is not bool
            or not isinstance(grant.get("options"), dict)
        ):
            raise ValueError("explicit new-work authorization required")
        if legacy:
            # v1 authorized ONLY this historical publisher. Never reinterpret an inert
            # old entry as a permission for a newly installed worker.
            if name != "recording_upload":
                continue
            services = {"storage.recording_publish": 1}
            if grant.get("materials"):
                services["material.recording_audio"] = 1
        else:
            services = grant.get("services")
            if not isinstance(services, dict) or len(services) > 32:
                raise ValueError("explicit service grants required")
            for key, version in services.items():
                Service(name=key, version=version)
            if bool(grant.get("materials")) != ("material.recording_audio" in services):
                raise ValueError("material routing and service authorization disagree")
        exports = grant.get("exports", {})
        if not isinstance(exports, dict) or len(exports) > 32:
            raise ValueError("invalid service exports")
        for key, version in exports.items():
            Service(name=key, version=version)
            # Prevent an application from impersonating host services or another package.
            if not key.startswith(name + ".") or name in {"storage", "model", "query", "material"}:
                raise ValueError("service outside module namespace")
        if name not in catalog or catalog[name].external:
            continue
        adapter = provider(name)
        declaration = catalog[name].manifest.bindings
        if (
            adapter is None
            or declaration is None
            or not (callable(getattr(adapter, "run", None)) or exports)
        ):
            continue
        requested = {spec.name: spec.version for spec in declaration.requires}
        if any(requested.get(k) != v for k, v in services.items()):
            raise ValueError("grant not requested at the approved version")
        offered = {spec.name: spec.version for spec in declaration.provides}
        if any(offered.get(k) != v for k, v in exports.items()) or (
            exports and not callable(getattr(adapter, "call_service", None))
        ):
            raise ValueError("unimplemented or undeclared service export")
        if grant.get("materials"):
            contract = catalog[name].manifest.contract
            if (
                not isinstance(contract, Preprocessing)
                or MaterialFormat(kind="recording_audio", version=1)
                not in contract.accepts_materials
                or not all(
                    callable(getattr(adapter, k, None))
                    for k in ("receive", "activate", "needs_first_route")
                )
            ):
                raise ValueError("source requires a compatible material worker")
        if grant.get("materials") and source is None:
            continue  # Explicitly required route must not degrade to Web-only.
        if catalog[name].activation_id is not None:
            # Site grants bypass bind_release. Do not advertise a manual action
            # with an unusable evidence profile or strand a new confirmation.
            try:
                adapter.validate(grant["options"])
            except ValueError:
                continue
        yield Installation(
            name,
            adapter,
            grant["options"],
            source if grant.get("materials") else None,
            declaration,
            MappingProxyType(dict(services)),
            MappingProxyType(dict(exports)),
        )


def audio_route(backend, plan, subject: str) -> str:
    """Resolve the account's activation and switches, never its model or tokens."""
    catalog, installed = plan
    matches = [i for i in installed if i.source is not None]
    if not matches:
        return "originals"
    if len(matches) != 1:
        raise ValueError("ambiguous material receiver")
    item = matches[0]
    live = backend.live.get(subject)
    if live is None or live[0].plan.subject != subject:
        raise _Revoked
    controls = AccountModuleControls(backend.inventory.policy_root, subject, catalog)
    bound = controls.bind_for_task(item.identifier)()
    if bound is None:
        return "originals"
    return item.adapter.audio_route(
        live[0].root / "spool", subject, item.options, bound.global_settings.values
    )


class _Revoked(Exception):
    """Not an OSError: settings I/O failures are a separate failure mode."""


class ModuleHost:
    """One pass per enabled account/module in rotation. No model work under policy locks."""

    def __init__(
        self,
        backend,
        directory,
        data: Path,
        catalog,
        installed,
        *,
        stopping: Callable[[], bool] = lambda: False,
    ):
        self.backend, self.directory, self.data = backend, directory, data
        self.catalog, self.installed = catalog, tuple(installed)
        self.sockets = PrivateStorageRoot(backend.sockets)
        self.stop = threading.Event()
        self._owner_stopping = stopping
        self.active: set[tuple[str, str]] = set()
        self.status: dict[tuple[str, str], str] = {}

    def _stopping(self) -> bool:
        # Admission closes at stop intent, even while Web or account checks drain.
        return self.stop.is_set() or self._owner_stopping()

    def invoke(self, item: Installation, subject: str, live) -> str:
        lane = live[0]
        key = (subject, item.identifier)
        name = item.identifier
        if subject != lane.plan.subject or self.backend.live.get(subject) is not live:
            return "unavailable"
        controls = AccountModuleControls(self.backend.inventory.policy_root, subject, self.catalog)
        bound = controls.bind_for_task(name)()
        if bound is None:
            return "disabled"
        validate = getattr(item.adapter, "validate", None)
        if validate is not None:
            validate(item.options)
        elif item.options:
            return "unavailable"
        confirmed_only = bool(getattr(item.adapter, "CONFIRMED_REQUEST_ONLY", False))
        request_ids = controls.confirmed_requests(name, bound)
        request_id = request_ids[-1] if request_ids else None
        if confirmed_only and not request_ids:
            return "idle"  # Do not open Storage or inspect history without an explicit task.
        if getattr(item.adapter, "NEEDS_POLICY_PROJECTION", False):
            projection = RuntimeLane.load(lane.root / "runtime.json")
            if projection.project(catalog=self.catalog) != "projected":
                return "unavailable"
        required_suppliers = {}
        admitted = False

        def stopping():
            return self._stopping() or self.backend.live.get(subject) is not live

        @contextmanager
        def fence():
            gate = (
                self.directory.device_admission(subject, prebound=False)
                if item.source is not None
                else self.directory.runtime_admission(subject)
            )
            with gate as allowed, controls.admission() as policy:
                if (
                    not allowed
                    or stopping()
                    or not policy.enabled(name)
                    or any(
                        not policy.enabled(k)
                        or (policy.global_saved(k).revision, policy.saved(k).revision) != rev
                        for k, rev in required_suppliers.items()
                    )
                    or (
                        policy.global_saved(name).revision != bound.global_settings.revision
                        or policy.saved(name).revision != bound.account_settings.revision
                    )
                ):
                    raise _Revoked
                # Policy reads can block; stop intent is independent of these locks.
                if stopping():
                    raise _Revoked
                yield

        def authorized():
            try:
                with fence():
                    return True
            except _Revoked:
                return False

        def admit():
            nonlocal admitted
            if admitted or not authorized():
                return False
            admitted = True
            return True

        with self.directory.module_execution_lease(subject), ExitStack() as resources:
            if not authorized():
                return "refused"
            ports = self.backend.ports(item, lane, self.sockets, resources)
            available = dict.fromkeys(ports, 1)
            for supply in self.installed:
                for service, version in supply.exports.items():
                    if item.granted.get(service) != version:
                        continue
                    port = self._service(
                        supply, service, version, subject, controls, authorized, resources, lane
                    )
                    if port is not None:
                        fn, settings = port
                        ports[service], available[service] = fn, version
                        if any(
                            r.name == service and not r.optional for r in item.declaration.requires
                        ):
                            required_suppliers[supply.identifier] = (
                                settings.global_settings.revision,
                                settings.account_settings.revision,
                            )
            if item.source is not None:
                available["material.recording_audio"] = 1

                def read_original(source, receipt_id, digest, size, output):
                    # Bind the subject and target on the host. No database handle,
                    # arbitrary source path or write capability goes to the model.
                    with self.directory.device_admission(subject, prebound=False) as allowed:
                        if not allowed or stopping():
                            raise _Revoked
                        origin = item.source.account_inbox(subject)
                        if origin is None:
                            raise _Revoked
                        origin.copy_reference("speech", source, receipt_id, digest, size, output)

                ports["material.recording_audio"] = read_original
            try:
                selected = resolve_bindings(
                    item.declaration, granted=item.granted, available=available
                )
            except MissingCapability:
                return "unavailable"
            private = pa.child_directory(pa.child_directory(lane.root, "modules"), name)
            context = ModuleContext(
                subject=subject,
                module_id=name,
                root=private,
                capabilities=MappingProxyType({k: ports[k] for k in selected if k in ports}),
                options=item.options,
                global_settings=dict(bound.global_settings.values),
                account_settings=dict(bound.account_settings.values),
                global_revision=bound.global_settings.revision,
                account_revision=bound.account_settings.revision,
                stopping=stopping,
                admit=admit,
                authorized=authorized,
                request_id=request_id,
            )
            if key not in self.active and hasattr(item.adapter, "activate"):
                with fence():
                    incoming = nullcontext(None)
                    if item.source is not None:
                        if item.adapter.needs_first_route(context):
                            incoming = item.source.arm_inbox(subject)
                        else:
                            prior = item.source.account_inbox(subject)
                            if prior is None:
                                return "unavailable"
                            incoming = nullcontext(prior)
                    with incoming as inbox:
                        item.adapter.activate(context, inbox)
                    self.active.add(key)
            if item.source is not None:
                with fence():
                    inbox = item.source.account_inbox(subject)
                    if inbox is None:
                        return "unavailable"
                    item.adapter.receive(context, inbox)
            if stopping():
                return "stopped"
            if not confirmed_only:
                return item.adapter.run(context)
            outcome = "idle"
            last_non_idle: str | None = None
            for fid in request_ids:
                if stopping():
                    return "stopped"
                job_admitted = False

                def job_admit() -> bool:
                    nonlocal job_admitted
                    if job_admitted or not authorized():
                        return False
                    job_admitted = True
                    return True

                outcome = item.adapter.run(replace(context, request_id=fid, admit=job_admit))
                if outcome in {"processed", "stopped", "disabled"}:
                    return outcome
                if outcome != "idle":
                    if not authorized():
                        return outcome
                    last_non_idle = outcome
            return last_non_idle or outcome

    def _service(self, supplier, service, version, subject, controls, consumer_ok, resources, lane):
        """Task-lifetime synchronous call, never an endpoint into a provider's queue or files."""
        settings = controls.bind_for_task(supplier.identifier)()
        # This in-process service ABI exposes only private state and settings. Do
        # not advertise a callable when its own required ports cannot be supplied.
        if settings is None or any(not r.optional for r in supplier.declaration.requires):
            return None
        active = True

        def expire():
            nonlocal active
            active = False

        resources.callback(expire)

        def call(request):
            if (
                not active
                or not consumer_ok()
                or controls.bind_for_task(supplier.identifier)() != settings
            ):
                raise MissingCapability(service)
            # The service executes under its own logical principal, not the consumer's
            # publishing identity. This minimal service ABI carries no ambient Storage or network.
            private = pa.child_directory(
                pa.child_directory(lane.root, "modules"), supplier.identifier
            )
            scope = ServiceContext(
                subject,
                supplier.identifier,
                private,
                settings.global_settings.values,
                settings.account_settings.values,
            )
            return supplier.adapter.call_service(scope, service, version, request)

        return call, settings

    def supervise(self):
        while not self.stop.wait(1):
            for subject, live in self.backend.live.copy().items():
                for item in self.installed:
                    if not callable(getattr(item.adapter, "run", None)):
                        continue  # A service-only registration is not a scheduled job.
                    if self._stopping():
                        return
                    try:
                        result = self.invoke(item, subject, live)
                    except _Revoked:
                        result = "refused"
                    except Exception:
                        # Fail closed per lane. Never log parameters, private paths or inputs.
                        result = "unavailable"
                    self.status[subject, item.identifier] = result


def _release_plan(bundle: Path, catalog, source, profile=None):
    # An explicit complete release is an installation grant from its builder. Never
    # load code or executable paths from the mutable settings/extension directory.
    if profile is None:
        profile = json.loads((bundle / "module-grants.json").read_bytes())
    for grant in profile["modules"].values():
        if grant.get("materials") == "if_installed":
            grant["materials"] = source is not None
            if profile["version"] == 2 and source is None:
                grant["services"].pop("material.recording_audio", None)
    from ear_api.builtins import native_roots

    for item in installations(profile, catalog, source=source):
        bind = getattr(item.adapter, "bind_release", None)
        root = native_roots().get(item.identifier, bundle)
        options = bind(root / "runtimes" / item.identifier, item.options) if bind else item.options
        yield replace(item, options=options)


def configure(backend, data: Path, *, source=None, bundle: Path | None = None):
    """Freeze trusted deployment grants before any account services are created."""
    profile = pa.read_document(data / "module-runtime.json")
    # An explicit site policy (including an empty allowlist) always takes precedence.
    if profile is None and (bundle is None or not (bundle / "module-grants.json").is_file()):
        return {}, ()
    snapshot = (
        profile if profile is not None else json.loads((bundle / "module-grants.json").read_bytes())
    )
    workers = snapshot.get("modules", {})
    approved = set(workers) if isinstance(workers, dict) else set()
    if separate_activity() and ACTIVITY_TOOL in approved:
        # A partial or legacy grant is not permission to import the optional
        # worker or publish a manual submit action. Validate grants below as usual.
        grant = workers[ACTIVITY_TOOL]
        if not (
            snapshot.get("version") == 2
            and isinstance(grant, dict)
            and grant.get("accept_new") is True
            and grant.get("services") == ACTIVITY_SERVICES
        ):
            approved.remove(ACTIVITY_TOOL)
    catalog = load_managed_catalog(None, (), workers=approved)
    if profile is not None:
        candidates = installations(profile, catalog, source=source)
    else:
        assert bundle is not None
        candidates = _release_plan(bundle, catalog, source, snapshot)
    installed = tuple(item for item in candidates if backend.authorize(item))
    return catalog, installed


@contextmanager
def running(backend, directory, data: Path, plan, stopping: Callable[[], bool]):
    catalog, installed = plan
    if not installed:
        yield None
        return
    host = ModuleHost(backend, directory, data, catalog, installed, stopping=stopping)
    thread = threading.Thread(target=host.supervise, name="portable-modules")
    thread.start()
    try:
        yield host
    finally:
        host.stop.set()
        thread.join()
