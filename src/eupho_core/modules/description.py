"""只校验 eupho.app.describe 返回的业务对象，身份和运行版本取自获准绑定。"""

import base64
import hashlib
import json
import struct
import zlib
from dataclasses import dataclass, field
from uuid import UUID, uuid4

from pydantic import Field
from tenon_sdk import Binding

from ..gateway.ui import validate_pages
from .models import Export, Object, Permission, Scope, Variant
from .settings import WithSettings


class AppDescription(WithSettings):
    pages: dict[str, Object]
    exports: list[Export]
    requested_permissions: list[Permission] = Field(max_length=6)
    egress_scopes: list[Scope] = Field(max_length=32)
    icon_base64: str | None = Field(default=None, max_length=174764)


@dataclass(frozen=True)
class Application:
    binding: Binding
    description: AppDescription
    ui: dict[str, Variant]
    icon: bytes | None
    revision: str
    generation: UUID = field(default_factory=uuid4, init=False)


def _revision(binding: Binding, description: AppDescription, icon: bytes | None) -> str:
    # 只指纹化已校验的契约。对象键排序，数组顺序保留，PNG 按解码后的内容统一编码。
    content = description.model_dump(mode="json", exclude={"icon_base64"})
    content["module_id"] = binding.provider
    content["module_version"] = binding.provider_version
    content["icon_base64"] = base64.b64encode(icon).decode("ascii") if icon else None
    canonical = json.dumps(
        content,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(b"eupho.app.revision.v1\0" + canonical).hexdigest()


def _png(encoded: str) -> bytes:
    data = base64.b64decode(encoded, validate=True)
    if len(data) > 128 * 1024 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("expected PNG")
    offset = 8
    pixels = False
    while offset + 12 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, offset)
        end = offset + 8 + size
        if end + 4 > len(data) or zlib.crc32(data[offset + 4 : end]) != int.from_bytes(
            data[end : end + 4]
        ):
            raise ValueError("bad PNG chunk")
        if offset == 8:
            if (
                kind != b"IHDR"
                or size != 13
                or not all(1 <= n <= 512 for n in struct.unpack_from(">II", data, 16))
            ):
                raise ValueError("bad icon header")
        elif kind == b"IDAT":
            pixels = True
        elif kind == b"IEND" and size == 0 and end + 4 == len(data) and pixels:
            return data
        elif kind not in (b"PLTE", b"tRNS", b"sRGB", b"gAMA"):
            raise ValueError("unsupported PNG chunk")
        offset = end + 4
    raise ValueError("incomplete PNG")


def parse_app(binding: Binding, value: object) -> Application:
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
    for export in description.exports:
        if export.service in {
            "eupho.context",
            "eupho.task_context",
            "ear.context",
            "ear.task_context",
            "ear.processing",
            "ear.speech_input",
        }:
            raise ValueError("reserved Core service")
        if set(export.needs) - set(export.methods):
            raise ValueError("unexported method in needs")
        for need in export.needs.values():
            if (
                not set(need.permissions) <= permissions
                or not set(need.scope_ids) <= scopes
                or len(need.permissions) != len(set(need.permissions))
                or len(need.scope_ids) != len(set(need.scope_ids))
                or bool(need.scope_ids) != ("data.egress" in need.permissions)
            ):
                raise ValueError("undeclared method permission")
    # 页面同时校验所有导出的版本、槽位、唯一性及不同变体的动作语义。
    validate_pages(description.pages, [e.model_dump() for e in description.exports])
    ui = {
        key: Variant(schema_version=page["schema_version"], requires=page["requires"])
        for key, page in description.pages.items()
    }
    icon = None
    if "icon_base64" in description.model_fields_set:
        icon = _png(description.icon_base64 or "")
    return Application(
        binding,
        description.model_copy(deep=True),
        ui,
        icon,
        _revision(binding, description, icon),
    )
