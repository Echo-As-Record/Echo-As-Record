"""Explicit, deployment-approved package snapshot for production multiuser lanes."""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

from ear_api.account_module_controls import STOCK_MODULES
from ear_api.builtins import provider
from ear_api.interaction_paths import _directory
from ear_api.module_manifests import (
    InstalledCatalog,
    InstalledModule,
    discover_installed_modules,
    discover_internal_modules,
)
from ear_api.official_apps import active_worker


def _trusted(info: os.stat_result) -> bool:
    return info.st_uid in (0, os.geteuid()) and not info.st_mode & 0o022


def load_managed_catalog(
    directory: Path | None,
    grants: Iterable[str],
    *,
    workers: Iterable[str] = (),
    applications: Iterable[str] = (),
) -> InstalledCatalog:
    """An absent package is unavailable, not permission to drop the remaining catalog."""
    authorized = frozenset(grants)
    if directory is not None:
        with _directory(directory, trusted_parents=True) as root:
            if not _trusted(os.fstat(root)):
                raise ValueError("untrusted managed module install root")
            for child in directory.iterdir():
                if not child.is_dir() or child.is_symlink() or not _trusted(child.stat()):
                    raise ValueError("untrusted managed package directory")
                manifest = child / "manifest.json"
                if manifest.is_symlink() or not _trusted(manifest.stat()):
                    raise ValueError("untrusted managed manifest")
    catalog = discover_installed_modules(external_dir=directory)
    result = {k: v for k, v in catalog.items() if k in STOCK_MODULES and not v.external}
    approved_workers = frozenset(workers)
    if approved_workers:
        internal = discover_internal_modules()
        for key in sorted(approved_workers):
            item = catalog.get(key) or active_worker(key)
            manifest = internal.get(key)
            if item is None and manifest is not None and manifest.metadata.category == "extraction":
                # Internal registrations never serve assets or accept external replacements.
                item = InstalledModule(manifest, Path(__file__).parent)
            if (
                item is not None
                and not item.external
                and item.manifest.bindings is not None
                and any(
                    callable(getattr(provider(key), hook, None)) for hook in ("run", "call_service")
                )
            ):
                result[key] = replace(item, trusted_worker=True)
    for key in applications:
        item = catalog.get(key)
        if (
            item is not None
            and not item.external
            and item.manifest.metadata.category == "application"
            and item.manifest.bindings
            and callable(getattr(provider(key), "mount_queries", None))
        ):
            result[key] = replace(result.get(key, item), trusted_application=True)
    total = 0
    for key, module in catalog.items():
        if key in result or key not in authorized:
            continue
        # New bundled packages and externally installed packages use the same extension
        # lane. Only prewired stock modules inherit host policy grants.
        module.validate_extension_identity()
        assets: dict[str, bytes] = {}
        for name in module.declared_assets:
            path = module.asset_file(name)
            if path is None:
                raise ValueError("missing managed module asset")
            with path.open("rb") as stream:
                info = os.fstat(stream.fileno())
                if not _trusted(info) or info.st_nlink != 1 or info.st_size > 1024 * 1024:
                    raise ValueError("unsafe managed module asset")
                data = stream.read(1024 * 1024 + 1)
                if len(data) != info.st_size:
                    raise ValueError("unstable managed module asset")
            total += len(data)
            if total > 8 * 1024 * 1024:
                raise ValueError("managed assets exceed snapshot budget")
            assets[name] = data
        result[key] = replace(module, external=True, frozen_assets=MappingProxyType(assets))
    visited: set[str] = set()

    def visit(k: str, stack: set[str]) -> None:
        if k in stack:
            raise ValueError("cyclic managed module dependency")
        if k in visited or k not in result:
            return
        for dep in result[k].manifest.requires:
            visit(dep, stack | {k})
        visited.add(k)

    for key in result:
        visit(key, set())
    return MappingProxyType(dict(sorted(result.items())))
