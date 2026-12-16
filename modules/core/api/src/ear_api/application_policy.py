"""Reviewed release policy. Never read app-supplied manifests or mutable site files here.

The installation registry cannot grant capabilities. Web helpers only shape requests;
the API and Storage independently authorize each request in the caller's account.
"""

from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from ear_api.models import load_json_object
from ear_api.module_web_paths import MODULE_ID


class _Application(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    standalone: bool = False
    queries: dict[Annotated[str, Field(pattern=r"^query\.[a-z_]+$")], Literal[1]]
    legacy: list[Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]*$")]] = Field(default_factory=list)
    web: list[Literal["transcript.read", "transcript.edit", "material.read", "material.delete"]] = (
        Field(default_factory=list)
    )


class _Policy(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    version: Literal[1]
    applications: dict[Annotated[str, Field(pattern=f"^{MODULE_ID}$")], _Application]


_entries = _Policy.model_validate(
    load_json_object(
        Path(__file__).with_name("release-applications.json").read_bytes(),
        max_bytes=16384,
        authority=False,
    )
).applications
OFFICIAL_APPLICATIONS = frozenset(k for k, v in _entries.items() if v.standalone)
# The only approved in-process worker ABI. A package cannot select an import
# namespace, parent application, Storage writer or service route of its own.
ACTIVITY_APP = "activity_notes"
ACTIVITY_TOOL = "activity"
ACTIVITY_NAMESPACE = "ear_extraction"
ACTIVITY_SERVICES = MappingProxyType({"storage.transcript_extraction": 1, "model.generate": 1})
RELEASE_GRANTS = MappingProxyType({k: MappingProxyType(v.queries) for k, v in _entries.items()})
LEGACY_ALIASES = frozenset((k, alias) for k, v in _entries.items() for alias in v.legacy)
if len({alias for _, alias in LEGACY_ALIASES}) != sum(len(v.legacy) for v in _entries.values()):
    raise ValueError("duplicate legacy route in application policy")
UI_CAPABILITIES = MappingProxyType({k: tuple(v.web) for k, v in _entries.items() if v.web})
