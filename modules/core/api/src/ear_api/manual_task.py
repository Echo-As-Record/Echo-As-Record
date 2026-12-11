"""One narrowly typed user action on a trusted worker's own settings panel.

No application gets a writer and no module-provided URL or command is executed.
The provider can only select a saved window. Normal feedback is the durable handoff.
"""

from typing import Literal

from ear_contracts import RawRecord
from ear_contracts.action_commands import Interval
from ear_contracts.base import Id
from pydantic import BaseModel, ConfigDict, Field

from ear_api import builtins
from ear_api.business import feedback_acceptance, feedback_record, submit_feedback
from ear_api.models import MAX_REVISION
from ear_api.upstream import GatewayError


class SavedWindow(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    start: str = Field(min_length=1, max_length=32)
    end: str = Field(min_length=1, max_length=32)


class ManualSubmit(BaseModel):
    model_config = SavedWindow.model_config
    request_id: Id
    confirm: bool
    expected_revision: int = Field(ge=1, le=MAX_REVISION)
    global_revision: int = Field(ge=1, le=MAX_REVISION)
    interval: SavedWindow


class SavedAction(BaseModel):
    model_config = SavedWindow.model_config
    kind: Literal["extract"] = "extract"
    interval: SavedWindow
    global_revision: int


def _manual_provider(item):
    # A service declaration is not a release grant, and an external module must
    # never be imported to discover a presentation capability.
    if item is None or item.external or not item.trusted_worker:
        return None
    if item.manifest.metadata.id != "activity" or item.manifest.metadata.category != "extraction":
        return None
    declaration = item.manifest.bindings
    if declaration is None or not any(
        (s.name, s.version) == ("ui.manual_extract", 1) for s in declaration.provides
    ):
        return None
    return builtins.provider(item.manifest.metadata.id)


def projected_window_seconds(item) -> int | None:
    """A display limit, not permission to run; older workers omit it (15-minute UI)."""
    provider = _manual_provider(item)
    limit = getattr(provider, "MANUAL_EXTRACT_MAX_SECONDS", None)
    if not callable(getattr(provider, "saved_extract", None)) or type(limit) is not int:
        return None
    return limit if 1 <= limit <= 24 * 60 * 60 else None


def saved_action(item, policy, values) -> SavedAction | None:
    if policy.account is None or item is None or not policy.enabled(item.manifest.metadata.id):
        return None
    projector = getattr(_manual_provider(item), "saved_extract", None)
    projected = projector(values) if callable(projector) else None
    if projected is None:
        return None
    interval = SavedWindow.model_validate(projected)
    Interval.model_validate(interval.model_dump())
    return SavedAction(
        interval=interval, global_revision=policy.global_saved(item.manifest.metadata.id).revision
    )


def confirmed_feedback(client, binding, feedback, controls, module: str, policy):
    """One explicitly requested send. Worker admission never writes/replays feedback."""
    expected = feedback_record(client, binding, feedback)
    bound = controls.bound_settings(module, policy)

    def proof():
        existing = client.get(expected.id)
        if existing is None:
            return False
        if (
            not isinstance(existing, RawRecord)
            or existing.model_dump(exclude={"version", "ingested_at"}) != expected.model_dump()
        ):
            raise GatewayError(409, "manual_request_conflict")
        return True

    present = proof()
    args = {"owner": binding.subject, "request_id": feedback.request_id, "feedback_id": expected.id}
    # A pre-existing matching record is admissible ONLY for recovery of a ticket
    # already reserved in this account and generation before the first write.
    ticket = controls.transition_request(module, bound, **args, exists=present, confirm=False)
    if ticket.state == "confirmed" and not present:
        raise GatewayError(503, "manual_receipt_unavailable")
    if not present:
        receipt = submit_feedback(client, binding, feedback)
        if receipt["feedback_id"] != expected.id or not proof():
            raise GatewayError(503, "manual_receipt_unavailable")
    controls.transition_request(module, bound, **args, exists=True, confirm=True)
    return feedback_acceptance(expected.id, feedback)
