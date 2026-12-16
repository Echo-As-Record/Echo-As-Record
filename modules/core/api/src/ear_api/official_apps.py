"""Offline official applications. No directory, manifest or CLI option grants code trust.

A release pins exact archives independently. The native supervisor admits a single
snapshot before creating any account apps or serving requests. Third-party Web
extensions never enter this loader. There is no in-process install or hot reload.
"""

from __future__ import annotations

import fcntl
import hashlib
import importlib
import importlib.util
import json
import os
import re
import secrets
import stat
import sys
import tempfile
import zipimport
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType, ModuleType

from ear_api import earmod
from ear_api.application_policy import (
    ACTIVITY_APP,
    ACTIVITY_NAMESPACE,
    ACTIVITY_TOOL,
    OFFICIAL_APPLICATIONS,
    RELEASE_GRANTS,
)
from ear_api.models import load_json_object
from ear_api.module_manifests import (
    InstalledCatalog,
    InstalledModule,
    ModuleManifest,
    discover_installed_modules,
    discover_internal_modules,
)


class InstallationError(ValueError):
    """Fixed CLI diagnostics only, never include user input or file contents."""


@dataclass(frozen=True)
class Installation:
    package: earmod.Package
    path: Path
    enabled: bool

    def info(self) -> dict:
        return {
            "id": self.package.identifier,
            "version": self.package.version,
            "enabled": self.enabled,
        }

    def module(self) -> InstalledModule:
        assets = self.package.assets
        manifest = ModuleManifest.model_validate_json(assets["manifest.json"])
        files = {k: v for k, v in assets.items() if k != "manifest.json" and self.enabled}
        return InstalledModule(
            manifest,
            self.path,
            frozen_assets=MappingProxyType(files),
            trusted_application=True,
            site_disabled=not self.enabled,
        )


def _read(path: Path, limit: int, *, private: bool = False, restricted: bool = False) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise InstallationError("expected a bounded regular file")
        if restricted:
            if (info.st_uid, info.st_gid, info.st_mode, info.st_nlink) != (
                0,
                os.getgid(),
                stat.S_IFREG | 0o440,
                1,
            ):
                raise InstallationError("unsafe restricted application file")
        elif private and (info.st_mode & 0o077 or info.st_uid != os.getuid() or info.st_nlink != 1):
            raise InstallationError("unsafe private application file")
        data = stream.read(limit + 1)
        if len(data) != info.st_size:
            raise InstallationError("application file changed while reading")
        return data


def release_pins(bundle: Path) -> dict[str, str]:
    try:
        raw = _read(bundle / "official-apps.json", 16384)
    except FileNotFoundError:
        return {}
    pins = load_json_object(raw, max_bytes=16384, authority=False)
    if (
        pins.keys() - OFFICIAL_APPLICATIONS
        or any(
            not isinstance(value, str) or not re.fullmatch("[a-f0-9]{64}", value)
            for value in pins.values()
        )
        or len(set(pins.values())) != len(pins)
    ):
        raise InstallationError("invalid release application policy")
    return pins


def _verified(blob: bytes, pins: dict[str, str]) -> earmod.Package:
    digest = hashlib.sha256(blob).hexdigest()
    identity = next((name for name, pin in pins.items() if pin == digest), None)
    if identity is None:
        raise InstallationError(
            "application not approved by this release; check package and version"
        )
    package = earmod.load(blob, pins[identity])
    if package.identifier != identity:
        raise InstallationError("application identity does not match release policy")
    return package


def _slot(root: Path, key: str, enabled: bool) -> Path:
    # The activation nonce and enabled state are published by the same rename.
    # A restart retains it; disable/uninstall retires it with no account writes.
    suffix = "enabled" if enabled else "disabled"
    if enabled and key == ACTIVITY_APP:
        suffix += "." + secrets.token_hex(16)
    return root / f"{key}.{suffix}"


