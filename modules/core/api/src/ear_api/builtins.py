"""Trusted, release-installed adapters. Neither manifests nor users supply import paths.

Only Python distributions in the host's locked environment can provide this ABI.
An external extension is always data, never imported by the API. Discovery grants
no access: callers still bind a capability and a single authorized account.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cache, partial
from importlib.metadata import EntryPoint, entry_points
from pathlib import Path
from types import MappingProxyType, ModuleType

# Selected once by the unprivileged native supervisor, before API discovery.
# Never populated from account settings or third-party extension manifests.
_native: dict[str, Path] = {}


def native_roots() -> Mapping[str, Path]:
    return MappingProxyType(_native)


def activate_native(identifier: str, root: Path) -> None:
    """Bind a release-verified processor and its assets in the same interpreter."""
    from ear_api.module_manifests import discover_installed_modules

    if _native or _installed.cache_info().currsize or provider.cache_info().currsize:
        raise ValueError("native providers must be selected before discovery")
    site = root / "site"
    # append, not addsitedir: no .pth execution or overriding host packages.
    sys.path.append(str(site))
    adapter = provider(identifier)
    if (
        adapter is None
        or not adapter.__file__
        or not Path(adapter.__file__).is_relative_to(site)
        or not callable(getattr(adapter, "run", None))
        or not callable(getattr(adapter, "mount_http", None))
    ):
        raise ValueError("native processor entry point mismatch")
    (key,) = discover_installed_modules(root)
    if key != identifier:
        raise ValueError("native processor manifest mismatch")
    _native[key] = root
    item = discover_installed_modules()[key]
    if item.manifest.metadata.category != "preprocessing" or not item.manifest.bindings:
        raise ValueError("invalid native processor")


@cache
def _installed() -> Mapping[str, EntryPoint]:
    index: dict[str, EntryPoint] = {}
    for entry in entry_points(group="ear.builtin.v1"):
        if entry.name in index or entry.attr is not None or entry.extras:
            raise ValueError("ambiguous built-in module provider")
        index[entry.name] = entry
    return MappingProxyType(index)


@cache
def provider(identifier: str) -> ModuleType | None:
    """Resolve a trusted adapter once per release; broken installs are not absence."""
    from ear_api.official_apps import active_provider

    if (standalone := active_provider(identifier)) is not None:
        return standalone
    entry = _installed().get(identifier)
    if entry is None:
        return None
    adapter = entry.load()
    if not isinstance(adapter, ModuleType):
        raise ValueError("expected module adapter")
    return adapter


@dataclass(frozen=True, slots=True)
class Capability:
    """An account-scoped, host-bound public status probe, not an execution grant."""

    configured: bool
    probe: Callable[[], bool] | None = None

    def status(self) -> tuple[bool, str]:
        if not self.configured:
            return False, "runtime_not_configured"
        if self.probe is None:
            return True, "admission_configured"
        try:
            if self.probe() is True:
                return True, "module_ready"
        except (OSError, RuntimeError, ValueError):
            pass
        return False, "runtime_not_ready"


def mount_http(app, *, catalog, enabled, bind_settings=None, **bindings) -> dict[str, Capability]:
    """Use the release's trusted entry points, never paths supplied by manifests.

    No imports from the external catalog. The routing surface is immutable until
    restart. Authorization is rechecked on the request path, not just at setup.
    """
    from ear_api.account_module_controls import STOCK_MODULES

    capabilities = {}
    for name in sorted(_installed().keys() & STOCK_MODULES):
        item = catalog.get(name)
        if item is not None and (item.external or item.manifest.metadata.category == "application"):
            continue
        module = provider(name)
        mount = getattr(module, "mount_http", None)
        if mount is None:
            continue
        # Only the trusted recording ingress needs settings to freeze its stage
        # selection at handoff. Never give adapters the multi-module binder.
        specific = {}
        if bind_settings is not None and item is not None and name == "recording_upload":
            specific["task_settings"] = bind_settings(name)
        capability = mount(app, item=item, enabled=partial(enabled, name), **specific, **bindings)
        if capability is not None:
            if not isinstance(capability, Capability):
                raise ValueError("invalid HTTP capability")
            capabilities[name] = capability
    return capabilities
