"""Deliver audio materials to the native recording spool."""

from pathlib import Path
from typing import BinaryIO

from ear_materials import Delivery, Inbox, InvalidPayload, MaterialUnavailable

from ear_adapter.recording_intake import IntakeInvalid, RecordingIntake

AUDIO = "recording_audio"


def enqueue_audio(intake: RecordingIntake, job: Delivery, stream: BinaryIO) -> None:
    material = job.material
    if (material.kind, material.version) != (AUDIO, 1):
        raise MaterialUnavailable("recording worker cannot consume this route")
    identity = f"source-material-v1:{job.id}"
    try:
        intake.accept(
            stream,
            collection_channel_id=job.source,
            source="source_material",
            source_id=identity,
            started_at=material.captured_at,
            ended_at=material.ended_at,
            media_type=material.media_type,
        )
    except IntakeInvalid:
        raise InvalidPayload("invalid recording material") from None


def dispatch(root: Path, target: str, recording_root: Path) -> str:
    recording = RecordingIntake(recording_root)

    def audio(job: Delivery, stream: BinaryIO) -> None:
        enqueue_audio(recording, job, stream)

    return Inbox(root).deliver_once(target, audio)
