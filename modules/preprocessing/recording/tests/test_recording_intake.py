from __future__ import annotations

import gzip
import io
import os
import sqlite3
import stat
import subprocess
import sys
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from typing import BinaryIO

import pytest
from ear_adapter import recording_intake as ri
from ear_adapter.recording_intake import (
    IntakeConflict,
    IntakeInvalid,
    IntakeStorageError,
    ProcessingRetry,
    PublicationRejected,
    RecordingIntake,
    RecordingJob,
    WorkerBusy,
    phone_source_id,
)
from ear_storage_client import CommitUnknown

START = "2026-01-02T03:04:05Z"
END = "2026-01-02T03:04:07Z"


def wav(byte: bytes = b"\x01") -> bytes:
    dest = io.BytesIO()
    with wave.open(dest, "wb") as writer:
        writer.setparams((1, 2, 16000, 0, "NONE", ""))
        writer.writeframes(byte * 64000)
    return dest.getvalue()


def submit(
    intake: RecordingIntake, data: bytes | None = None, **metadata: str | None
) -> ri.Receipt:
    fields = dict(
        collection_channel_id="synthetic:1",
        source="web",
        source_id=None,
        started_at=START,
        media_type="audio/wav",
    )
    fields.update(metadata)
    return intake.accept(io.BytesIO(wav() if data is None else data), **fields)  # type: ignore


def test_duplicate_canonical_start_and_end_different_source(tmp_path: Path) -> None:
    root = tmp_path / "spool"
    intake = RecordingIntake(root)
    intake.arm_new_uploads()
    first = submit(intake, ended_at=END)
    again = submit(
        RecordingIntake(root),
        source="phone",
        source_id="segment:1",
        started_at="2026-01-01T20:04:05.000000-07:00",
        ended_at="2026-01-01T20:04:07.000000-07:00",
        media_type="audio/x-wav",
    )
    assert (first.id, False, "queued") == (first.id, first.duplicate, first.state)
    assert again == ri.Receipt(first.id, True, "queued")
    assert intake.get(first.id) == dict(id=first.id, state="queued", attempts=0, error=None)
    assert intake.get("../some/private/input") is None
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    with intake.worker() as worker:
        job = worker.claim()
        assert job is not None and job.ended_at == END and job.started_at == START
        assert job.media_type == "audio/wav"
        path = root / job.relative_path
        assert path.read_bytes() == wav()
        assert stat.S_IMODE(path.stat().st_mode) == 0o400
        assert worker.claim() is None


def test_same_phone_id_changed_known_end_is_conflict_before_copy(tmp_path: Path) -> None:
    class Unreadable(io.BytesIO):
        def read(self, n: int | None = -1) -> bytes:
            pytest.fail("conflicting source metadata read from stream")

    root = tmp_path / "spool"
    RecordingIntake(root).arm_new_uploads()
    source_id = phone_source_id("phone", "group", 0, "audio")
    first = submit(RecordingIntake(root), source="phone", source_id=source_id, ended_at=END)
    intake = RecordingIntake(root)
    with pytest.raises(IntakeConflict, match="end conflict"):
        intake.accept(
            Unreadable(wav()),
            collection_channel_id="synthetic:1",
            source="phone",
            source_id=source_id,
            started_at="2026-01-01T20:04:05-07:00",
            ended_at="2026-01-01T20:04:07.000001-07:00",
            media_type="audio/wav",
        )
    assert submit(
        intake,
        source="phone",
        source_id=source_id,
        ended_at="2026-01-01T20:04:07-07:00",
    ) == ri.Receipt(first.id, True, "queued")
    assert intake.get(first.id) == dict(id=first.id, state="queued", attempts=0, error=None)
    assert len(list((root / "blobs").iterdir())) == 1
    with intake.worker() as worker:
        job = worker.claim()
        assert job is not None and job.ended_at == END
        assert worker.claim() is None


def test_conflicting_known_end_never_binds_new_source_id(tmp_path: Path) -> None:
    intake = RecordingIntake(tmp_path / "spool")
    first = submit(intake, ended_at=END)
    with pytest.raises(IntakeConflict, match="end conflict"):
        submit(intake, source="phone", source_id="not-yet", ended_at="2026-01-02T03:04:08Z")
    assert not submit(
        intake, wav(b"\x02"), source="phone", source_id="not-yet", ended_at=END
    ).duplicate
    assert intake.get(first.id) == dict(id=first.id, state="queued", attempts=0, error=None)


def test_conflicting_timestamp_never_binds_new_source_id(tmp_path: Path) -> None:
    intake = RecordingIntake(tmp_path / "spool")
    submit(intake)
    with pytest.raises(IntakeConflict, match="metadata"):
        submit(intake, source="phone", source_id="not-yet", started_at=END)
    assert not submit(intake, wav(b"\x02"), source="phone", source_id="not-yet").duplicate


def test_duplicate_binds_new_identity_and_changed_content_conflicts(tmp_path: Path) -> None:
    intake = RecordingIntake(tmp_path / "spool")
    first = submit(intake, source_id="same")
    assert submit(intake, source="phone", source_id="same").id == first.id
    with pytest.raises(IntakeConflict, match="identity"):
        submit(intake, wav(b"\x02"), source="phone", source_id="same")
    assert len(list((intake.root / "blobs").iterdir())) == 1


