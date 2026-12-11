"""Versioned, non-authoritative installation contracts for Ear module authors and hosts."""

from __future__ import annotations

from typing import Annotated, ClassVar, Literal, Self

from ear_contracts.source_material import KIND as MATERIAL_KIND
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from ear_module_sdk.bindings import Bindings
from ear_module_sdk.setting_contract import SettingSpec, SettingValue, validate_fields

MODULE_ID = r"[a-z][a-z0-9_]{0,54}"
ASSET_BASENAME = r"[a-z][a-z0-9_-]{0,54}\.(js|css)"
WebCategory = Literal["application", "collection", "preprocessing", "client_support"]

AssetName = Annotated[str, Field(pattern=rf"^{ASSET_BASENAME}$")]
# JSON arrays become immutable tuples; their entries are still strict strings.
AssetBundle = Annotated[tuple[AssetName, ...], Field(min_length=1, max_length=8, strict=False)]


def _valid_bundle(assets: tuple[str, ...]) -> bool:
    return len(set(assets)) == len(assets) and any(name.endswith(".js") for name in assets)


class _ManifestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


class BaseMetadata(_ManifestModel):
    id: str = Field(pattern=rf"^{MODULE_ID}$")
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(min_length=1, max_length=300)
    version: str | None = Field(default=None, min_length=1, max_length=40)


class ModuleMetadata(BaseMetadata):
    category: WebCategory


class InternalMetadata(BaseMetadata):
    category: Literal["core", "extraction"]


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


ControlScope = Literal["system", "account"]


class ControlField(SettingSpec):
    """A non-secret parameter for production module controls."""

    scope: ControlScope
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


class SettingsDeclaration(_ManifestModel):
    version: Annotated[int, Field(strict=True, ge=1, le=1)]
    fields: dict[str, ControlField] = Field(max_length=32)

    @model_validator(mode="after")
    def check_fields(self) -> Self:
        validate_fields(self.fields)
        if self.fields.keys() & (_SCOPE_NAMES | {"enabled", "revision"}):
            raise ValueError("reserved module control field name")
        for scope in ("system", "account"):
            if sum(field.scope == scope for field in self.fields.values()) > 16:
                raise ValueError("too many settings in one scope")
        return self


Identifier = Annotated[str, Field(pattern=rf"^{MODULE_ID}$")]
Identifiers = Annotated[tuple[Identifier, ...], Field(strict=False, max_length=32)]
RequiredIdentifiers = Annotated[
    tuple[Identifier, ...], Field(strict=False, min_length=1, max_length=32)
]


class MaterialFormat(_ManifestModel):
    kind: str = Field(pattern=MATERIAL_KIND)
    version: int = Field(ge=1, le=2**31 - 1)


Formats = Annotated[tuple[MaterialFormat, ...], Field(strict=False, min_length=1, max_length=32)]


class Collection(_ManifestModel):
    produces_materials: Formats
    delivery: Literal["source_material_v1"]


class CompatibilityOutput(_ManifestModel):
    material: MaterialFormat
    records: RequiredIdentifiers


class Preprocessing(_ManifestModel):
    accepts_materials: Formats
    produces_records: RequiredIdentifiers
    handler: Literal["material_worker_v1"]
    # Results maintained from stored observations, feedback or reevaluation, not
    # additional raw inputs or synchronous outputs promised for every delivery.
    domain_records: Identifiers = ()
    compatibility_outputs: Annotated[
        tuple[CompatibilityOutput, ...], Field(strict=False, max_length=16)
    ] = ()

    @model_validator(mode="after")
    def check_output_scopes(self) -> Self:
        if set(self.produces_records) & set(self.domain_records):
            raise ValueError("material and domain records must be distinct")
        seen = set()
        for legacy in self.compatibility_outputs:
            fmt = (legacy.material.kind, legacy.material.version)
            if (
                legacy.material not in self.accepts_materials
                or fmt in seen
                or len(set(legacy.records)) != len(legacy.records)
                or set(legacy.records) & (set(self.produces_records) | set(self.domain_records))
            ):
                raise ValueError("invalid compatibility-only outputs")
            seen.add(fmt)
        return self

    def publishes(self, kind: str) -> bool:
        """Stable material or domain outputs; never a grant or a legacy wildcard."""
        return kind in self.produces_records or kind in self.domain_records


