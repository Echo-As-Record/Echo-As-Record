"""LibreChat frame parser behavior without any preprocessing dependencies."""

import json
from typing import Any

import pytest
from ear_collect_librechat.wire import ProtocolError, RejectedFrame, parse_frame


def _message(mid: str = "m1", cid: str = "c1", **extra: Any) -> str:
    return json.dumps(
        {
            "t": "message",
            "conversation_id": cid,
            "message_id": mid,
            "role": "user",
            "created_at": "2026-11-01T10:00:01.000Z",
            "updated_at": "2026-11-01T10:00:01.000Z",
            "text": "synthetic message",
            **extra,
        }
    )


def test_frames_ignore_unknown_fields_and_validate_identifiers() -> None:
    ok = parse_frame(_message(extra_future_field=1))
    assert not isinstance(ok, RejectedFrame) and ok.t == "message"
    for bad in (
        _message("a b"),
        _message("a/b"),
        _message(".."),
        _message("x" * 201),
        _message("m", "c:1"),
        _message(role="system"),
        _message(attachment_file_ids=["ok", "no good"]),
    ):
        assert isinstance(parse_frame(bad), RejectedFrame)
    rejected = parse_frame(_message("a b"))
    assert isinstance(rejected, RejectedFrame) and "a b" not in rejected.reason
    with pytest.raises(ProtocolError):
        parse_frame('{"t":"blob","blob_id":0,"seq":0,"b64":""}')
