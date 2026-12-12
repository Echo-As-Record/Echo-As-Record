"""Client-facing status projections over the account's recording intake."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ear_contracts import is_id

from ear_api.upstream import GatewayError

if TYPE_CHECKING:
    from ear_adapter.recording_intake import RecordingIntake


def recording_list(intake: RecordingIntake, *, enabled: bool) -> dict[str, object]:
    from ear_adapter.recording_intake import IntakeStorageError

    try:
        items = intake.recent_receipts()
    except IntakeStorageError:
        raise GatewayError(503, "recording_intake_unavailable") from None
    from ear_adapter.bundled import health

    runtime = health(intake.root) if enabled else None
    running = enabled and (
        intake.processing_ready() or bool(runtime and runtime["state"] == "ready")
    )
    return {
        "items": items,
        "enabled": enabled,
        "processing": running,
        **({"runtime": runtime} if runtime else {}),
    }


def recording_status(intake: RecordingIntake, job_id: str) -> dict[str, object]:
    from ear_adapter.recording_intake import IntakeStorageError

    if not is_id(job_id):
        raise GatewayError(422, "invalid_input")
    try:
        job = intake.get(job_id)
    except IntakeStorageError:
        raise GatewayError(503, "recording_intake_unavailable") from None
    if job is None or job["state"] == "archived":  # phone Context isn't an audio job
        raise GatewayError(404, "not_found")
    return job