@pytest.mark.parametrize(
    "bad",
    [
        "2026-01-02",
        "2026-01-02T03:04:05",
        "2026-01-02 03:04:05Z",
        "2026-03-00T03:04:05Z",
        "0001-01-01T00:00:00+01:00",
        "2026-01-02T03:04:05+24:00",
        "2026-01-02T03:04:05.0000001Z",
    ],
)
def test_invalid_start_never_reads_stream(tmp_path: Path, bad: str) -> None:
    class Unreadable(io.BytesIO):
        def read(self, n: int | None = -1) -> bytes:
            pytest.fail("invalid metadata read from stream")

    intake = RecordingIntake(tmp_path / "spool")
    with pytest.raises(IntakeInvalid, match="time"):
        intake.accept(
            Unreadable(),
            collection_channel_id="synthetic:1",
            source="web",
            source_id=None,
            started_at=bad,
            media_type="audio/wav",
        )


@pytest.mark.parametrize(
    "metadata",
    [
        dict(source="/bad"),
        dict(source_id="../secret"),
        dict(ended_at=START),
        dict(ended_at="2026-01-01T03:04:00Z"),
        dict(media_type="application/gzip"),
        dict(kind="other"),
    ],
)
def test_other_invalid_metadata_never_reads(tmp_path: Path, metadata: dict[str, str]) -> None:
    class Unreadable(io.BytesIO):
        def read(self, n: int | None = -1) -> bytes:
            pytest.fail("invalid metadata read from stream")

    intake = RecordingIntake(tmp_path / "spool")
    fields = dict(
        collection_channel_id="synthetic:1",
        source="web",
        source_id=None,
        started_at=START,
        media_type="audio/wav",
    )
    fields.update(metadata)
    with pytest.raises(IntakeInvalid):
        intake.accept(Unreadable(), **fields)  # type: ignore


@pytest.mark.parametrize("data", [b"", b"RIFF\x00\x00\x00\x00NOPE", b"private file contents"])
def test_invalid_audio_does_not_publish_blob(tmp_path: Path, data: bytes) -> None:
    intake = RecordingIntake(tmp_path / "spool")
    with pytest.raises(IntakeInvalid):
        submit(intake, data)
    assert not list((intake.root / "blobs").iterdir())


def test_mp4_header(tmp_path: Path) -> None:
    intake = RecordingIntake(tmp_path / "spool")
    # Synthetic admission header, not a decoded audio track.
    payload = b"\x00\x00\x00\x14ftypM4A \x00\x00\x00\x00M4A \x00\x00\x00\x08mdat"
    assert submit(intake, payload, media_type="audio/mp4").state == "queued"
    with pytest.raises(IntakeInvalid):
        submit(intake, wav(), media_type="audio/mp4")


def test_limits_and_stream_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    intake = RecordingIntake(tmp_path / "spool")
    monkeypatch.setattr(ri, "MAX_AUDIO_BYTES", 16)
    sizes: list[int | None] = []

    class ReadSizes(io.BytesIO):
        def read(self, n: int | None = -1) -> bytes:
            sizes.append(n)
            return super().read(n)

    with pytest.raises(IntakeInvalid, match="size limit"):
        intake.accept(
            ReadSizes(wav()),
            collection_channel_id="synthetic:1",
            source="web",
            source_id=None,
            started_at=START,
            media_type="audio/wav",
        )
    assert sizes == [17]

    class BadStream(io.BytesIO):
        def read(self, n: int | None = -1) -> bytes:
            raise OSError("private filename")

    with pytest.raises(IntakeInvalid, match=r"^recording stream read failed$"):
        intake.accept(
            BadStream(),
            collection_channel_id="synthetic:1",
            source="web",
            source_id=None,
            started_at=START,
            media_type="audio/wav",
        )
    assert not list((intake.root / "blobs").iterdir())


def test_phone_identity_and_archive(tmp_path: Path) -> None:
    audio_key = phone_source_id("Some-Phone", "Group", 0, "audio")
    ctx_key = phone_source_id("some-phone", "Group", 0, "context")
    assert audio_key == phone_source_id("some-phone", "Group", 0, "audio")
    assert audio_key != phone_source_id("some-phone", "group", 0, "audio")
    assert audio_key != ctx_key
    intake = RecordingIntake(tmp_path / "spool")
    intake.arm_new_uploads()
    ctx = submit(
        intake,
        gzip.compress(b'{"synthetic":true}\n'),
        source="phone",
        source_id=ctx_key,
        kind="context",
        media_type="application/gzip",
    )
    assert ctx.state == "archived" and not ctx.duplicate
    with intake.worker() as worker:
        assert worker.claim() is None
    assert intake.get(ctx.id) == dict(id=ctx.id, state="archived", attempts=0, error=None)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"not gzip",
        gzip.compress(b""),
        gzip.compress(b"[]\n"),
        gzip.compress(b"{}"),
        gzip.compress(b"{}\n")[:-1],
        gzip.compress(b'{"number":NaN}\n'),
    ],
)
def test_context_rejects_incomplete_or_not_json_lines(tmp_path: Path, data: bytes) -> None:
    intake = RecordingIntake(tmp_path / "spool")
    with pytest.raises(IntakeInvalid):
        submit(intake, data, media_type="application/gzip", kind="context")