def _snapshot(
    root: Path, pins: dict[str, str], *, restricted: bool = False
) -> dict[str, Installation]:
    if restricted:
        info = root.lstat()
        if (
            not os.getuid()
            or os.getuid() != os.getgid()
            or (info.st_uid, info.st_gid, info.st_mode) != (0, os.getgid(), stat.S_IFDIR | 0o750)
        ):
            raise InstallationError("unsafe restricted registry or service identity")
    installed: dict[str, Installation] = {}
    for path in root.iterdir():
        if path.name.startswith(".stage-"):
            continue  # interrupted unpublished write; never an installation
        key, _, suffix = path.name.partition(".")
        enabled = (
            bool(re.fullmatch(r"enabled\.[0-9a-f]{32}", suffix))
            if key == ACTIVITY_APP
            else suffix == "enabled"
        )
        if key in installed or key not in pins or (not enabled and suffix != "disabled"):
            raise InstallationError("conflicting or unsupported application; check release version")
        blob = _read(path, earmod.MAX_ARCHIVE_BYTES, private=True, restricted=restricted)
        pkg = _verified(blob, pins)
        if key != pkg.identifier:
            raise InstallationError("application slot mismatch")
        installed[key] = Installation(pkg, path, enabled)
    return installed


def _check(items: dict[str, Installation]) -> None:
    if not items:
        return
    from ear_api.builtins import _installed

    bundled = discover_installed_modules()
    reserved = bundled.keys() | discover_internal_modules().keys() | _installed().keys()
    views = {it.manifest.frontend.view_id for it in bundled.values() if it.manifest.frontend}
    for key, item in items.items():
        if key in reserved or importlib.util.find_spec(f"ear_{key}") is not None:
            raise InstallationError("application already supplied by host")
        if item.package.worker and (
            ACTIVITY_TOOL in reserved or importlib.util.find_spec(ACTIVITY_NAMESPACE) is not None
        ):
            raise InstallationError("application worker already supplied by host")
        manifest = item.module().manifest
        front = manifest.frontend
        if not front or not front.view_id or front.view_id in views:
            raise InstallationError("conflicting application view")
        views.add(front.view_id)
        grants = RELEASE_GRANTS.get(key, {})
        if not manifest.bindings or any(
            grants.get(dep.name) != dep.version for dep in manifest.bindings.requires
        ):
            raise InstallationError("application requires unsupported release capabilities")


