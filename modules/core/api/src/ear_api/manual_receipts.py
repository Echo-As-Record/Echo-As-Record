"""Private durable reservation for explicitly confirmed manual work, never a work queue."""

import hashlib
import json
from collections.abc import Mapping
from typing import Literal

from ear_contracts.base import Id
from pydantic import BaseModel, ConfigDict, Field

from ear_api.models import MAX_REVISION
from ear_api.module_settings import SettingValue


class Ticket(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)
    state: Literal["reserved", "confirmed"]
    request_id: Id
    feedback_id: Id
    global_revision: int = Field(ge=1, le=MAX_REVISION)
    account_revision: int = Field(ge=1, le=MAX_REVISION)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class ManualReceipts(BaseModel):
    model_config = Ticket.model_config
    version: Literal[1] = 1
    subject: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    owner: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    modules: dict[str, Ticket] = Field(default_factory=dict, max_length=256)


def fingerprint(
    module: str, system: Mapping[str, SettingValue], account: Mapping[str, SettingValue]
) -> str:
    data = json.dumps(
        [module, dict(system), dict(account)],
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    )
    return hashlib.sha256(data.encode()).hexdigest()