def test_context_inflated_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ri, "MAX_CONTEXT_BYTES", 1024)
    small_compressed = gzip.compress(b"{}\n" * 1024)
    assert len(small_compressed) < 1024
    intake = RecordingIntake(tmp_path / "spool")
    with pytest.raises(IntakeInvalid, match="phone context"):
        submit(intake, small_compressed, media_type="application/gzip", kind="context")


@pytest.mark.parametrize("where", ["root", "ancestor", "blobs", "db", "journal", "lock", "blob"])
def test_symlinks_are_rejected(tmp_path: Path, where: str) -> None:
    root = tmp_path / "spool"
    external = tmp_path / "outside"
    external.mkdir(mode=0o700)
    if where == "ancestor":
        root.symlink_to(external)
        with pytest.raises(IntakeStorageError):
            RecordingIntake(root / "spool")
        assert not list(external.iterdir())
        return
    if where == "root":
        root.symlink_to(external)
        with pytest.raises(IntakeStorageError):
            RecordingIntake(root)
        return
    intake = RecordingIntake(root)
    if where == "blobs":
        (root / "blobs").rmdir()
        (root / "blobs").symlink_to(external)
    elif where in ("db", "journal", "lock"):
        name = {"db": "intake.sqlite3", "journal": "intake.sqlite3-journal", "lock": "worker.lock"}[
            where
        ]
        path = root / name
        path.unlink(missing_ok=True)
        path.symlink_to(external)
    else:
        submit(intake)
        blob = next((root / "blobs").iterdir())
        blob.unlink()
        blob.symlink_to(external)
    with pytest.raises(IntakeStorageError):
        if where == "lock":
            with intake.worker():
                pytest.fail("unsafe worker lock")
        else:
            submit(intake)
    assert not list(external.iterdir())


def test_insecure_modes_and_hard_links(tmp_path: Path) -> None:
    root = tmp_path / "spool"
    root.mkdir()
    root.chmod(0o755)  # Explicitly construct the unsafe fixture even under umask 077.
    with pytest.raises(IntakeStorageError):
        RecordingIntake(root)
    root.chmod(0o700)
    intake = RecordingIntake(root)
    submit(intake)
    blob = next((root / "blobs").iterdir())
    os.link(blob, tmp_path / "second-link")
    with pytest.raises(IntakeStorageError):
        submit(intake)


def test_concurrent_duplicate_receipts_one_job(tmp_path: Path) -> None:
    root = tmp_path / "spool"
    barrier = Barrier(6)

    def send(index: int) -> ri.Receipt:
        barrier.wait(timeout=5)
        return submit(RecordingIntake(root), source_id=f"request-{index}")

    with ThreadPoolExecutor(max_workers=6) as pool:
        receipts = list(pool.map(send, range(6)))
    assert len({r.id for r in receipts}) == 1
    assert sum(not r.duplicate for r in receipts) == 1
    assert len(list((root / "blobs").iterdir())) == 1