class Application(_ManifestModel):
    # A projection is a filtered class, never a wildcard grant for individual types.
    reads_record_classes: Annotated[
        tuple[Literal["sequential_record"], ...], Field(strict=False, max_length=1)
    ] = ()
    reads_records: Identifiers
    entry: Literal["web", "service", "worker"]


class BaseManifest[M: BaseMetadata](_ManifestModel):
    api_version: Annotated[int, Field(strict=True, ge=1, le=2)] | None = None
    bindings: Bindings | None = None
    requests: Identifiers = ()  # Capability names are requests, never grants.
    metadata: M
    requires: tuple[Annotated[str, Field(pattern=rf"^{MODULE_ID}$")], ...] = Field(
        default=(), strict=False, max_length=16
    )
    config: dict[str, SettingSpec] = Field(default_factory=dict, max_length=16, repr=False)
    settings: SettingsDeclaration = Field(
        default_factory=lambda: SettingsDeclaration(version=1, fields={}), repr=False
    )

    @model_validator(mode="after")
    def validate_registration(self) -> Self:
        if self.api_version == 2:
            if not self.metadata.version or "settings" not in self.model_fields_set:
                raise ValueError("v2 requires metadata.version and explicit settings registration")
            if len(self.requests) != len(set(self.requests)):
                raise ValueError("duplicate capability requests")
        elif self.model_fields_set & {"bindings", "requests"}:
            raise ValueError("capability requests require api_version 2")
        if self.metadata.id in self.requires or len(set(self.requires)) != len(self.requires):
            raise ValueError("invalid module dependencies")
        validate_fields(self.config)
        if self.config.keys() & self.settings.fields.keys():
            raise ValueError("module config and control field names must be disjoint")
        return self


class InternalManifest(BaseManifest[InternalMetadata]):
    """Trusted inventory. No public assets, external commands or implicit account grant."""

    # Read-only catalog interface, not legal JSON fields on an internal manifest.
    frontend: ClassVar[None] = None
    interaction: ClassVar[None] = None
    contract: ClassVar[None] = None

    def presentation(self) -> dict:
        return {
            "name": self.metadata.name,
            "description": self.metadata.description,
            "version": self.metadata.version,
            "frontend": None,
        }

    @model_validator(mode="after")
    def require_v2(self) -> Self:
        if self.api_version != 2:
            raise ValueError("internal module registration requires api_version 2")
        return self


class ModuleManifest(BaseManifest[ModuleMetadata]):
    contract: Collection | Preprocessing | Application | None = None
    frontend: ModuleFrontend | None = None
    interaction: ModuleInteraction | None = None

    @model_validator(mode="after")
    def check_declarations(self) -> Self:
        if self.metadata.category == "client_support":
            if (
                self.api_version != 2
                or self.contract is not None
                or self.interaction is not None
                or not self.frontend
                or not self.frontend.view_id
                or self.frontend.home
            ):
                raise ValueError("client support requires a dedicated non-home frontend")
        elif self.api_version == 2:
            expected = {
                "collection": Collection,
                "preprocessing": Preprocessing,
                "application": Application,
            }[self.metadata.category]
            if self.contract is None or not isinstance(self.contract, expected):
                raise ValueError(f"missing or incorrect {self.metadata.category} contract")
            if (
                isinstance(self.contract, Application)
                and self.contract.entry == "web"
                and not (self.frontend and (self.frontend.view_id or self.frontend.path))
            ):
                raise ValueError("web application requires a business frontend")
            for values in self.contract.model_dump().values():
                if isinstance(values, tuple) and any(v in values[:i] for i, v in enumerate(values)):
                    raise ValueError("duplicate contract declaration")
        elif "contract" in self.model_fields_set:
            raise ValueError("category contract requires api_version 2")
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
        if self.bindings is None:
            data.pop("bindings", None)
        if self.contract is None:
            data.pop("contract", None)
        if not self.requests:
            data.pop("requests", None)
        if not self.requires:
            data.pop("requires", None)
        if self.interaction is None:
            data.pop("interaction", None)
        if "settings" not in self.model_fields_set:
            data.pop("settings", None)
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
