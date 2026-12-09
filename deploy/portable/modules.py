"""Run opt-in, release-trusted adapters. No command comes from a public manifest."""

from __future__ import annotations

import json
import re
import threading
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import provision_accounts as pa
from ear_api.account_module_controls import AccountModuleControls
from ear_api.builtins import provider
from ear_api.managed_extensions import load_managed_catalog
from ear_api.runtime_projection import RuntimeLane
from ear_api.storage_socket import PrivateStorageRoot
from ear_module_sdk.lifecycle import ModuleContext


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


@dataclass(frozen=True, repr=False)
class Installation:
    identifier: str
    adapter: ModuleType
    options: dict
    source: ModuleType | None


def installations(config: dict, catalog, *, source: ModuleType | None):
    """Operator permission is separate from presence, account opt-in and runtime health."""
    if (
        set(config) != {"version", "modules"}
        or type(config["version"]) is not int
        or config["version"] != 1
    ):
        raise ValueError("invalid module runtime profile")
    grants = config["modules"]
    if not isinstance(grants, dict) or len(grants) > 32:
        raise ValueError("invalid module grants")
    for name, grant in grants.items():
        if (
            not isinstance(grant, dict)
            or set(grant) - {"options", "accept_new", "materials"}
            or (
                grant.get("accept_new") is not True
                or type(grant.get("materials", False)) is not bool
                or not isinstance(grant.get("options"), dict)
            )
        ):
            raise ValueError("explicit new-material authorization required")
        if name not in catalog or catalog[name].external:
            continue  # Dormant on uninstall. Never resolve Python from external packages.
        adapter = provider(name)
        if adapter is None:
            continue
        if grant.get("materials") and source is None:
            continue  # Never substitute another source or silently activate Web-only.
        yield Installation(
            name, adapter, grant["options"], source if grant.get("materials") else None
        )


class _Revoked(Exception):
    """Not an OSError: settings I/O failures are a separate failure mode."""


class ModuleHost:
    """One pass per enabled account/module in rotation. No model work under policy locks."""

    def __init__(self, backend, directory, data: Path, catalog, installed):
        self.backend, self.directory, self.data = backend, directory, data
        self.catalog, self.installed = catalog, tuple(installed)
        self.sockets = PrivateStorageRoot(backend.sockets)
        self.stop = threading.Event()
        self.active: set[tuple[str, str]] = set()
        self.status: dict[tuple[str, str], str] = {}

    def invoke(self, item: Installation, subject: str, live) -> str:
        lane = live[0]
        key = (subject, item.identifier)
        name = item.identifier
        publish = self.backend.publishers[subject].get(name)
        if (
            not publish
            or subject != lane.plan.subject
            or self.backend.live.get(subject) is not live
        ):
            return "unavailable"
        controls = AccountModuleControls(self.backend.inventory.policy_root, subject, self.catalog)
        bound = controls.bind_for_task(name)()
        if bound is None:
            return "disabled"
        item.adapter.validate(item.options)
        projection = RuntimeLane.load(lane.root / "runtime.json")
        if projection.project(catalog=self.catalog) != "projected":
            return "unavailable"
        admitted = False

        def stopping():
            return self.stop.is_set() or self.backend.live.get(subject) is not live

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
                    or (
                        policy.global_saved(name).revision != bound.global_settings.revision
                        or policy.saved(name).revision != bound.account_settings.revision
                    )
                ):
                    raise _Revoked
                yield

        def admit():
            nonlocal admitted
            if admitted or stopping():
                return False
            try:
                with fence():
                    admitted = True
            except _Revoked:
                return False
            return True

        context = ModuleContext(
            subject=subject,
            root=lane.root,
            storage_url=lane.plan.storage_url,
            storage_token=publish,
            transport=self.sockets.lane(subject, lane.plan.storage_url),
            options=item.options,
            global_settings=dict(bound.global_settings.values),
            global_revision=bound.global_settings.revision,
            account_revision=bound.account_settings.revision,
            stopping=stopping,
            admit=admit,
        )
        with self.directory.module_execution_lease(subject):
            if key not in self.active:
                with fence():
                    incoming = nullcontext(None)
                    if item.source is not None:
                        path = self.data / "devices"
                        if item.adapter.needs_first_route(context):
                            incoming = item.source.arm_inbox(path, subject)
                        else:
                            prior = item.source.account_inbox(path, subject)
                            if prior is None:
                                return "unavailable"
                            incoming = nullcontext(prior)
                    with incoming as inbox:
                        item.adapter.activate(context, inbox)
                    self.active.add(key)
            if item.source is not None:
                with fence():
                    inbox = item.source.account_inbox(self.data / "devices", subject)
                    if inbox is None:
                        return "unavailable"
                    item.adapter.receive(context, inbox)
            if stopping():
                return "stopped"
            return item.adapter.run(context)

    def supervise(self):
        while not self.stop.wait(1):
            for subject, live in self.backend.live.copy().items():
                for item in self.installed:
                    if self.stop.is_set():
                        return
                    try:
                        result = self.invoke(item, subject, live)
                    except _Revoked:
                        result = "refused"
                    except Exception:
                        # Fail closed per lane. Never log parameters, private paths or inputs.
                        result = "unavailable"
                    self.status[subject, item.identifier] = result


def _release_plan(bundle: Path, catalog, source):
    # An explicit complete release is an installation grant from its builder. Never
    # load code or executable paths from the mutable settings/extension directory.
    profile = json.loads((bundle / "module-grants.json").read_bytes())
    for grant in profile["modules"].values():
        if grant.get("materials") == "if_installed":
            grant["materials"] = source is not None
    for item in installations(profile, catalog, source=source):
        options = item.adapter.bind_release(bundle / "runtimes" / item.identifier, item.options)
        yield Installation(item.identifier, item.adapter, options, item.source)


def configure(backend, data: Path, *, source=None, bundle: Path | None = None):
    """Freeze trusted deployment grants before any account services are created."""
    profile = pa.read_document(data / "module-runtime.json")
    # An explicit site policy (including an empty allowlist) always takes precedence.
    if profile is None and (bundle is None or not (bundle / "module-grants.json").is_file()):
        return {}, ()
    catalog = load_managed_catalog(None, ())
    if profile is not None:
        candidates = installations(profile, catalog, source=source)
    else:
        assert bundle is not None
        candidates = _release_plan(bundle, catalog, source)
    installed = tuple(item for item in candidates if backend.authorize(item))
    return catalog, installed


@contextmanager
def running(backend, directory, data: Path, plan):
    catalog, installed = plan
    if not installed:
        yield None
        return
    host = ModuleHost(backend, directory, data, catalog, installed)
    thread = threading.Thread(target=host.supervise, name="portable-modules")
    thread.start()
    try:
        yield host
    finally:
        host.stop.set()
        thread.join()
