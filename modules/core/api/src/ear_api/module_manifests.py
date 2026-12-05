"""Presentation from trusted server-installed packages, never a source of authority."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from ear_api.models import load_json_object
from ear_api.module_settings import SettingSpec, SettingValue, validate_fields
from ear_api.module_web_paths import (
    ASSET_BASENAME,
    MODULE_ID,
    PACKAGED_WEB,
    SETTINGS_BASENAME,
    WebCategory,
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
        "materials",
        "recording",
        "results",
        "storage",
    }
)
AssetName = Annotated[str, Field(pattern=rf"^{ASSET_BASENAME}$")]
# JSON arrays become immutable tuples; their entries are still strict strings.
AssetBundle = Annotated[tuple[AssetName, ...], Field(min_length=1, max_length=8, strict=False)]


def _valid_bundle(assets: tuple[str, ...]) -> bool:
    return len(set(assets)) == len(assets) and any(name.endswith(".js") for name in assets)


class _ManifestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


class ModuleMetadata(_ManifestModel):
    id: str = Field(pattern=rf"^{MODULE_ID}$")
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(min_length=1, max_length=300)
    category: WebCategory
    version: str | None = Field(default=None, min_length=1, max_length=40)


class SettingsFrontend(_ManifestModel):
    # One explicit settings adapter per module; register as settings-<metadata.id>.
    # This bundle is mounted under /results/?view=settings, never as a business view.
    label: str = Field(min_length=1, max_length=40, pattern=r"\S")
    assets: AssetBundle

    @model_validator(mode="after")
    def check_bundle(self) -> Self:
        if not _valid_bundle(self.assets):
            raise ValueError("invalid settings bundle")
        return self


class ModuleFrontend(_ManifestModel):
    label: str | None = Field(default=None, min_length=1, max_length=40)
    # An existing hosted page. Never a scheme, query, fragment or traversal.
    path: str | None = Field(default=None, pattern=r"^/[a-z][a-z0-9-]{0,54}/$")
    view_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{0,54}$")
    assets: AssetBundle | None = None
    home: bool = False
    rail_icon: Literal["calendar", "sequence", "pin", "microphone"] | None = None
    settings: SettingsFrontend | None = None

    @model_validator(mode="after")
    def check_target(self) -> Self:
        business = self.path is not None or self.view_id is not None
        if not business and self.settings is None:
            raise ValueError("missing frontend target")
        if business and self.label is None:
            raise ValueError("missing business frontend label")
        if self.assets is not None and (self.view_id is None or not _valid_bundle(self.assets)):
            raise ValueError("invalid frontend bundle")
        if self.home and self.assets is None:
            raise ValueError("shell home requires a hosted view bundle")
        if self.rail_icon is not None and self.assets is None:
            raise ValueError("rail icon requires a hosted view bundle")
        return self

    def business_presentation(self) -> dict:
        return self.model_dump(
            mode="json", exclude={"settings", "rail_icon"}, exclude_defaults=True
        )


# These names cannot declare a browser-controlled identity or scope. Record
# references, if any, are ordinary task input; the worker must authorize them.
_SCOPE_NAMES = frozenset(
    {
        "account",
        "account_id",
        "admin",
        "authorization",
        "is_admin",
        "owner",
        "owner_id",
        "principal",
        "principal_id",
        "role",
        "scope",
        "subject",
        "subject_id",
        "user",
        "user_id",
    }
)


class ModuleInteraction(_ManifestModel):
    settings: dict[str, SettingSpec] = Field(default_factory=dict, max_length=16, repr=False)
    job_fields: dict[str, SettingSpec] | None = Field(default=None, max_length=16, repr=False)
    job_label: str | None = Field(default=None, min_length=1, max_length=80, pattern=r"\S")

    @model_validator(mode="after")
    def check_fields(self) -> Self:
        if self.job_fields is None and (not self.settings or self.job_label is not None):
            raise ValueError("interaction must declare personal settings or a job")
        for fields in (self.settings, self.job_fields or {}):
            validate_fields(fields)
            if fields.keys() & _SCOPE_NAMES or any(
                spec.type == "credential_ref" or spec.apply != "live" for spec in fields.values()
            ):
                raise ValueError("interaction fields must be non-credential values")
        return self


class ControlField(SettingSpec):
    """A non-secret parameter for production module controls."""

    choices: Annotated[tuple[str, ...], Field(min_length=1, max_length=16, strict=False)] | None = (
        None
    )

    @model_validator(mode="after")
    def check_control(self) -> Self:
        if self.type == "credential_ref":
            raise ValueError("control fields cannot declare credentials")
        if self.choices is not None:
            if self.type != "string" or len(self.choices) != len(set(self.choices)):
                raise ValueError("choices require distinct string values")
            for choice in self.choices:
                super().validate_value(choice)
        return self

    def validate_value(self, value: SettingValue) -> None:
        super().validate_value(value)
        if self.choices is not None and value not in self.choices:
            raise ValueError("invalid choice")


class ScopedControlField(ControlField):
    scope: Literal["system", "account"]


class SettingsDeclaration(_ManifestModel):
    version: Annotated[int, Field(strict=True, ge=1, le=1)]
    fields: dict[str, ScopedControlField] = Field(max_length=32)


class ModuleManifest(_ManifestModel):
    @model_validator(mode="before")
    @classmethod
    def normalize_settings(cls, data: object) -> object:
        if not isinstance(data, dict) or "settings" not in data:
            return data
        if "admin_fields" in data or "user_fields" in data:
            raise ValueError("use a single settings declaration")
        data = dict(data)
        declaration = SettingsDeclaration.model_validate(data.pop("settings"))
        for scope, key in (("system", "admin_fields"), ("account", "user_fields")):
            data[key] = {
                name: field.model_dump(exclude={"scope"})
                for name, field in declaration.fields.items()
                if field.scope == scope
            }
        return data

    api_version: Annotated[int, Field(strict=True, ge=1, le=1)] | None = None
    metadata: ModuleMetadata
    requires: tuple[Annotated[str, Field(pattern=rf"^{MODULE_ID}$")], ...] = Field(
        default=(), strict=False, max_length=16
    )
    config: dict[str, SettingSpec] = Field(default_factory=dict, max_length=16, repr=False)
    admin_fields: dict[str, ControlField] = Field(default_factory=dict, max_length=16, repr=False)
    user_fields: dict[str, ControlField] = Field(default_factory=dict, max_length=16, repr=False)
    frontend: ModuleFrontend | None = None
    interaction: ModuleInteraction | None = None

    @model_validator(mode="after")
    def check_declarations(self) -> Self:
        if self.metadata.id in self.requires or len(set(self.requires)) != len(self.requires):
            raise ValueError("invalid module dependencies")
        validate_fields(self.config)
        legacy = self.config.keys()
        admin, user = self.admin_fields.keys(), self.user_fields.keys()
        if admin & user or legacy & (admin | user):
            raise ValueError("module config and control field names must be disjoint")
        for fields in (self.admin_fields, self.user_fields):
            validate_fields(fields)
            if fields.keys() & (_SCOPE_NAMES | {"enabled", "revision"}):
                raise ValueError("reserved module control field name")
        if self.frontend is not None:
            if self.metadata.category == "collection" and (
                self.frontend.home or self.frontend.settings is not None
            ):
                raise ValueError("collection views cannot declare home or settings")
            if self.frontend.settings is not None and not self.config:
                raise ValueError("settings adapter requires own config declarations")
        return self

    @model_serializer(mode="wrap")
    def omit_optional_sections(self, serialize: SerializerFunctionWrapHandler) -> dict:
        data = serialize(self)
        if not self.requires:
            data.pop("requires", None)
        if self.interaction is None:
            data.pop("interaction", None)
        if not self.admin_fields:
            data.pop("admin_fields", None)
        if not self.user_fields:
            data.pop("user_fields", None)
        return data

    def presentation(self) -> dict:
        # Module Center exposes business links only. Settings navigation is separate.
        frontend = self.frontend
        return {
            "name": self.metadata.name,
            "description": self.metadata.description,
            "version": self.metadata.version,
            "frontend": (
                frontend.business_presentation()
                if frontend and (frontend.path is not None or frontend.view_id is not None)
                else None
            ),
        }


@dataclass(frozen=True)
class InstalledModule:
    manifest: ModuleManifest
    directory: Path
    external: bool = False
    frozen_assets: Mapping[str, bytes] | None = None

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


def _manifest_paths(package_dir: Path) -> Iterator[tuple[Path, str, WebCategory | None]]:
    installed = package_dir / "installed_modules"
    if installed.is_symlink() or (installed.exists() and not installed.is_dir()):
        raise ValueError("unsafe installed_modules directory")
    if installed.is_dir():
        for directory in installed.iterdir():
            if (
                re.fullmatch(MODULE_ID, directory.name)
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
    modules: dict[str, InstalledModule] = {}
    views: set[str] = set()

    def manifests() -> Iterator[tuple[Path, str, WebCategory | None, bool]]:
        for path, module_id, category in _manifest_paths(root):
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
        except (OSError, ValueError):
            raise ValueError(f"invalid module manifest: {expected_id}") from None
        module_id = manifest.metadata.id
        frontend = manifest.frontend
        if external and (
            manifest.api_version != 1
            or module_id in _RESERVED_IDS
            or (frontend is not None and (frontend.home or frontend.path is not None))
        ):
            raise ValueError(f"invalid external module manifest: {expected_id}")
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
        installed = InstalledModule(manifest, path.parent, external=external)
        if any(installed.asset_file(name) is None for name in installed.declared_assets):
            raise ValueError(f"unsafe or missing asset in module: {module_id}")
        modules[module_id] = installed
    return MappingProxyType(dict(sorted(modules.items())))