def _load_provider(package: earmod.Package | earmod.Worker) -> ModuleType:
    # zipimport reads the very bytes checked above, not a user-writable installation
    # path. The sealed FD lives with the interpreter for possible lazy imports. Only
    # the package's own __path__ changes; no site hooks, sys.path or pip involved.
    name = package.provider.partition(".")[0]
    fd = os.memfd_create("ear-application", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(package.wheel)
        # Linux UAPI (x86-64 and aarch64); the standalone Python build does not
        # export these fcntl constants. Require all four seals or abort startup.
        add_seals = 1033
        seal_seal, shrink, grow, write = 1, 2, 4, 8
        fcntl.fcntl(fd, add_seals, seal_seal | shrink | grow | write)
        loader = zipimport.zipimporter(f"/proc/self/fd/{fd}")
        spec = loader.find_spec(name)
        if spec is None:
            raise InstallationError("missing application namespace")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        loader.exec_module(module)
        provider = importlib.import_module(package.provider)
        if isinstance(package, earmod.Worker):
            if (
                not all(
                    callable(getattr(provider, hook, None))
                    for hook in (
                        "run",
                        "transcript_tasks",
                        "saved_extract",
                        "bind_release",
                        "validate",
                    )
                )
                or getattr(provider, "CONFIRMED_REQUEST_ONLY", None) is not True
            ):
                raise InstallationError("invalid application worker")
        elif not callable(getattr(provider, "mount_queries", None)):
            raise InstallationError("invalid application provider")
        return provider
    except BaseException:
        os.close(fd)
        raise


def _import(package: earmod.Package) -> None:
    """Offline preflight only. Missing optional gateway must not prevent reading."""
    _load_provider(package)
    if package.worker and importlib.util.find_spec("ear_llm_gateway") is not None:
        _load_provider(package.worker)


_catalog: InstalledCatalog = MappingProxyType({})
_standalone: frozenset[str] = frozenset()
_worker: earmod.Worker | None = None
_providers: dict[str, ModuleType] = {}


def active_catalog() -> InstalledCatalog:
    return _catalog


def active_provider(key: str) -> ModuleType | None:
    if key == ACTIVITY_TOOL and _worker is not None and key not in _providers:
        _providers[key] = _load_provider(_worker)
    return _providers.get(key)


def separate_activity() -> bool:
    """Also true before first install and after removal, for legacy admission."""
    return ACTIVITY_APP in _standalone


def active_worker(key: str) -> InstalledModule | None:
    """Look up only for an independently authorized runtime; never a Web module."""
    if (
        key != ACTIVITY_TOOL
        or _worker is None
        or importlib.util.find_spec("ear_llm_gateway") is None
    ):
        return None
    slot = _catalog[ACTIVITY_APP].directory
    return InstalledModule(_worker.manifest, slot, activation_id=slot.suffix[1:])


def restricted_preflight(root: Path, bundle: Path, action: str, key: str) -> None:
    """Unprivileged, short-lived verifier. Never writes the operator's registry."""
    pins = release_pins(bundle)
    items = _snapshot(root, pins, restricted=True)
    if action == "install":
        package = _verified(sys.stdin.buffer.read(earmod.MAX_ARCHIVE_BYTES + 1), pins)
        if package.identifier != key or key in items:
            raise InstallationError("invalid or duplicate application")
        _check({**items, key: Installation(package, root / f"{key}.disabled", False)})
    elif action == "list":
        print(json.dumps([items[name].info() for name in sorted(items)]))
    elif key not in items:
        raise InstallationError("application not installed")
    elif action == "info":
        print(json.dumps(items[key].info()))
    elif action == "enable":
        _check(items)
        _import(items[key].package)
    elif action not in {"disable", "uninstall"}:
        raise InstallationError("unknown module operation")


def activate(root: Path | None, bundle: Path, *, restricted: bool = False) -> None:
    """Native startup only, after acquiring exclusive instance ownership."""
    global _catalog, _standalone, _worker
    if _catalog or _standalone:
        raise InstallationError("application snapshot already selected")
    pins = release_pins(bundle)
    items = _snapshot(root, pins, restricted=restricted) if root is not None else {}
    _check(items)
    providers = {k: _load_provider(it.package) for k, it in items.items() if it.enabled}
    _catalog = MappingProxyType({k: it.module() for k, it in items.items()})
    _providers.update(providers)
    _standalone = frozenset(pins)
    if ACTIVITY_APP in providers:
        _worker = items[ACTIVITY_APP].package.worker


def manage(root: Path, bundle: Path, action: str, target: str | None) -> str:
    """Run under supervisor operation lock; mutations also hold instance ownership."""
    pins = release_pins(bundle)
    items = _snapshot(root, pins)
    if action == "list":
        return json.dumps([items[key].info() for key in sorted(items)])
    if not target:
        raise InstallationError("missing application name or archive")
    if action == "install":
        blob = _read(Path(target), earmod.MAX_ARCHIVE_BYTES)
        package = _verified(blob, pins)
        key = package.identifier
        if key in items:
            raise InstallationError("application already installed")
        item = Installation(package, root / f"{key}.disabled", False)
        _check({**items, key: item})
        with tempfile.TemporaryDirectory(dir=root, prefix=".stage-") as staging:
            candidate = Path(staging) / "package"
            with candidate.open("xb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(blob)
                stream.flush()
                os.fsync(stream.fileno())
            # Publish the entire registry entry at once, under the instance lock.
            candidate.replace(item.path)
    else:
        if target not in items:
            raise InstallationError("application not installed")
        item = items[target]
        if action == "info":
            return json.dumps(item.info())
        if action == "uninstall":
            item.path.unlink()
        elif action in {"enable", "disable"}:
            if action == "enable":
                _check(items)
                _import(item.package)  # fail before publishing an incompatible provider
            if item.enabled != (action == "enable"):
                item.path.replace(_slot(root, target, action == "enable"))
        else:
            raise InstallationError("unknown module operation")
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return f"{action}: {item.package.identifier} {item.package.version}"
