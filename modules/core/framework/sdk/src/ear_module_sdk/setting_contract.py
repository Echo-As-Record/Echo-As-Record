"""Shared validation of registered settings; no storage, web or account authority."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

_MAX_INTEGER = (1 << 53) - 1  # Exact round trips through JSON/browser clients.
_NAME = re.compile(r"[a-z][a-z0-9_]{0,54}")
_CREDENTIAL_NAME = re.compile(
    r"(?:^|_)(?:token|password|passwd|secret|credential|credentials|api_key|private_key)(?:_|$)"
)
_ENV_REF = re.compile(r"env:[A-Z][A-Z0-9_]{0,63}")


def valid_setting_name(name: str) -> bool:
    # The shared decoder interprets these revision keys even in nested maps.
    return (
        name not in {"expected_revision", "expected_version"} and _NAME.fullmatch(name) is not None
    )


SettingValue = bool | int | float | str | None


class _Strict(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
        allow_inf_nan=False,
        revalidate_instances="always",
    )


class SettingSpec(_Strict):
    type: Literal["boolean", "integer", "number", "string", "credential_ref"]
    label: str = Field(min_length=1, max_length=100)
    description: str = Field(min_length=1, max_length=300)
    default: SettingValue
    apply: Literal["live", "restart"] = "live"
    min: int | float | None = None
    max: int | float | None = None
    min_length: int | None = Field(default=None, ge=0, le=512)
    max_length: int | None = Field(default=None, ge=0, le=512)

    @model_validator(mode="after")
    def check_spec(self) -> Self:
        for text in (self.label, self.description):
            text.encode("utf-8")
            if not text.strip():
                raise ValueError("metadata must not be blank")
        for bound in (self.min, self.max):
            if bound is None:
                continue
            if self.type not in {"integer", "number"}:
                raise ValueError("numeric bounds require numeric type")
            if isinstance(bound, int) and abs(bound) <= _MAX_INTEGER:
                continue
            if self.type != "number" or not isinstance(bound, float) or not math.isfinite(bound):
                raise ValueError("invalid numeric bound")
        if self.type != "string" and (self.min_length is not None or self.max_length is not None):
            raise ValueError("text bounds require string type")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("inverted numeric bounds")
        if (self.min_length or 0) > (512 if self.max_length is None else self.max_length):
            raise ValueError("inverted text bounds")
        self.validate_value(self.default)
        return self

    def validate_value(self, value: SettingValue) -> None:
        if self.type == "boolean" and type(value) is bool:
            return
        if (
            self.type in {"integer", "number"}
            and (
                (type(value) is int and abs(value) <= _MAX_INTEGER)
                or (type(value) is float and self.type == "number" and math.isfinite(value))
            )
            and (self.min is None or value >= self.min)
            and (self.max is None or value <= self.max)
        ):
            return
        if self.type == "string" and isinstance(value, str):
            value.encode("utf-8")
            maximum = 512 if self.max_length is None else self.max_length
            if (self.min_length or 0) <= len(value) <= maximum:
                return
        if self.type == "credential_ref" and (
            value is None or (isinstance(value, str) and _ENV_REF.fullmatch(value))
        ):
            return
        raise ValueError("invalid setting value")


def validate_fields(fields: Mapping[str, SettingSpec]) -> None:
    for key, spec in fields.items():
        if not valid_setting_name(key) or (
            spec.type != "credential_ref" and _CREDENTIAL_NAME.search(key)
        ):
            raise ValueError("invalid setting name or credential field")
