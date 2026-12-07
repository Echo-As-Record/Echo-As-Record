"""Pure projection of prepared audio; callers own source readiness and IO."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from ear_contracts.native_audio import deterministic_id
from ear_preprocessing_support.audio_models import AudioChunk, Embedding, FileRef, SpeechSegment

from ear_adapter._audio_config import AdapterConfig
from ear_adapter.recording_envelope import PreparedObservation, channel_token


def utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


def identity_key(config: AdapterConfig, key: str) -> str:
    # Legacy Evidence and standalone native captures use their real source descriptor as input.
    # Bind the public channel before computing every local ID and forward reference. The spool
    # has its own verified identity scheme and prepares private rows with an unscoped config.
    if config.collection_channel_id is None:
        return key
    return f"channel-v1:{channel_token(config.collection_channel_id)}:{key}"


class _Builder:
    def __init__(self, config: AdapterConfig) -> None:
        self.config = config
        self.records: list[PreparedObservation] = []
        self._keys: set[tuple[str, str]] = set()

    def id_for(self, data_type: str, key: str, start: datetime) -> str:
        return deterministic_id(
            utc(start), data_type, self.config.adapter_version, identity_key(self.config, key)
        )

    def add(
        self,
        data_type: str,
        key: str,
        start: datetime,
        end: datetime,
        payload: Mapping[str, Any],
    ) -> str:
        record_id = self.id_for(data_type, key, start)
        if (data_type, key) in self._keys:
            return record_id
        self._keys.add((data_type, key))
        self.records.append(
            PreparedObservation(
                id=record_id,
                data_type=data_type,
                event_start=utc(start),
                event_end=utc(end),
                profile=self.config.adapter_version,
                dedup_key=key,
                payload=dict(payload),
            )
        )
        return record_id


def _span(items: Iterable[SpeechSegment]) -> tuple[datetime, datetime] | None:
    items = list(items)
    if not items:
        return None
    return min(s.started_at for s in items), max(s.ended_at for s in items)


@dataclass(frozen=True, slots=True)
class SpeakerResult:
    """One local speaker. No embedding is a successful result with no usable vector."""

    resolution_id: str
    diarization_scope_id: str
    local_speaker_id: str
    evidence_segment_ids: tuple[str, ...]
    embedding: Embedding | None = None
    sample_quality: float | None = None


@dataclass(frozen=True, slots=True)
class AmbientEvent:
    """An ambient detection, independent of ASR chunk boundaries."""

    audio_event_id: str
    started_at: datetime
    ended_at: datetime
    original_label: str
    taxonomy: str
    model_version: str


class _AudioEvent(Protocol):
    @property
    def audio_event_id(self) -> str: ...
    @property
    def started_at(self) -> datetime: ...
    @property
    def ended_at(self) -> datetime: ...
    @property
    def original_label(self) -> str: ...
    @property
    def taxonomy(self) -> str: ...
    @property
    def model_version(self) -> str: ...


def audio_records(
    *,
    config: AdapterConfig,
    ckey: str,
    started_at: datetime,
    ended_at: datetime,
    audio_file: FileRef,
    media_type: str,
    upstream: Mapping[str, Any],
    chunks: Mapping[str, AudioChunk],
    segments: Sequence[SpeechSegment],
    resolutions: Sequence[SpeakerResult],
    events: Sequence[_AudioEvent],
) -> list[PreparedObservation]:
    """Pure conversion of prepared audio results; caller owns readiness/validation."""
    b = _Builder(config)
    segments = sorted(segments, key=lambda s: (s.started_at, s.speech_segment_id))
    resolutions = sorted(resolutions, key=lambda r: r.resolution_id)
    events = sorted(events, key=lambda e: (e.started_at, e.audio_event_id))

    audio_id = b.add(
        "audio_ref",
        ckey,
        started_at,
        ended_at,
        {"file_ref": audio_file.to_json(), "media_type": media_type, "upstream": dict(upstream)},
    )

    # 局部说话人：只在一个分离作用域（旧 Ear 的音频块）内有意义。
    by_speaker: dict[tuple[str, str], list[SpeechSegment]] = {}
    for s in segments:
        by_speaker.setdefault((s.diarization_scope_id, s.local_speaker_id), []).append(s)
    segment_by_id = {s.speech_segment_id: s for s in segments}
    speaker_keys = set(by_speaker) | {
        (r.diarization_scope_id, r.local_speaker_id) for r in resolutions
    }
    speaker_ids: dict[tuple[str, str], str] = {}
    for scope, label in sorted(speaker_keys):
        span = _span(by_speaker.get((scope, label), ()))
        if span is None:
            chunk = chunks.get(scope)
            span = (chunk.started_at, chunk.ended_at) if chunk else (started_at, ended_at)
        speaker_ids[(scope, label)] = b.add(
            "local_speaker",
            f"{ckey}:speaker:{scope}:{label}",
            span[0],
            span[1],
            {
                "audio_ref_id": audio_id,
                "label": label,
                "upstream": {"diarization_scope_id": scope},
            },
        )

    # 转写段 id 先算出来，声纹 payload 要引用它们。
    def transcript_key(s: SpeechSegment) -> str:
        return f"{ckey}:transcript:{s.speech_segment_id}"

    transcript_ids = {
        s.speech_segment_id: b.id_for("transcript_segment", transcript_key(s), s.started_at)
        for s in segments
    }

    voiceprint_by_speaker: dict[tuple[str, str], str] = {}
    for r in resolutions:
        embedding = r.embedding
        if embedding is None:
            continue  # 语音太少或质量不合格，没有生成声纹
        speaker = (r.diarization_scope_id, r.local_speaker_id)
        span = _span(segment_by_id[i] for i in r.evidence_segment_ids if i in segment_by_id)
        if span is None:
            speaker_record = next(x for x in b.records if x.id == speaker_ids[speaker])
            span = (speaker_record.event_start, speaker_record.event_end)
        voiceprint_id = b.add(
            "voiceprint",
            f"{ckey}:voiceprint:{r.resolution_id}",
            span[0],
            span[1],
            {
                "local_speaker_id": speaker_ids[speaker],
                "audio_ref_id": audio_id,
                "embedding": {
                    "values": embedding.values,
                    "shape": list(embedding.shape),
                    "dtype": embedding.dtype,
                    "provenance": embedding.provenance,
                },
                "sample_quality": r.sample_quality,
                "transcript_segment_ids": [
                    transcript_ids[i] for i in r.evidence_segment_ids if i in transcript_ids
                ],
                "model_version": embedding.model_version,
                "upstream": {"resolution_id": r.resolution_id},
            },
        )
        # 旧 Ear 每个局部说话人只有一个说话人结果；万一有多个，转写段链接第一个。
        voiceprint_by_speaker.setdefault(speaker, voiceprint_id)

    for s in segments:
        speaker = (s.diarization_scope_id, s.local_speaker_id)
        b.add(
            "transcript_segment",
            transcript_key(s),
            s.started_at,
            s.ended_at,
            {
                "text": s.original_text,
                "language": s.language,
                "local_speaker_id": speaker_ids[speaker],
                "voiceprint_id": voiceprint_by_speaker.get(speaker),
                "overlap": s.overlap,
                "audio_ref_id": audio_id,
                "model_version": s.model_version,
                "upstream": {
                    "speech_segment_id": s.speech_segment_id,
                    "audio_chunk_id": s.audio_chunk_id,
                },
            },
        )

    for e in events:
        b.add(
            "ambient_sound",
            f"{ckey}:ambient:{e.audio_event_id}",
            e.started_at,
            e.ended_at,
            {
                "label": e.original_label,
                "taxonomy": e.taxonomy,
                "audio_ref_id": audio_id,
                "model_version": e.model_version,
                "upstream": {"audio_event_id": e.audio_event_id},
            },
        )

    return b.records
