"""Deployment-pinned, write-only native RecordingIntake publication."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ear_contracts import is_id
from ear_contracts.native_audio import (
    NATIVE_ADAPTER_VERSION,
    NATIVE_PROFILE,
    deterministic_id,
    native_input_key,
)
from ear_contracts.sequential import NewSequentialRecord
from ear_recording_contracts.native_audio import (
    NPU_MODEL_VERSION,
    NPU_PLACEMENT,
    parse_task_placement,
    stage_request_id,
)
from ear_storage_client import AppendRaw, Context, PermissionDenied, WriteOp, WriteResult

from ear_storage.auth import Principal

_CHANNEL = "recording_intake"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_LABEL = re.compile(r"[A-Za-z0-9._-]{1,128}")
_AUDIO_SUFFIXES = {"audio/wav": ".wav", "audio/mp4": ".m4a"}
_DEVICE_SOURCE = re.compile(r"(?:phone:|desktop:desktop_)[0-9a-f]{32}")
_MATERIAL_AUDIO = re.compile(
    r"materials/[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}/content(\.wav|\.m4a)"
)


@dataclass(frozen=True, slots=True)
class RecordingPublishPolicy:
    principal_id: str | None = None
    profile: str | None = None
    task_placement: bool = False

    def __post_init__(self) -> None:
        if type(self.task_placement) is not bool or (self.task_placement and self.profile is None):
            raise ValueError("task placement requires a pinned profile")
        if self.principal_id is not None and not is_id(self.principal_id):
            raise ValueError("invalid recording-publish principal id")
        if self.profile is not None and (
            self.principal_id is None or NATIVE_PROFILE.fullmatch(self.profile) is None
        ):
            raise ValueError("invalid recording-publish profile")

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> RecordingPublishPolicy:
        return cls(
            env.get("EAR_RECORDING_PUBLISH_PRINCIPAL_ID") or None,
            env.get("EAR_RECORDING_PUBLISH_PROFILE") or None,
        )

    def scoped(self, principal: Principal) -> bool:
        return principal.id == self.principal_id

    def authorize_identity(self, principal: Principal) -> None:
        _require(
            self.scoped(principal)
            and principal.module == "adapter"
            and not principal.admin
            and not principal.read_types
            and not principal.subscribe_types
        )

    def authorize_batch(
        self,
        principal: Principal,
        ops: Sequence[WriteOp],
        context: Context,
        request_id: str,
        *,
        read_anchor: Callable[[str], NewSequentialRecord | None] | None = None,
    ) -> None:
        self.authorize_identity(principal)
        _require(context == Context.system() and is_id(request_id))
        version = (
            NATIVE_ADAPTER_VERSION
            if self.profile is None
            else (NATIVE_ADAPTER_VERSION + "+" + self.profile)
        )
        # Default deployments still require byte-for-byte equality. Only an
        # explicitly configured placement lane accepts the versioned suffix.
        # Bind the *entire* packet to the first record's exact task version.
        npu = False
        if self.task_placement:
            if (
                not ops
                or not isinstance(ops[0], AppendRaw)
                or not isinstance(ops[0].record, NewSequentialRecord)
            ):
                raise PermissionDenied("access denied")
            actual = "ear-native/" + ops[0].record.preprocessor_version
            task = parse_task_placement(actual)
            if not task or task[0] != version:
                raise PermissionDenied("access denied")
            npu = task[1] == NPU_PLACEMENT
            version = actual
        records: dict[str, NewSequentialRecord] = {}
        keys: set[tuple[str, str]] = set()
        audio: NewSequentialRecord | None = None
        for op in ops:
            if not isinstance(op, AppendRaw) or not isinstance(op.record, NewSequentialRecord):
                raise PermissionDenied("access denied")
            record = op.record
            _require(
                record.preprocessor_id == "recording"
                and "ear-native/" + record.preprocessor_version == version
                and bool(record.collection_channel_id.strip())
                and record.collection_channel_id == record.collection_channel_id.strip()
                and record.collection_channel_id.isprintable()
                and record.collection_channel_id != _CHANNEL
                and record.payload.get("source_system") == "ear-native"
                and _text(record.display_text)
            )
            key = (record.data_type, record.dedup_key)
            _require(record.id not in records and key not in keys)
            keys.add(key)
            records[record.id] = record
            if record.data_type == "audio_ref":
                _require(audio is None)
                audio = record
        capture_id = request_id
        standalone = audio is None or len(records) == 1
        if audio is None:
            if not self.task_placement or read_anchor is None or not records:
                raise PermissionDenied("access denied")
            first = next(iter(records.values()))
            audio_id = first.payload.get("audio_ref_id")
            kinds = {row.data_type for row in records.values()}
            phase = "ambient" if first.data_type == "ambient_sound" else "speech"
            if not isinstance(audio_id, str) or not is_id(audio_id):
                raise PermissionDenied("access denied")
            _require(
                kinds == {"ambient_sound"}
                if phase == "ambient"
                else kinds <= {"local_speaker", "transcript_segment", "voiceprint"}
                and "transcript_segment" in kinds
            )
            audio = read_anchor(audio_id)
            if audio is None:
                raise PermissionDenied("access denied")
            upstream = _object(
                audio.payload.get("upstream"), "service capture_id record_id group_id"
            )
            capture_id = upstream["capture_id"]
            _require(
                audio.id == audio_id
                and audio.data_type == "audio_ref"
                and audio.preprocessor_id == first.preprocessor_id
                and audio.preprocessor_version == first.preprocessor_version
                and is_id(capture_id)
                and stage_request_id(audio.event_start, audio.id, phase) == request_id
            )
        # Only the bundled split pipeline hands off account-local inbox references.
        # Require a standalone anchor or a stage reading its own confirmed anchor.
        allow_material = (
            self.task_placement
            and re.fullmatch(r"local-[0-9a-f]{64}", self.profile or "") is not None
            and standalone
        )
        root_key = _audio_key(audio, capture_id, allow_material=allow_material)
        _identity(audio, root_key)
        _require(audio.event_start < audio.event_end)

        # Resolve references only from this packet, never by looking up foreign rows.
        speaker_spans: dict[str, tuple[datetime, datetime]] = {}
        speaker_voices: dict[str, str] = {}
        transcript_voices: dict[str, str | None] = {}
        for record in records.values():
            if record is audio:
                continue
            p = record.payload
            _require(record.collection_channel_id == audio.collection_channel_id)
            _require(p.get("audio_ref_id") == audio.id)
            _require(audio.event_start <= record.event_start < record.event_end <= audio.event_end)
            suffix = _derived_suffix(record)
            _identity(record, f"{root_key}:{suffix}")
            if record.data_type == "transcript_segment":
                _require((p["model_version"] == NPU_MODEL_VERSION) == npu)
                speaker = _ref(records, p["local_speaker_id"], "local_speaker")
                lo, hi = speaker_spans.get(speaker.id, (record.event_start, record.event_end))
                speaker_spans[speaker.id] = min(lo, record.event_start), max(hi, record.event_end)
                voice_id = p["voiceprint_id"]
                if voice_id is not None:
                    voice = _ref(records, voice_id, "voiceprint")
                    _require(voice.payload.get("local_speaker_id") == speaker.id)
                transcript_voices[record.id] = voice_id
            elif record.data_type == "voiceprint":
                speaker = _ref(records, p["local_speaker_id"], "local_speaker")
                _require(speaker.id not in speaker_voices)
                speaker_voices[speaker.id] = record.id
                refs = p["transcript_segment_ids"]
                _require(isinstance(refs, list) and bool(refs) and all(is_id(ref) for ref in refs))
                _require(len(set(refs)) == len(refs))
                _require(
                    all(
                        _ref(records, ref, "transcript_segment").payload.get("local_speaker_id")
                        == speaker.id
                        for ref in refs
                    )
                )
                _require(
                    min(records[ref].event_start for ref in refs) == record.event_start
                    and max(records[ref].event_end for ref in refs) == record.event_end
                )
        for record in records.values():
            if record.data_type == "local_speaker":
                _require(speaker_spans.get(record.id) == (record.event_start, record.event_end))
            elif record.data_type == "transcript_segment":
                _require(
                    transcript_voices[record.id]
                    == speaker_voices.get(record.payload["local_speaker_id"])
                )


def require_new_batch(result: WriteResult) -> None:
    # A replay bypasses this hook. For a fresh request, do not allow the generic
    # row-level dedup logic to silently attach to a pre-existing capture or row.
    _require(all(item.outcome == "written" for item in result.results))


def _require(condition: bool) -> None:
    if not condition:
        raise PermissionDenied("access denied")


def _object(value: Any, fields: str) -> dict[str, Any]:
    if not isinstance(value, dict) or value.keys() != set(fields.split()):
        raise PermissionDenied("access denied")
    return value


def _label(value: Any) -> str:
    if not isinstance(value, str) or _LABEL.fullmatch(value) is None or value in {".", ".."}:
        raise PermissionDenied("access denied")
    return value


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def _number(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _ref(
    records: Mapping[str, NewSequentialRecord], value: Any, data_type: str
) -> NewSequentialRecord:
    row = records.get(value) if is_id(value) else None
    if row is None or row.data_type != data_type:
        raise PermissionDenied("access denied")
    return row


def _identity(record: NewSequentialRecord, key: str) -> None:
    _require(
        record.dedup_key == key
        and record.id
        == deterministic_id(
            record.event_start, record.data_type, "ear-native/" + record.preprocessor_version, key
        )
    )


def _audio_key(record: NewSequentialRecord, request_id: str, *, allow_material: bool) -> str:
    p = _object(record.payload, "file_ref media_type upstream source_system")
    _require(
        p["upstream"]
        == {
            "service": "ear-native",
            "capture_id": request_id,
            "record_id": request_id,
            "group_id": request_id,
        }
    )
    media = p["media_type"]
    if not isinstance(media, str) or media not in _AUDIO_SUFFIXES:
        raise PermissionDenied("access denied")
    file = _object(p["file_ref"], "path sha256 size")
    sha, size = file["sha256"], file["size"]
    _require(isinstance(sha, str) and _SHA256.fullmatch(sha) is not None)
    _require(type(size) is int and 0 < size <= 512 << 20)
    path = file["path"]
    if path != f"blobs/{sha}{_AUDIO_SUFFIXES[media]}":
        # Metadata only. The account-bound intake verifies the receipt and bytes;
        # Storage never opens a file or infers a different path for the key.
        if not allow_material or not _DEVICE_SOURCE.fullmatch(record.collection_channel_id):
            raise PermissionDenied("access denied")
        match = _MATERIAL_AUDIO.fullmatch(path) if isinstance(path, str) else None
        _require(match is not None and match[1] == _AUDIO_SUFFIXES[media])
    return native_input_key(
        _CHANNEL,
        "default",
        hashlib.sha256(record.collection_channel_id.encode()).hexdigest(),
        request_id,
        request_id,
        request_id,
        record.event_start,
        record.event_end,
        media,
        path,
        sha,
        size,
    )


def _derived_suffix(record: NewSequentialRecord) -> str:
    p = record.payload
    match record.data_type:
        case "local_speaker":
            _object(p, "audio_ref_id label upstream source_system")
            scope = _object(p["upstream"], "diarization_scope_id")
            return f"speaker:{_label(scope['diarization_scope_id'])}:{_label(p['label'])}"
        case "transcript_segment":
            _object(
                p,
                "audio_ref_id text language local_speaker_id voiceprint_id overlap "
                "model_version upstream source_system",
            )
            _require(_text(p["text"]) and _text(p["model_version"]))
            _require(p["language"] is None or _text(p["language"]))
            _require(type(p["overlap"]) is bool)
            upstream = _object(p["upstream"], "speech_segment_id audio_chunk_id")
            _label(upstream["audio_chunk_id"])
            return f"transcript:{_label(upstream['speech_segment_id'])}"
        case "voiceprint":
            _object(
                p,
                "audio_ref_id local_speaker_id embedding sample_quality "
                "transcript_segment_ids model_version upstream source_system",
            )
            _require(_text(p["model_version"]))
            _require(p["sample_quality"] is None or _number(p["sample_quality"]))
            e = _object(p["embedding"], "values shape dtype provenance")
            values, shape = e["values"], e["shape"]
            _require(isinstance(values, list) and all(_number(v) for v in values) and any(values))
            _require(
                isinstance(shape, list)
                and len(shape) == 1
                and type(shape[0]) is int
                and shape[0] == len(values)
            )
            _require(e["dtype"] in ("float16", "float32", "float64"))
            _require(e["provenance"] is None or isinstance(e["provenance"], dict))
            upstream = _object(p["upstream"], "resolution_id")
            return f"voiceprint:{_label(upstream['resolution_id'])}"
        case "ambient_sound":
            _object(p, "audio_ref_id label taxonomy model_version upstream source_system")
            _require(all(_text(p[key]) for key in ("label", "taxonomy", "model_version")))
            upstream = _object(p["upstream"], "audio_event_id")
            return f"ambient:{_label(upstream['audio_event_id'])}"
        case _:
            raise PermissionDenied("access denied")
