"""Presentation from trusted server-installed packages, never a source of authority."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from ear_module_sdk.module_contract import (
    ControlField as ControlField,
)
from ear_module_sdk.module_contract import (
    InternalManifest,
)
from ear_module_sdk.module_contract import (
    ModuleFrontend as ModuleFrontend,
)
from ear_module_sdk.module_contract import (
    ModuleInteraction as ModuleInteraction,
)
from ear_module_sdk.module_contract import (
    ModuleManifest as ModuleManifest,
)
from ear_module_sdk.module_contract import (
    ModuleMetadata as ModuleMetadata,
)
from pydantic import ValidationError

from ear_api.models import load_json_object
from ear_api.module_web_paths import (
    MODULE_ID,
    PACKAGED_INTERNAL,
    PACKAGED_WEB,
    RETIRED_MODULES,
    SETTINGS_BASENAME,
    WebCategory,
    internal_directories,
    regular_file,
    source_modules_root,
    web_directories,
)

_PACKAGE_DIR = Path(__file__).parent
_MAX_MODULES = 32
_MAX_MANIFEST_BYTES = 16 * 1024
_EXTERNAL_ID = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")
_RESERVED_IDS = frozenset(
    {
        "activity",
        "adapter",
        "api",
        "attribution",
        "dependency",
        "extraction",
        "gateway",
        "geo_adapter",
        "habit",
        "ingest",
        "llm_gateway",
        "location",
        "location_attribution",
        "materials",
        "recording",
        "recording_attribution",
        "results",
        "storage",
    }
)


@dataclass(frozen=True)
class InstalledModule:
    manifest: ModuleManifest | InternalManifest
    directory: Path
    external: bool = False
    frozen_assets: Mapping[str, bytes] | None = None
    trusted_worker: bool = False
    trusted_application: bool = False
    site_disabled: bool = False
    activation_id: str | None = None  # trusted standalone worker generation, never manifest data

    def validate_extension_identity(self) -> None:
        m = self.manifest
        if (
            m.api_version not in (1, 2)
            or m.metadata.category == "client_support"
            or m.metadata.id in _RESERVED_IDS
            or m.metadata.id in RETIRED_MODULES
            or not _EXTERNAL_ID.fullmatch(m.metadata.id)
            or (m.frontend is not None and (m.frontend.home or m.frontend.path is not None))
        ):
            raise ValueError(f"invalid external module manifest: {m.metadata.id}")

    @property
    def has_system_fields(self) -> bool:
        return any(field.scope == "system" for field in self.manifest.settings.fields.values())

    @property
    def declared_assets(self) -> tuple[str, ...]:
        frontend = self.manifest.frontend
        if frontend is None:
            return ()
        return (*(frontend.assets or ()), *(frontend.settings.assets if frontend.settings else ()))

    def asset_file(self, filename: str) -> Path | None:
        if filename not in self.declared_assets:
            return None
        path = self.directory / filename
        return path if regular_file(path) else None

    def web_view(self) -> dict | None:
        frontend = self.manifest.frontend
        if (
            frontend is None
            or frontend.view_id is None
            or not frontend.assets
            or (
                self.frozen_assets is None
                and any(self.asset_file(name) is None for name in frontend.assets)
            )
        ):
            return None
        presentation = frontend.business_presentation()
        if frontend.rail_icon is not None:
            presentation["rail_icon"] = frontend.rail_icon
        return {
            "id": self.manifest.metadata.id,
            "category": self.manifest.metadata.category,
            "frontend": presentation,
            **({"system_settings": True} if self.has_system_fields else {}),
        }

    def settings_item(self) -> dict | None:
        frontend = self.manifest.frontend
        settings = frontend.settings if frontend else None
        if settings is None or any(self.asset_file(name) is None for name in settings.assets):
            return None
        module_id = self.manifest.metadata.id
        return {
            "id": f"settings-{module_id}",
            "module_id": module_id,
            "label": settings.label,
            "assets": settings.assets,
        }


InstalledCatalog = Mapping[str, InstalledModule]


def discover_internal_modules(package_dir: Path | None = None) -> Mapping[str, InternalManifest]:
    """Trusted inventory; inclusion by itself never enables a service or account control."""
    root = (_PACKAGE_DIR if package_dir is None else package_dir).resolve(strict=True)
    result: dict[str, InternalManifest] = {}
    for directory in (root / PACKAGED_INTERNAL, source_modules_root(root)):
        if directory is None:
            continue
        for child, key, category in internal_directories(directory):
            with (child / "manifest.json").open("rb") as stream:
                raw = stream.read(_MAX_MANIFEST_BYTES + 1)
            data = load_json_object(raw, max_bytes=_MAX_MANIFEST_BYTES, authority=False)
            internal = InternalManifest.model_validate(data)
            if (
                key != internal.metadata.id
                or category != internal.metadata.category
                or key in result
            ):
                raise ValueError(f"invalid internal module identity: {key}")
            result[key] = internal
    return MappingProxyType(result)


def _manifest_paths(package_dir: Path) -> Iterator[tuple[Path, str, WebCategory | None]]:
    installed = package_dir / "installed_modules"
    if installed.is_symlink() or (installed.exists() and not installed.is_dir()):
        raise ValueError("unsafe installed_modules directory")
    if installed.is_dir():
        for directory in installed.iterdir():
            if (
                re.fullmatch(MODULE_ID, directory.name)
                and directory.name not in RETIRED_MODULES
                and not directory.is_symlink()
                and directory.is_dir()
            ):
                yield directory / "manifest.json", directory.name, None
    for directory in (package_dir / PACKAGED_WEB, source_modules_root(package_dir)):
        if directory is not None:
            for web, module_id, category in web_directories(directory):
                yield web / "manifest.json", module_id, category


def _external_manifests(directory: Path) -> Iterator[tuple[Path, str]]:
    if not directory.is_absolute() or directory.resolve(strict=True) != directory:
        raise ValueError("external module root must be canonical")
    if not directory.is_dir():
        raise ValueError("external module root must be a directory")
    for child in directory.iterdir():
        if not _EXTERNAL_ID.fullmatch(child.name) or len(child.name) > 55:
            continue
        if child.is_symlink():
            raise ValueError("unsafe external module directory")
        if child.is_dir():
            yield child / "manifest.json", child.name


def discover_installed_modules(
    package_dir: Path | None = None, *, external_dir: Path | None = None
) -> InstalledCatalog:
    """Load one bounded, validated catalog snapshot when the API app is constructed."""
    root = (_PACKAGE_DIR if package_dir is None else package_dir).resolve(strict=True)
    internal_ids = discover_internal_modules(root).keys()
    modules: dict[str, InstalledModule] = {}
    views: set[str] = set()

    def manifests() -> Iterator[tuple[Path, str, WebCategory | None, bool]]:
        for path, module_id, category in _manifest_paths(root):
            yield path, module_id, category, False
        if package_dir is None:
            from ear_api.builtins import native_roots

            for native in native_roots().values():
                for path, module_id, category in _manifest_paths(native):
                    yield path, module_id, category, False
        if external_dir is not None:
            for path, module_id in _external_manifests(external_dir):
                yield path, module_id, None, True

    for path, expected_id, expected_category, external in manifests():
        if not external and not path.exists() and not path.is_symlink():
            continue
        if len(modules) >= _MAX_MODULES:
            raise ValueError("too many installed module manifests")
        if not regular_file(path):
            raise ValueError(f"unsafe module manifest: {expected_id}")
        try:
            with path.open("rb") as stream:
                raw = stream.read(_MAX_MANIFEST_BYTES + 1).decode("utf-8")
            data = load_json_object(raw, max_bytes=_MAX_MANIFEST_BYTES, authority=False)
            if "settings_file" in data:
                name = data.pop("settings_file")
                if (
                    "settings" in data
                    or not isinstance(name, str)
                    or not re.fullmatch(SETTINGS_BASENAME, name)
                    or name == "manifest.json"
                    or not regular_file(path.parent / name)
                ):
                    raise ValueError("invalid package settings file")
                with (path.parent / name).open("rb") as stream:
                    info = os.fstat(stream.fileno())
                    if external and (
                        info.st_uid not in (0, os.geteuid())
                        or info.st_mode & 0o022
                        or info.st_nlink != 1
                    ):
                        raise ValueError("untrusted package settings file")
                    settings = stream.read(_MAX_MANIFEST_BYTES + 1).decode("utf-8")
                data["settings"] = load_json_object(
                    settings, max_bytes=_MAX_MANIFEST_BYTES, authority=False
                )
            manifest = ModuleManifest.model_validate(data)
        except ValidationError as exc:
            # Report which declaration to repair, never the field value, arbitrary key,
            # or frontend text. A root validator may fail before Pydantic gives a location.
            sections = {
                str(err["loc"][0])
                for err in exc.errors(include_input=False, include_context=False)
                if err["loc"] and err["loc"][0] in ModuleManifest.model_fields
            }
            detail = ", ".join(sorted(sections)) or "check metadata, settings and category contract"
            raise ValueError(f"invalid module manifest: {expected_id} ({detail})") from None
        except (OSError, ValueError):
            raise ValueError(f"invalid module manifest: {expected_id}") from None
        module_id = manifest.metadata.id
        installed = InstalledModule(manifest, path.parent, external=external)
        if external:
            installed.validate_extension_identity()
        if module_id in internal_ids:
            raise ValueError(f"reserved internal module id: {module_id}")
        if module_id in modules:
            raise ValueError(f"duplicate module id: {module_id}")
        view_id = manifest.frontend.view_id if manifest.frontend else None
        if view_id is not None:
            if view_id in views:
                raise ValueError(f"duplicate module view id: {view_id}")
            views.add(view_id)
        if module_id != expected_id:
            raise ValueError(f"module id does not match installed directory: {expected_id}")
        if expected_category is not None and manifest.metadata.category != expected_category:
            raise ValueError(f"module category does not match installed directory: {expected_id}")
        if any(installed.asset_file(name) is None for name in installed.declared_assets):
            raise ValueError(f"unsafe or missing asset in module: {module_id}")
        modules[module_id] = installed
    if package_dir is None:
        # Only the native supervisor sets this verified, process-lifetime snapshot.
        from ear_api.official_apps import active_catalog

        for key, item in active_catalog().items():
            frontend = item.manifest.frontend
            if (
                key in modules
                or key in internal_ids
                or len(modules) >= _MAX_MODULES
                or not frontend
                or not frontend.view_id
                or frontend.view_id in views
            ):
                raise ValueError("conflicting application installation")
            views.add(frontend.view_id)
            modules[key] = item
    return MappingProxyType(dict(sorted(modules.items())))
