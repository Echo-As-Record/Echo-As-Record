"""模块的个人业务设置。声明来自在线绑定；设置不授予任何能力，也不用于选路。"""

import hashlib
import hmac
import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Literal, Self
from uuid import UUID, uuid7

from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Json
from pydantic import ConfigDict, Field, field_validator, model_validator

from ..database import Database
from ..http.errors import NOT_FOUND, VALIDATION_ERROR, ApiError, ErrorDefinition
from .models import Method, ModuleName, StrictModel

CONFLICT = ErrorDefinition("settings-conflict", "设置或模块已变化，请重新读取", 409)
_MAX_INT = 2**53 - 1
_RESERVED = {
    "prototype",
    "constructor",
    "id",
    "role",
    "module_id",
    "user_id",
    "subject",
    "user_context",
    "task_context",
    "handle",
    "ticket",
    "caller",
    "binding",
    "token",
    "authorization",
    "password",
    "secret",
    "api_key",
    "proof",
    "session",
    "session_id",
    "installation_id",
    "app_revision",
    "app_id",
    "access_token",
    "instance_id",
    "policy_revision",
    "base_policy_revision",
    "granted_permissions",
    "granted_scope_ids",
    "granted_scopes",
    "requested_permissions",
    "egress_scopes",
    "permissions",
    "enabled",
    "settings",
    "settings_schema",
    "settings_revision",
    "base_settings_revision",
    "service",
    "version",
    "method",
    "input",
    "request_id",
    "raw_data_id",
    "processing_id",
    "processor",
}

Scalar = bool | int | float | str
Values = dict[str, Scalar]
type SettingsRevision = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]


