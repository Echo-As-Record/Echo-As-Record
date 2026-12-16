"""Private durable reservation for explicitly confirmed manual work, never a work queue."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Any, Literal, Self

from ear_contracts.action_commands import Interval
from ear_contracts.base import Id
from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from ear_api.models import MAX_REVISION
from ear_api.module_settings import SettingValue

MAX_MANUAL_TICKETS = 128
_UTC_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$")


class ReceiptInterval(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)
    start: str = Field(min_length=1, max_length=32)
    end: str = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def valid_utc_interval(self) -> Self:
        if not (_UTC_STAMP.fullmatch(self.start) and _UTC_STAMP.fullmatch(self.end)):
            raise ValueError("utc_z_timestamp_required")
        Interval.model_validate({"start": self.start, "end": self.end})
        return self

    def canonical_bounds(self) -> tuple[datetime, datetime]:
        parsed = Interval.model_validate({"start": self.start, "end": self.end})
        return parsed.start, parsed.end


class Ticket(BaseModel):
    model_config = ReceiptInterval.model_config
    state: Literal["reserved", "confirmed"]
    request_id: Id
    feedback_id: Id
    global_revision: int = Field(ge=1, le=MAX_REVISION)
    account_revision: int = Field(ge=1, le=MAX_REVISION)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    interval: ReceiptInterval | None = None

    @model_serializer(mode="wrap")
    def omit_legacy_none_interval(self, handler) -> dict[str, Any]:
        data = handler(self)
        if self.interval is None:
            data.pop("interval", None)
        return data


MAX_RETIRED_IDS = 256
ConfirmedHistory = Annotated[list[Ticket], Field(max_length=MAX_MANUAL_TICKETS - 1)]
RetiredIds = Annotated[list[Id], Field(max_length=MAX_RETIRED_IDS)]


class ManualReceipts(BaseModel):
    model_config = Ticket.model_config
    version: Literal[1] = 1
    subject: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    owner: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    modules: dict[str, Ticket] = Field(default_factory=dict, max_length=256)
    history: dict[str, ConfirmedHistory] = Field(default_factory=dict, max_length=256)
    retired: dict[str, RetiredIds] = Field(default_factory=dict, max_length=256)

    @model_validator(mode="after")
    def consistent_history(self) -> Self:
        for mod, items in self.history.items():
            current = self.modules.get(mod)
            if current is None:
                raise ValueError("orphan manual receipt history")
            gen = (current.global_revision, current.account_revision, current.fingerprint)
            req_ids = {current.request_id}
            fb_ids = {current.feedback_id}
            bounds = (
                {current.interval.canonical_bounds()} if current.interval is not None else set()
            )
            for entry in items:
                if (
                    entry.state != "confirmed"
                    or (entry.global_revision, entry.account_revision, entry.fingerprint) != gen
                    or entry.interval is None
                ):
                    raise ValueError("inconsistent manual receipt history")
                if entry.request_id in req_ids or entry.feedback_id in fb_ids:
                    raise ValueError("duplicate manual receipt identity")
                req_ids.add(entry.request_id)
                fb_ids.add(entry.feedback_id)
                key = entry.interval.canonical_bounds()
                if key in bounds:
                    raise ValueError("duplicate manual receipt interval")
                bounds.add(key)
        return self

    @model_serializer(mode="wrap")
    def omit_empty_collections(self, handler) -> dict[str, Any]:
        data = handler(self)
        if not self.history:
            data.pop("history", None)
        if not self.retired:
            data.pop("retired", None)
        return data


def fingerprint(
    module: str,
    system: Mapping[str, SettingValue],
    account: Mapping[str, SettingValue],
    *,
    activation_id: str | None = None,
) -> str:
    # Keep existing bundled receipts byte-compatible. A new activation cannot
    # admit work confirmed under either the bundled worker or an older slot.
    inputs: list[object] = [module, dict(system), dict(account)]
    if activation_id is not None:
        inputs.append(activation_id)
    data = json.dumps(
        inputs,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    )
    return hashlib.sha256(data.encode()).hexdigest()
