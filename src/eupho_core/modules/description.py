"""只校验 eupho.app.describe 返回的业务对象，身份和运行版本取自获准绑定。"""

import hashlib
import json
from dataclasses import dataclass, field
from uuid import UUID, uuid4

from pydantic import Field
from tenon_sdk import Binding

from ..gateway.payload import validate_json
from .models import (
    PERMISSION_COUNT,
    Frontend,
    Method,
    Needs,
    Permission,
    Scope,
    Variant,
)
from .settings import WithSettings


class AppDescription(WithSettings):
    frontend: dict[Variant, Frontend] = Field(min_length=1, max_length=3)
    exports: dict[Method, Needs] = Field(max_length=32)
    requested_permissions: list[Permission] = Field(
        default_factory=list[Permission], max_length=PERMISSION_COUNT
    )
    egress_scopes: list[Scope] = Field(default_factory=list[Scope], max_length=32)


@dataclass(frozen=True)
class Application:
    binding: Binding
    description: AppDescription
    revision: str
    generation: UUID = field(default_factory=uuid4, init=False)
    bundles: dict[Variant, bytes] = field(
        default_factory=dict[Variant, bytes], repr=False, compare=False
    )


def _revision(binding: Binding, description: AppDescription) -> str:
    content = description.model_dump(mode="json")
    content["module_id"] = binding.provider
    content["module_version"] = binding.provider_version
    canonical = json.dumps(
        content,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(b"eupho.app.revision.v2\0" + canonical).hexdigest()


def parse_app(binding: Binding, value: object) -> Application:
    validate_json(value)
    description = AppDescription.model_validate(value)
    permissions = set(description.requested_permissions)
    scopes = {s.id for s in description.egress_scopes}
    if (
        len(permissions) != len(description.requested_permissions)
        or len(scopes) != len(description.egress_scopes)
        or bool(scopes) != ("data.egress" in permissions)
        or any("\0" in s.target or "\0" in s.purpose for s in description.egress_scopes)
    ):
        raise ValueError("invalid permissions or scopes")
    for need in description.exports.values():
        if (
            not set(need.permissions) <= permissions
            or not set(need.scope_ids) <= scopes
            or len(need.permissions) != len(set(need.permissions))
            or len(need.scope_ids) != len(set(need.scope_ids))
            or bool(need.scope_ids) != ("data.egress" in need.permissions)
        ):
            raise ValueError("undeclared method permission")
    return Application(
        binding, description.model_copy(deep=True), _revision(binding, description)
    )