def _canonical(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode()


class Setting(StrictModel):
    model_config = ConfigDict(allow_inf_nan=False, hide_input_in_errors=True)
    type: Literal["boolean", "integer", "number", "string"]
    title: str = Field(min_length=1, max_length=128)
    description: str | None = Field(default=None, min_length=1, max_length=512)
    default: Scalar
    minimum: int | float | None = None
    maximum: int | float | None = None
    minLength: int | None = Field(default=None, ge=0, le=1024)
    maxLength: int | None = Field(default=None, ge=0, le=1024)
    enum: list[Scalar] | None = Field(default=None, min_length=1, max_length=32)

    def validate_value(self, value: object) -> None:
        if self.type == "boolean":
            valid = type(value) is bool
        elif self.type == "string":
            valid = (
                isinstance(value, str)
                and "\0" not in value
                and len(value) <= 1024
                and (self.minLength is None or len(value) >= self.minLength)
                and (self.maxLength is None or len(value) <= self.maxLength)
            )
        else:
            valid = (
                (
                    type(value) is int
                    and abs(value) <= _MAX_INT
                    or self.type == "number"
                    and type(value) is float
                    and math.isfinite(value)
                )
                and (self.minimum is None or value >= self.minimum)
                and (self.maximum is None or value <= self.maximum)
            )
        if not valid or (self.enum is not None and value not in self.enum):
            raise ValueError("设置值不符合声明")

    @model_validator(mode="after")
    def check(self) -> Self:
        if any(getattr(self, name) is None for name in self.model_fields_set):
            raise ValueError("设置声明不接受 null")
        for text in (self.title, self.description):
            if text is not None and (not text.strip() or "\0" in text):
                raise ValueError("设置说明无效")
        if self.type != "string" and (
            self.minLength is not None or self.maxLength is not None
        ):
            raise ValueError("非字符串不能声明长度")
        for bound in (self.minimum, self.maximum):
            if bound is not None and (
                self.type not in ("number", "integer")
                or (self.type == "integer" and type(bound) is not int)
                or (type(bound) is int and abs(bound) > _MAX_INT)
            ):
                raise ValueError("数值边界类型错误")
        # 合法默认值也证明上下界相容。枚举中每一项须满足同一组约束。
        self.validate_value(self.default)
        if self.enum is not None:
            if len(set(self.enum)) != len(self.enum):
                raise ValueError("枚举项重复")
            for item in self.enum:
                self.validate_value(item)
        return self


class SettingsSchema(StrictModel):
    type: Literal["object"]
    properties: dict[Method, Setting] = Field(min_length=1, max_length=32)
    additionalProperties: Literal[False]

    @field_validator("additionalProperties", mode="before")
    @classmethod
    def closed(cls, value: object) -> Literal[False]:
        if value is not False:
            raise ValueError("必须显式禁止额外字段")
        return False

    def defaults(self) -> Values:
        return {key: spec.default for key, spec in self.properties.items()}

    def validate_values(self, values: Values) -> None:
        if values.keys() != self.properties.keys() or len(_canonical(values)) > 8192:
            raise ValueError("须提供完整且大小合规的设置")
        for key, spec in self.properties.items():
            spec.validate_value(values[key])

    def encoded(self) -> bytes:
        return _canonical(self.model_dump(mode="json", exclude_none=True))

    def fingerprint(self) -> bytes:
        return hashlib.sha256(self.encoded()).digest()

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.properties.keys() & _RESERVED or len(self.encoded()) > 16384:
            raise ValueError("设置声明过大或使用保留名")
        self.validate_values(self.defaults())
        return self


class WithSettings(StrictModel):
    # 不声明时维持旧 describe 序列化与应用指纹；显式 null 不是合法的声明。
    settings: SettingsSchema | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("settings")
    @classmethod
    def declared(cls, value: SettingsSchema | None) -> SettingsSchema:
        if value is None:
            raise ValueError("设置声明不能为空")
        return value


class PersonalSettings(StrictModel):
    id: ModuleName
    settings_schema: SettingsSchema
    settings: Values = Field(
        repr=False, description="本人的完整有效设置，未保存时使用声明默认值"
    )
    settings_revision: SettingsRevision = Field(
        description="仅供本账号和本次在线设置写入使用"
    )


class SettingsChange(StrictModel):
    model_config = ConfigDict(allow_inf_nan=False, hide_input_in_errors=True)
    base_settings_revision: SettingsRevision = Field(description="上次读取的设置修订")
    settings: Values = Field(
        repr=False,
        min_length=1,
        max_length=32,
        description="完整替换，字段和值都必须符合当前设置声明",
    )


@dataclass(frozen=True)
class Target:
    name: str
    role: Literal["app", "processor"]
    generation: UUID
    schema: SettingsSchema


def invalidate_changed(
    conn: Connection[DictRow], name: str, schema: SettingsSchema | None
) -> None:
    """在模块准入的独占锁内作废不兼容的值。仅离线、撤权不调用。"""
    conn.execute(
        """UPDATE module_settings SET schema_hash=NULL WHERE module_id=%s
           AND schema_hash IS NOT NULL AND schema_hash IS DISTINCT FROM %s::bytea""",
        (name, schema.fingerprint() if schema else None),
    )


def _effective(schema: SettingsSchema, row: DictRow | None) -> Values:
    if not row or row["schema_hash"] != schema.fingerprint():
        return schema.defaults()
    values: Values = row["settings"]
    schema.validate_values(values)
    return values


def snapshot(
    conn: Connection[DictRow], user: int, name: str, schema: SettingsSchema | None
) -> Values | None:
    if schema is None:
        return None
    row = conn.execute(
        "SELECT schema_hash,settings FROM module_settings WHERE module_id=%s AND user_id=%s",
        (name, user),
    ).fetchone()
    return _effective(schema, row)


def _revision(db: Database, user: int, target: Target, saved: UUID | None) -> str:
    scope = [
        "module-settings-v1",
        str(db.instance_id),
        user,
        target.name,
        target.role,
        str(target.generation),
        target.schema.fingerprint().hex(),
        str(saved),
    ]
    return hmac.digest(db.cursor_key, _canonical(scope), "sha256").hex()


def personal_settings(
    db: Database,
    user: int,
    target: Target,
    change: SettingsChange | None,
    current: Callable[[], bool],
) -> PersonalSettings:
    name, schema = target.name, target.schema
    with db.connect() as conn:
        if change is not None:
            # 与对应角色准入互斥；首写没有设置行，按账号串行。无需锁授权或任务。
            conn.execute(
                "SELECT pg_advisory_xact_lock_shared(hashtext(%s),hashtext(%s))",
                (f"eupho.{target.role}", name),
            )
            if not conn.execute(
                "SELECT 1 FROM users WHERE id=%s FOR NO KEY UPDATE", (user,)
            ).fetchone():
                raise ApiError(NOT_FOUND)
        row = conn.execute(
            """SELECT revision,schema_hash,settings FROM module_settings WHERE module_id=%s AND user_id=%s"""
            + (" FOR UPDATE" if change is not None else ""),
            (name, user),
        ).fetchone()
        revision = _revision(db, user, target, row["revision"] if row else None)
        if change is None:
            values = _effective(schema, row)
        else:
            if (
                not hmac.compare_digest(change.base_settings_revision, revision)
                or not current()
            ):
                raise ApiError(CONFLICT)
            values = change.settings
            try:
                schema.validate_values(values)
            except ValueError:
                raise ApiError(VALIDATION_ERROR) from None
            saved = uuid7()
            conn.execute(
                """INSERT INTO module_settings(module_id,user_id,revision,schema_hash,settings)
                   VALUES(%s,%s,%s,%s,%s) ON CONFLICT(module_id,user_id) DO UPDATE SET
                   revision=excluded.revision,schema_hash=excluded.schema_hash,settings=excluded.settings""",
                (name, user, saved, schema.fingerprint(), Json(values)),
            )
            revision = _revision(db, user, target, saved)
        result = PersonalSettings(
            id=name, settings_schema=schema, settings=values, settings_revision=revision
        )
        if not current():
            raise ApiError(CONFLICT)
        return result
