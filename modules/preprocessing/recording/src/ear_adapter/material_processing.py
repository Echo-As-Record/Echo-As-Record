"""Deliver audio materials to the native recording spool."""

from collections.abc import Mapping
from pathlib import Path
from typing import BinaryIO, Literal

from ear_materials import Delivery, Inbox, InvalidPayload, MaterialUnavailable

from ear_adapter.recording_intake import (
    IntakeInvalid,
    RecordingIntake,
)
from ear_adapter.recording_intake import (
    reference_reader as reference_reader,
)
from ear_adapter.task_placement import processor_phases

AUDIO = "recording_audio"
SELECTIONS = {
    "audio_speech": {"speech_enabled": True, "ambient_enabled": False},
    "audio_ambient": {"speech_enabled": False, "ambient_enabled": True},
    "audio_both": {"speech_enabled": True, "ambient_enabled": True},
}


def enqueue_audio(
    intake: RecordingIntake,
    job: Delivery,
    stream: BinaryIO,
    *,
    processor_settings: Mapping[str, object] | None = None,
    reference: bool = False,
) -> Literal["hold"] | None:
    material = job.material
    if (material.kind, material.version) != (AUDIO, 1):
        raise MaterialUnavailable("recording worker cannot consume this route")
    if reference:
        prior = intake.material_status(job.source, job.id)
        if prior is not None:
            prior_id = str(prior["id"])
            if job.id in (
                intake.original_id(prior_id),
                intake.processing_original_id(prior_id),
            ):
                return "hold"  # Recover a crash between spool commit and inbox handoff.
        if job.target in SELECTIONS:
            processor_settings = SELECTIONS[job.target]
    if processor_settings is not None and not processor_phases(processor_settings):
        # The original remains in the account inbox. No job can later be backfilled.
        return
    identity = f"source-material-v1:{job.id}"
    try:
        receipt = intake.accept(
            stream,
            collection_channel_id=job.source,
            source="source_material",
            source_id=identity,
            started_at=material.captured_at,
            ended_at=material.ended_at,
            media_type=material.media_type,
            processor_settings=processor_settings,
            original_id=job.id if reference else None,
        )
        if reference and job.id in (
            intake.original_id(receipt.id),
            intake.processing_original_id(receipt.id),
        ):
            return "hold"
        return None
    except IntakeInvalid:
        raise InvalidPayload("invalid recording material") from None


def dispatch(root: Path, target: str, recording_root: Path) -> str:
    recording = RecordingIntake(recording_root)

    def audio(job: Delivery, stream: BinaryIO) -> None:
        enqueue_audio(recording, job, stream)

    return Inbox(root).deliver_once(target, audio)
