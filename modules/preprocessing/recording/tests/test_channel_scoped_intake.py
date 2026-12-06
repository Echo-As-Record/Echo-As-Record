"""Independent logical recordings may share a blob but never a queue job."""

from io import BytesIO
from pathlib import Path

from ear_adapter.recording_intake import RecordingIntake


def test_channel_scoped_receipt_and_worker_claim(tmp_path: Path) -> None:
    intake = RecordingIntake(tmp_path / "spool")
    intake.arm_new_uploads()
    synthetic_container = b"RIFF\x04\x00\x00\x00WAVE"

    def submit(channel: str):
        return intake.accept(
            BytesIO(synthetic_container),
            collection_channel_id=channel,
            source="source_material",
            source_id="same-local-id",
            started_at="2026-12-06T06:00:00Z",
            ended_at="2026-12-06T06:00:01Z",
            media_type="audio/wav",
        )

    a = submit("phone:synthetic-a")
    b = submit("phone:synthetic-b")
    assert a.id != b.id
    assert not a.duplicate and not b.duplicate
    for channel, expected in (("phone:synthetic-a", a), ("phone:synthetic-b", b)):
        repeat = submit(channel)
        assert repeat.duplicate and repeat.id == expected.id
    with intake.worker() as worker:
        first = worker.claim()
        second = worker.claim()
        assert first is not None and second is not None
        assert (first.collection_channel_id, first.id) == ("phone:synthetic-a", a.id)
        assert (second.collection_channel_id, second.id) == ("phone:synthetic-b", b.id)
        assert first.relative_path == second.relative_path
        assert worker.claim() is None
