"""Caller-supplied event context and input checks survive remote replay."""

from unittest.mock import Mock

from ear_contracts import new_id
from ear_storage_client import Context
from ear_storage_client.batch import BatchPending, append_record_batch
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.remote_errors import CommitUnknown
from ear_storage_client.testing import make_sequential


def test_uncertain_batch_replay_requires_input_and_preserves_context(monkeypatch):
    remote = Mock(spec=RemoteStorageClient)
    remote.write.side_effect = CommitUnknown("same-request")
    monkeypatch.setattr("ear_storage_client.batch.time.sleep", lambda _: None)
    context = Context.feedback(new_id())
    checks = iter((True, False))
    result = append_record_batch(
        [make_sequential("sample", start="2026-10-29T06:00:00Z")],
        storage=remote,
        context=context,
        can_retry=lambda: next(checks),
    )
    assert isinstance(result, BatchPending)
    first, replay = remote.write.call_args_list
    assert replay.args[0] is first.args[0]
    assert first.args[1] is replay.args[1] is context
    assert replay.kwargs["request_id"] == "same-request"
    assert "未重放" in result.reason
    assert "audio_ref" not in result.reason
