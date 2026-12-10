"""Module-local payload contracts. Public storage/event envelopes remain in ear_contracts."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from ear_contracts.action_commands import (
    Action as Action,
)
from ear_contracts.action_commands import (
    ActionExecution as ActionExecution,
)
from ear_contracts.action_commands import (
    Command as Command,
)
from ear_contracts.action_commands import (
    Interval as Interval,
)
from ear_contracts.action_commands import (
    Model as Model,
)
from ear_contracts.action_commands import (
    Rule as Rule,
)
from ear_contracts.base import Id
from ear_contracts.events import AdditionalCauses
from pydantic import Field, model_serializer


class Activity(Interval):
    title_md: str = Field(min_length=1)
    description_md: str = ""
    evidence_ids: list[Id] = Field(min_length=1)


class Segmentation(Model):
    activities: list[Activity]
    empty_reason: str = ""


class Selection(Model):
    rule_ids: list[Id]


class Generated(Model):
    body_md: str = ""
    evidence_ids: list[Id] = Field(default_factory=list)
    action: Action | None = None
    action_reason: str = ""
    unchanged: bool = False


class Call(Model):
    call_id: Id | None = None
    request_event_id: Id | None = None
    additional_causes: AdditionalCauses = ()
    module: Literal["extraction"] = "extraction"
    root_feedback_id: str
    depth: int
    run_id: str
    purpose: str
    data: dict[str, Any]
    output_schema: dict[str, Any]

    @model_serializer(mode="wrap")
    def omit_absent_identity(self, handler):
        # Preserve the legacy fake/client shape when no durable identity was supplied.
        data = handler(self)
        for name in ("call_id", "request_event_id"):
            if data.get(name) is None:
                data.pop(name, None)
        if not self.additional_causes:
            data.pop("additional_causes", None)
        return data


class Blocked(Exception):
    """A missing prerequisite or an unresolved shared contract, never a fabricated success."""


class SessionCoverageBlocked(Blocked):
    """An incomplete session plan can report counts without retaining evidence."""

    def __init__(self, reason: str, unclassified_rows: int, *, detail: dict | None = None):
        super().__init__(reason)
        self.unclassified_rows = unclassified_rows
        self.detail = detail or {}


class Waiting(Exception):
    """Attributions have not arrived yet."""


def now_utc() -> datetime:
    from datetime import UTC

    return datetime.now(UTC)


class MergeDecision(Model):
    merge: bool
    title_md: str = ""
    description_md: str = ""


class InputBudgetExceeded(ValueError):
    """A bounded request must be split, or rejected if even one evidence item cannot fit."""
