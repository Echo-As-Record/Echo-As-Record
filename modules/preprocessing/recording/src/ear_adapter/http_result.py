"""Translate recording module projection failures into API responses."""

from typing import Any

from ear_api.upstream import GatewayError
from ear_storage_client import Reader

from ear_adapter.result_view import RecordingResultUnavailable
from ear_adapter.result_view import recording_result as project_recording


def recording_result(
    reader: Reader,
    audio_id: str,
    *,
    limit: int,
    transcript_cursor: str | None,
    ambient_cursor: str | None,
    part: str,
) -> dict[str, Any]:
    try:
        return project_recording(
            reader,
            audio_id,
            limit=limit,
            transcript_cursor=transcript_cursor,
            ambient_cursor=ambient_cursor,
            part=part,
        )
    except RecordingResultUnavailable:
        raise GatewayError(503, "recording_result_unavailable") from None
