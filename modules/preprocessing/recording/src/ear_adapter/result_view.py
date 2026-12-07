"""Owner-scoped recording result; never project paths, GPS, or voice vectors."""

from typing import Any

from ear_contracts import SemanticRecord, format_utc, is_id
from ear_contracts.sequential import SequentialRecord
from ear_storage_client import Query, Reader


class RecordingResultUnavailable(RuntimeError):
    """An expected published recording or related record could not be verified."""


def _producer(row: SequentialRecord) -> tuple[str, str, str]:
    return row.collection_channel_id, row.preprocessor_id, row.preprocessor_version


def _interval(row: SequentialRecord) -> dict[str, str]:
    return {"id": row.id, "start": format_utc(row.event_start), "end": format_utc(row.event_end)}


def _related(reader: Reader, audio: SequentialRecord, kind: str, limit: int, cursor: str | None):
    page = reader.query(Query(kind, where={"audio_ref_id": audio.id}, limit=limit, cursor=cursor))
    rows: list[SequentialRecord] = []
    for raw in page.items:
        if (
            not isinstance(raw, SequentialRecord)
            or raw.data_type != kind
            or raw.payload.get("audio_ref_id") != audio.id
            or _producer(raw) != _producer(audio)
            or not audio.event_start <= raw.event_start <= raw.event_end <= audio.event_end
        ):
            raise RecordingResultUnavailable("recording_result_unavailable")
        rows.append(raw)
    return rows, page.next_cursor


def recording_result(
    reader: Reader,
    audio_id: str,
    *,
    limit: int,
    transcript_cursor: str | None,
    ambient_cursor: str | None,
    part: str,
) -> dict[str, Any]:
    audio = reader.get(audio_id)
    if (
        not isinstance(audio, SequentialRecord)
        or audio.data_type != "audio_ref"
        or audio.id != audio_id
    ):
        raise RecordingResultUnavailable("recording_result_unavailable")
    result: dict[str, Any] = {"recording": _interval(audio)}
    if part in {"all", "transcript"}:
        rows, cursor = _related(reader, audio, "transcript_segment", limit, transcript_cursor)
        cache: dict[tuple[str, str], dict[str, Any]] = {}
        transcript = []
        for row in rows:
            local = row.payload.get("local_speaker_id")
            text = row.payload.get("text")
            voice = row.payload.get("voiceprint_id")
            if not isinstance(text, str) or not isinstance(local, str) or not is_id(local):
                raise RecordingResultUnavailable("recording_result_unavailable")
            key = (local, voice if isinstance(voice, str) and is_id(voice) else "")
            if key not in cache:
                cache[key] = _speaker(reader, audio, *key)
            transcript.append({**_interval(row), "text": text, "speaker": cache[key]})
        result["transcript"] = {"items": transcript, "next_cursor": cursor}
    if part in {"all", "ambient"}:
        rows, cursor = _related(reader, audio, "ambient_sound", limit, ambient_cursor)
        ambient = []
        for row in rows:
            label = row.payload.get("label")
            if not isinstance(label, str):
                raise RecordingResultUnavailable("recording_result_unavailable")
            ambient.append({**_interval(row), "label": label})
        result["ambient"] = {"items": ambient, "next_cursor": cursor}
    return result


def _speaker(reader: Reader, audio: SequentialRecord, local: str, voice: str) -> dict[str, Any]:
    unknown = {"local_id": local, "person_id": None, "label": "未知说话人", "correction": None}
    if not voice:
        return unknown
    sample = reader.get(voice)
    if not (
        isinstance(sample, SequentialRecord)
        and sample.data_type == "voiceprint"
        and sample.payload.get("local_speaker_id") == local
        and sample.payload.get("audio_ref_id") == audio.id
        and _producer(sample) == _producer(audio)
    ):
        return unknown
    page = reader.query(Query("person_attribution", where={"subject_id": voice}, limit=2))
    if len(page.items) != 1 or page.next_cursor is not None:
        return unknown
    relation = page.items[0]
    if not (
        isinstance(relation, SemanticRecord)
        and relation.data_type == "person_attribution"
        and relation.writer == "recording_attribution"
        and not relation.superseded
        and relation.payload.get("subject_id") == voice
        and relation.payload.get("subject_type") == "voiceprint"
        and relation.payload.get("target_type") == "person"
    ):
        return unknown
    target = relation.payload.get("target_id")
    if not isinstance(target, str) or not is_id(target):
        return unknown
    person = reader.get(target)
    if not (
        isinstance(person, SemanticRecord)
        and person.data_type == "person"
        and person.writer == "recording_attribution"
        and not person.superseded
    ):
        return unknown
    correction = {
        "subject_id": voice,
        "previous_target_id": target,
        "expected_version": relation.version,
    }
    name = person.payload.get("name")
    if not isinstance(name, str) or not name.strip():
        return {**unknown, "correction": correction}
    return {**unknown, "person_id": target, "label": name, "correction": correction}