def test_fsync_directory_failure_leaves_reusable_orphan_without_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intake = RecordingIntake(tmp_path / "spool")
    intake.arm_new_uploads()
    original = os.fsync

    def failed_fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("private filesystem path")
        original(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", failed_fsync)
        with pytest.raises(IntakeStorageError, match=r"^recording spool unavailable or unsafe$"):
            submit(intake, source_id="retry")
    with intake.worker() as worker:
        assert worker.claim() is None
    assert len(list((intake.root / "blobs").iterdir())) == 1
    assert not submit(RecordingIntake(intake.root), source_id="retry").duplicate
    assert submit(intake, source_id="retry").duplicate


def test_queue_failure_rolls_back_job_and_binding(tmp_path: Path) -> None:
    intake = RecordingIntake(tmp_path / "spool")
    with sqlite3.connect(intake.root / "intake.sqlite3") as db:
        db.execute("""CREATE TRIGGER fail_binding BEFORE INSERT ON source_bindings
                      BEGIN SELECT RAISE(ABORT, 'sensitive injected failure'); END""")
        with pytest.raises(IntakeStorageError, match=r"^recording spool unavailable or unsafe$"):
            submit(intake, source_id="retry")
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM source_bindings").fetchone() == (0,)
        db.execute("DROP TRIGGER fail_binding")
    assert not submit(intake, source_id="retry").duplicate


def test_worker_lifetime_and_persisted_preparation(tmp_path: Path) -> None:
    intake = RecordingIntake(tmp_path / "spool")
    intake.arm_new_uploads()
    receipt = submit(intake)
    with intake.worker() as worker:
        job = worker.claim()
        assert job is not None
        with pytest.raises(WorkerBusy), intake.worker():
            pass
        with worker.open_audio(job) as stream:
            assert stream.read() == wav()
        worker.save_result(job, {"transcript": "private words"})
        with pytest.raises(IntakeStorageError):
            worker.save_result(job, {"transcript": "overwritten"})
    with pytest.raises(IntakeStorageError):
        worker.claim()

    def no_prepare(_job: RecordingJob, _stream: BinaryIO) -> dict[str, object]:
        pytest.fail("saved result was not reused")

    def publish(job: RecordingJob, result: dict[str, object]) -> None:
        assert job.attempt == 2 and result == {"transcript": "private words"}
        assert intake.get(job.id) == dict(id=job.id, state="committing", attempts=2, error=None)

    with RecordingIntake(intake.root).worker() as restarted:
        with pytest.raises(IntakeStorageError):
            restarted.finish(job, state="failed")
        assert restarted.run_one(no_prepare, publish)
        assert not restarted.run_one(no_prepare, publish)
    assert intake.get(receipt.id) == dict(id=receipt.id, state="succeeded", attempts=2, error=None)


def _process_death(root: Path, marker: Path, state: str) -> None:
    with RecordingIntake(root).worker() as worker:
        job = worker.claim()
        assert job is not None
        worker.save_result(job, {"private": "persisted recognition"})
        worker.begin_commit(job)
        if state == "after_write":
            with marker.open("ab") as f:
                f.write(b"write\n")
                f.flush()
                os.fsync(f.fileno())
        os._exit(53)


@pytest.mark.parametrize("state", ["before_write", "after_write"])
def test_process_death_after_fence_never_replays(tmp_path: Path, state: str) -> None:
    intake = RecordingIntake(tmp_path / "spool")
    intake.arm_new_uploads()
    receipt = submit(intake)
    marker = tmp_path / "authoritative-write"
    process = subprocess.run(
        [
            sys.executable,
            "-c",
            "import runpy, sys; from pathlib import Path; "
            'runpy.run_path(sys.argv[1])["_process_death"]('
            "Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])",
            __file__,
            str(intake.root),
            str(marker),
            state,
        ],
        timeout=15,
        check=False,
    )
    assert process.returncode == 53
    assert marker.exists() == (state == "after_write")
    assert intake.get(receipt.id) == dict(id=receipt.id, state="committing", attempts=1, error=None)
    with RecordingIntake(intake.root).worker() as worker:
        assert worker.claim() is None
        assert worker.get_result(receipt.id) == {"private": "persisted recognition"}
    assert intake.get(receipt.id) == dict(
        id=receipt.id, state="blocked", attempts=1, error="commit_unknown"
    )
    assert submit(intake).state == "blocked"
    if marker.exists():
        assert marker.read_bytes() == b"write\n"


def _prepare(_job: RecordingJob, _audio: BinaryIO) -> dict[str, object]:
    return {"private": "model output"}


def test_phone_mp4_end_allowance_does_not_change_declaration_identity(tmp_path: Path) -> None:
    intake = RecordingIntake(tmp_path / "spool")
    intake.arm_new_uploads()
    payload = b"\x00\x00\x00\x14ftypM4A \x00\x00\x00\x00M4A \x00\x00\x00\x08mdat"
    fields = {"collection_channel_id": "phone:synthetic", "media_type": "audio/mp4"}
    receipt = submit(intake, payload, **fields)
    with intake.worker() as worker:
        assert worker.run_one(lambda job, audio: {ri.DECODED_END_KEY: END})
    with pytest.raises(IntakeConflict):
        submit(intake, payload, ended_at="2026-01-02T03:04:06.799999Z", **fields)
    assert submit(intake, payload, ended_at="2026-01-02T03:04:06.800Z", **fields).id == receipt.id
    with pytest.raises(IntakeConflict):
        submit(intake, payload, ended_at=END, **fields)
    assert ri.media_end_tolerance("phone:synthetic", "audio/wav") == ri.MEDIA_END_TOLERANCE
    assert ri.media_end_tolerance("web:synthetic", "audio/mp4") == ri.MEDIA_END_TOLERANCE


def test_legacy_web_result_without_decoded_end_fails_closed(tmp_path: Path) -> None:
    intake = RecordingIntake(tmp_path / "spool")
    intake.arm_new_uploads()
    first = submit(intake)
    # The v1 spool can contain results saved before explicit decoded-end evidence.
    with intake.worker() as worker:
        assert worker.run_one(_prepare)
    with pytest.raises(IntakeConflict, match="cannot be verified"):
        submit(intake, source="phone", source_id="not-yet", ended_at=END)
    assert submit(intake) == ri.Receipt(first.id, True, "succeeded")
    assert not submit(
        intake, wav(b"\x02"), source="phone", source_id="not-yet", ended_at=END
    ).duplicate
    assert intake.get(first.id) == dict(id=first.id, state="succeeded", attempts=1, error=None)


@pytest.mark.parametrize(
    "error",
    [
        CommitUnknown("private id"),
        RuntimeError("private error"),
        PublicationRejected("private rejection"),
    ],
)
def test_publish_exception_preserves_result(tmp_path: Path, error: Exception) -> None:
    intake = RecordingIntake(tmp_path / "spool")
    intake.arm_new_uploads()
    receipt = submit(intake)

    def publisher(_job: RecordingJob, _result: dict[str, object]) -> None:
        raise error

    with intake.worker() as worker:
        assert worker.run_one(_prepare, publisher)
        assert worker.get_result(receipt.id) == {"private": "model output"}
        assert not worker.run_one(_prepare, publisher)
    rejected = isinstance(error, PublicationRejected)
    assert intake.get(receipt.id) == dict(
        id=receipt.id,
        state="failed" if rejected else "blocked",
        attempts=1,
        error="publication_rejected" if rejected else "commit_unknown",
    )


def test_retry_is_bounded_with_backoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    intake = RecordingIntake(tmp_path / "spool")
    intake.arm_new_uploads()
    receipt = submit(intake)
    now = 100.0
    monkeypatch.setattr(ri.time, "time", lambda: now)

    def retry(_job: RecordingJob, _audio: BinaryIO) -> dict[str, object]:
        raise ProcessingRetry("private retry reason")

    with intake.worker() as worker:
        assert worker.run_one(retry)
        assert not worker.run_one(retry)
        now += 2
        assert worker.run_one(retry)
        assert not worker.run_one(retry)
        now += 4
        assert worker.run_one(retry)
        assert not worker.run_one(retry)
    assert intake.get(receipt.id) == dict(
        id=receipt.id, state="failed", attempts=3, error="retry_exhausted"
    )


def test_worker_cannot_retry_after_entering_commit(tmp_path: Path) -> None:
    intake = RecordingIntake(tmp_path / "spool")
    intake.arm_new_uploads()
    submit(intake)
    with intake.worker() as worker:
        job = worker.claim()
        assert job is not None
        with pytest.raises(IntakeStorageError):
            worker.begin_commit(job)
        worker.save_result(job, {})
        worker.begin_commit(job)
        with pytest.raises(IntakeStorageError):
            worker.finish(job, state="retry")


def test_corrupted_blob_never_reaches_prepare(tmp_path: Path) -> None:
    intake = RecordingIntake(tmp_path / "spool")
    intake.arm_new_uploads()
    receipt = submit(intake)
    blob = next((intake.root / "blobs").iterdir())
    blob.chmod(0o600)
    blob.write_bytes(wav(b"\x99"))
    blob.chmod(0o400)
    with intake.worker() as worker:
        with pytest.raises(IntakeStorageError, match="content mismatch"):
            worker.run_one(_prepare)
        assert worker.get_result(receipt.id) is None


def test_bound_identity_metadata_conflict_never_reads(tmp_path: Path) -> None:
    class Unreadable(io.BytesIO):
        def read(self, n: int | None = -1) -> bytes:
            pytest.fail("conflicting source metadata read from stream")

    intake = RecordingIntake(tmp_path / "spool")
    submit(intake, source_id="bound")
    with pytest.raises(IntakeConflict, match="source metadata"):
        intake.accept(
            Unreadable(),
            collection_channel_id="synthetic:1",
            source="web",
            source_id="bound",
            started_at=END,
            media_type="audio/wav",
        )


def test_fsync_file_failure_leaves_no_job_or_blob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intake = RecordingIntake(tmp_path / "spool")
    intake.arm_new_uploads()
    original = os.fsync

    def failed_fsync(fd: int) -> None:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("private filesystem path")
        original(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", failed_fsync)
        with pytest.raises(IntakeStorageError):
            submit(intake, source_id="retry")
    assert not list((intake.root / "blobs").iterdir())
    with intake.worker() as worker:
        assert worker.claim() is None
    assert not submit(intake, source_id="retry").duplicate


def test_v2_spool_reads_without_mutation_and_upgrades_preserving_inode(
    tmp_path: Path,
) -> None:
    import json
    import re
    import uuid
    from contextlib import closing

    root = tmp_path / "spool"
    intake = RecordingIntake(root)
    intake.arm_new_uploads()
    first = submit(intake, source_id="legacy", ended_at=END)
    ref_oid = str(uuid.uuid4())
    ref_job = intake.accept(
        io.BytesIO(wav(b"\x02")),
        collection_channel_id="synthetic:1",
        source="source_material",
        source_id=f"source-material-v1:{ref_oid}",
        started_at=START,
        ended_at=END,
        media_type="audio/wav",
        processor_settings={"speech_enabled": True, "ambient_enabled": False},
        original_id=ref_oid,
    )

    def reject(_job: RecordingJob, _result: dict[str, object]) -> None:
        raise PublicationRejected("legacy rejection")

    def copy_ref(_c: str, _r: str, _h: str, _s: int, out: BinaryIO) -> None:
        out.write(wav(b"\x02"))

    with ri.reference_reader(copy_ref), intake.worker() as worker:
        worker.enable_split_processors(recover=True)
        assert worker.run_one(_prepare, reject)
        assert worker.run_one(lambda _j, _a: {ri.SPLIT_SETTINGS_KEY: {}})

    database = root / "intake.sqlite3"
    tables = (
        "jobs",
        "source_bindings",
        "material_references",
        "processor_selection",
        "processor_jobs",
        "audio_cutover",
        "processor_cutover",
    )
    with closing(sqlite3.connect(database)) as conn:
        dump = list(conn.iterdump())
    legacy = tmp_path / "legacy.sqlite"
    with closing(sqlite3.connect(legacy)) as conn:
        for statement in dump:
            if re.match(r'CREATE TABLE\s+"?jobs"?\s*\(', statement, re.IGNORECASE):
                statement = statement.rstrip().removesuffix(";")
                assert statement.endswith(")")
                statement = statement[:-1] + ", UNIQUE(collection_channel_id, digest));"
            elif re.match(r"CREATE\s+(?:UNIQUE\s+)?INDEX\b", statement, re.IGNORECASE):
                if re.search(r'\bON\s+"?jobs"?\s*\(', statement, re.IGNORECASE) and re.search(
                    r"\bdigest\b", statement, re.IGNORECASE
                ):
                    continue
            conn.execute(statement)
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        before = {table: conn.execute(f"SELECT * FROM {table}").fetchall() for table in tables}
        old_seq, saved = conn.execute(
            "SELECT seq, result FROM jobs WHERE id = ?", (first.id,)
        ).fetchone()
        assert json.loads(saved) == {"private": "model output"}

    legacy.chmod(0o600)
    legacy.replace(database)
    inode = database.stat().st_ino
    original_bytes = database.read_bytes()
    xattr = "user.ear-recording-v1"
    has_xattr = False
    if sys.platform.startswith("linux"):
        try:
            os.setxattr(database, xattr, b"x" * 32)
            has_xattr = True
        except OSError:
            pass

    reopened = RecordingIntake(root, create=False)
    failed = dict(id=first.id, state="failed", attempts=1, error="publication_rejected")
    assert reopened.get(first.id) == failed
    assert reopened.recent_receipts()
    assert reopened.material_status("synthetic:1", ref_oid) is not None
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (2,)
    assert database.stat().st_ino == inode
    assert database.read_bytes() == original_bytes

    retry = submit(reopened, source_id="new-generation")
    assert retry == ri.Receipt(retry.id, False, "queued")
    assert retry.id not in (first.id, ref_job.id)
    assert database.stat().st_ino == inode
    assert stat.S_IMODE(database.stat().st_mode) == 0o600
    if has_xattr:
        assert os.getxattr(database, xattr) == b"x" * 32
    assert reopened.get(first.id) == failed
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (3,)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        for table, rows in before.items():
            after = conn.execute(f"SELECT * FROM {table}").fetchall()
            assert all(row in after for row in rows), table
        seq, ended_at = conn.execute(
            "SELECT seq, ended_at FROM jobs WHERE id = ?", (retry.id,)
        ).fetchone()
        assert seq > old_seq
        assert ended_at == END


def test_failed_audio_resubmission_generations_states_and_backends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uuid

    now = 100.0
    monkeypatch.setattr(ri.time, "time", lambda: now)

    def fail_processing(_job: RecordingJob, _audio: BinaryIO) -> dict[str, object]:
        raise RuntimeError("private preparation failure")

    def retry_processing(_job: RecordingJob, _audio: BinaryIO) -> dict[str, object]:
        raise ProcessingRetry("private transient failure")

    def reject(_job: RecordingJob, _result: dict[str, object]) -> None:
        raise PublicationRejected("private rejection")

    def uncertain(_job: RecordingJob, _result: dict[str, object]) -> None:
        raise CommitUnknown("private commit status")

    for error in ("processing_failed", "retry_exhausted", "publication_rejected"):
        for new_source in (None, "unbound"):
            intake = RecordingIntake(tmp_path / f"{error}-{new_source}")
            intake.arm_new_uploads()
            old = submit(intake, source_id="bound", ended_at=END)
            with intake.worker() as worker:
                if error == "processing_failed":
                    assert worker.run_one(fail_processing)
                elif error == "retry_exhausted":
                    for delay in (0, 2, 4):
                        now += delay
                        assert worker.run_one(retry_processing)
                else:
                    assert worker.run_one(_prepare, reject)

            failed = intake.get(old.id)
            assert failed is not None
            assert failed["state"] == "failed" and failed["error"] == error
            assert submit(intake, source_id="bound") == ri.Receipt(old.id, True, "failed")
            with pytest.raises(IntakeConflict):
                submit(intake, wav(b"\x02"), source_id="bound")
            with pytest.raises(IntakeConflict):
                submit(intake, ended_at="2026-01-02T03:04:08Z")

            new = submit(intake, source_id=new_source)
            assert new.id != old.id
            assert new == ri.Receipt(new.id, False, "queued")
            assert submit(intake) == ri.Receipt(new.id, True, "queued")
            assert submit(intake, source_id="bound") == ri.Receipt(old.id, True, "failed")
            assert intake.get(old.id) == failed
            with intake.worker(after=1) as worker:
                job = worker.claim()
                assert job is not None and job.id == new.id and job.ended_at == END
                assert submit(intake) == ri.Receipt(new.id, True, "processing")
                worker.save_result(job, {})
                worker.begin_commit(job)
                assert submit(intake) == ri.Receipt(new.id, True, "committing")

    for state, publisher in (("blocked", uncertain), ("succeeded", None)):
        intake = RecordingIntake(tmp_path / state)
        intake.arm_new_uploads()
        receipt = submit(intake)
        with intake.worker() as worker:
            assert worker.run_one(_prepare, publisher)
        assert submit(intake, source_id="unbound") == ri.Receipt(receipt.id, True, state)

    def copy_wav(_c: str, _r: str, _h: str, _s: int, out: BinaryIO) -> None:
        out.write(wav())

    # Succeeded anchor with a failed split processor phase must NOT revive the anchor.
    split_intake = RecordingIntake(tmp_path / "split-phase-failed")
    split_intake.arm_new_uploads()
    oid_a = str(uuid.uuid4())
    split_rec = split_intake.accept(
        io.BytesIO(wav()),
        collection_channel_id="synthetic:1",
        source="source_material",
        source_id=f"source-material-v1:{oid_a}",
        started_at=START,
        ended_at=END,
        media_type="audio/wav",
        processor_settings={"speech_enabled": True, "ambient_enabled": False},
        original_id=oid_a,
    )
    with ri.reference_reader(copy_wav), split_intake.worker() as worker:
        worker.enable_split_processors(recover=True)
        assert worker.run_one(lambda _j, _a: {ri.SPLIT_SETTINGS_KEY: {}})
        assert worker.run_processor(
            lambda _j, _a, _p, _f: {},
            lambda _j, _r, _p: (_ for _ in ()).throw(PublicationRejected("stage reject")),
        )
    # Also verifies a blob-mode duplicate on a reference-backed job requires no spool blob.
    assert submit(split_intake, source_id="blob-alias", ended_at=END) == ri.Receipt(
        split_rec.id, True, "succeeded"
    )
    assert not list((split_intake.root / "blobs").iterdir())

    # Reference -> blob and blob -> reference transitions across failed generations.
    trans_intake = RecordingIntake(tmp_path / "backend-transitions")
    trans_intake.arm_new_uploads()
    oid_1 = str(uuid.uuid4())
    gen1 = trans_intake.accept(
        io.BytesIO(wav()),
        collection_channel_id="synthetic:1",
        source="source_material",
        source_id=f"source-material-v1:{oid_1}",
        started_at=START,
        media_type="audio/wav",
        processor_settings={"speech_enabled": True},
        original_id=oid_1,
    )
    with ri.reference_reader(copy_wav), trans_intake.worker() as worker:
        assert worker.run_one(fail_processing)
    with pytest.raises(IntakeConflict, match="cannot be verified"):
        submit(trans_intake, source_id="late-end", ended_at=END)
    gen2 = submit(trans_intake, source_id="blob-gen2")
    assert gen2 == ri.Receipt(gen2.id, False, "queued") and gen2.id != gen1.id
    assert trans_intake.original_id(gen2.id) is None
    assert len(list((trans_intake.root / "blobs").iterdir())) == 1
    with trans_intake.worker() as worker:
        assert worker.run_one(fail_processing)
    oid_2 = str(uuid.uuid4())
    gen3 = trans_intake.accept(
        io.BytesIO(wav()),
        collection_channel_id="synthetic:1",
        source="source_material",
        source_id=f"source-material-v1:{oid_2}",
        started_at=START,
        media_type="audio/wav",
        processor_settings={"speech_enabled": True},
        original_id=oid_2,
    )
    assert gen3 == ri.Receipt(gen3.id, False, "queued") and gen3.id != gen2.id
    assert trans_intake.original_id(gen3.id) == oid_2
    assert trans_intake.original_id(gen1.id) == oid_1

    # Context jobs remain archived duplicates.
    ctx_payload = gzip.compress(b'{"k":1}\n')
    ctx1 = trans_intake.accept(
        io.BytesIO(ctx_payload),
        collection_channel_id="synthetic:1",
        source="phone",
        source_id="ctx-1",
        started_at=START,
        media_type="application/gzip",
        kind="context",
    )
    ctx2 = trans_intake.accept(
        io.BytesIO(ctx_payload),
        collection_channel_id="synthetic:1",
        source="phone",
        source_id="ctx-2",
        started_at=START,
        media_type="application/gzip",
        kind="context",
    )
    assert ctx2 == ri.Receipt(ctx1.id, True, "archived")


def test_split_processor_precommit_failure_recovers_on_new_reupload_and_interrupt(
    tmp_path: Path,
) -> None:
    import hashlib

    from ear_adapter.material_processing import enqueue_audio
    from ear_contracts.source_material import Material
    from ear_materials import Inbox, Policy, Route
    from ear_materials.originals import OriginalRequest

    inbox_dir = tmp_path / "materials"
    inbox_dir.mkdir(mode=0o700)
    inbox = Inbox(inbox_dir)
    policy = Policy(
        [
            Route(
                source="desktop:desktop_" + "a" * 32,
                kind="recording_audio",
                versions=(1,),
                target="audio_both",
                max_bytes=10 << 20,
            )
        ]
    )
    channel = "desktop:desktop_" + "a" * 32
    payload = wav()
    digest = hashlib.sha256(payload).hexdigest()

    intake = RecordingIntake(tmp_path / "spool")
    intake.arm_new_uploads()
    with intake._db(write=True) as db:
        intake._install_split(db)

    mat1 = Material(
        kind="recording_audio",
        version=1,
        material_id="cap-1.audio",
        media_type="audio/wav",
        captured_at=START,
        ended_at=END,
    )
    rec1 = inbox.accept(channel, mat1, io.BytesIO(payload), policy)
    assert (
        inbox.deliver_once(
            "speech",
            lambda job, stream: enqueue_audio(intake, job, stream, reference=True),
            kind="recording_audio",
            variants=("audio_both",),
        )
        == "dispatched"
    )
    status1 = intake.material_status(channel, rec1.id)
    assert status1 is not None
    job_id = str(status1["id"])
    assert intake.original_id(job_id) == rec1.id

    def read_from_inbox(src: str, rid: str, sha: str, sz: int, out: BinaryIO) -> None:
        inbox.copy_reference("speech", src, rid, sha, sz, out)

    with ri.reference_reader(read_from_inbox), intake.worker() as worker:
        worker.enable_split_processors(recover=True)
        assert worker.run_one(lambda _j, _a: {ri.SPLIT_SETTINGS_KEY: {}})
        # Ambient succeeds; speech fails 3 times and once via cooperative interrupt.
        assert (
            worker.run_processor(
                lambda _j, _a, phase, _f: (
                    (_ for _ in ()).throw(ri.ProcessingInterrupted())
                    if phase == "speech"
                    else {"ok": True}
                ),
                lambda _j, _r, _p: None,
            )
            is False
        )
        # Interrupted claim returns to queued with attempts=0!
        st_mid = intake.get(job_id)
        assert st_mid is not None
        speech_mid = next(p for p in st_mid["processors"] if p["phase"] == "speech")  # type: ignore[index]
        assert speech_mid["state"] == "queued" and speech_mid["attempts"] == 0

        # Speech runs first (phase DESC): 3 failing attempts -> retry_exhausted, then ambient.
        for _ in range(4):
            with intake._db(write=True) as db:
                db.execute("UPDATE processor_jobs SET ready_at=0 WHERE job_id=?", (job_id,))
            assert worker.run_processor(
                lambda _j, _a, phase, _f: (
                    (_ for _ in ()).throw(RuntimeError("boom"))
                    if phase == "speech"
                    else {"ok": True}
                ),
                lambda _j, _r, _p: None,
            )

    st_failed = intake.material_status(channel, rec1.id)
    assert st_failed is not None
    assert st_failed["processors"] == [
        {"phase": "speech", "state": "failed", "attempts": 3, "error": "retry_exhausted"},
        {"phase": "ambient", "state": "succeeded", "attempts": 1, "error": None},
    ]
    assert intake.material_finished(channel, rec1.id) is True

    # Delete rec1, then verify an ambient-only re-upload does NOT revive speech.
    inbox.originals(
        OriginalRequest(op="delete", id=rec1.id),
        sources={channel},
        finished=intake.material_finished,
    )
    ambient_only_policy = Policy(
        [
            Route(
                source=channel,
                kind="recording_audio",
                versions=(1,),
                target="audio_ambient",
                max_bytes=10 << 20,
            )
        ]
    )
    mat_amb = Material(
        kind="recording_audio",
        version=1,
        material_id="cap-amb.audio",
        media_type="audio/wav",
        captured_at=START,
        ended_at=END,
    )
    rec_amb = inbox.accept(channel, mat_amb, io.BytesIO(payload), ambient_only_policy)
    assert (
        inbox.deliver_once(
            "speech",
            lambda job, stream: enqueue_audio(intake, job, stream, reference=True),
            kind="recording_audio",
            variants=("audio_ambient", "audio_both"),
        )
        == "dispatched"
    )
    st_still_failed = intake.material_status(channel, rec_amb.id)
    assert st_still_failed is not None and st_still_failed["processors"] == st_failed["processors"]
    assert intake.processing_original_id(job_id) == rec1.id

    # Re-uploading with speech authorized revives speech and pins rec2 as input.
    mat2 = Material(
        kind="recording_audio",
        version=1,
        material_id="cap-2.audio",
        media_type="audio/wav",
        captured_at=START,
        ended_at=END,
    )
    rec2 = inbox.accept(channel, mat2, io.BytesIO(payload), policy)
    assert (
        inbox.deliver_once(
            "speech",
            lambda job, stream: enqueue_audio(intake, job, stream, reference=True),
            kind="recording_audio",
            variants=("audio_both",),
        )
        == "dispatched"
    )
    # Anchor job_id and original_id stay intact while processing_original_id points to rec2.
    assert intake.original_id(job_id) == rec1.id
    assert intake.processing_original_id(job_id) == rec2.id
    assert intake.material_finished(channel, rec2.id) is False

    seen_paths: list[str] = []
    with ri.reference_reader(read_from_inbox), intake.worker() as worker:
        worker.enable_split_processors(recover=True)
        assert worker.run_processor(
            lambda job, audio, phase, _f: (
                seen_paths.append(job.relative_path)
                or {"phase": phase, "sha": hashlib.sha256(audio.read()).hexdigest()}
            ),
            lambda _j, res, _p: (
                (_ for _ in ()).throw(AssertionError(res)) if res["sha"] != digest else None
            ),
        )

    # Anchor relative_path stays bound to rec1.id while audio bytes were read cleanly from rec2.id!
    assert seen_paths == [f"materials/{rec1.id}/content.wav"]
    st_recovered = intake.material_status(channel, rec2.id)
    assert st_recovered is not None and st_recovered["id"] == job_id
    assert st_recovered["processors"] == [
        {"phase": "speech", "state": "succeeded", "attempts": 1, "error": None},
        {"phase": "ambient", "state": "succeeded", "attempts": 1, "error": None},
    ]
    assert intake.material_finished(channel, rec2.id) is True
