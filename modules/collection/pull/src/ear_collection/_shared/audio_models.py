"""Audio result models used by native recognition and the legacy Ear wire format."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict

_READ = ConfigDict(extra="ignore", frozen=True)


class AudioChunk(BaseModel):
    model_config = _READ
    audio_chunk_id: str
    started_at: AwareDatetime
    ended_at: AwareDatetime
    model_version: str


class SpeechSegment(BaseModel):
    model_config = _READ
    speech_segment_id: str
    audio_chunk_id: str
    started_at: AwareDatetime
    ended_at: AwareDatetime
    original_text: str
    """模型原始输出。不用 text：那是旧 Ear 里用户纠正后的值，纠正在新系统里属于用户反馈。"""
    language: str | None = None
    diarization_scope_id: str
    local_speaker_id: str
    overlap: bool
    model_version: str


class Embedding(BaseModel):
    """GET /api/evidence/speaker_resolution/{id}/embedding 的响应。"""

    model_config = _READ
    model_version: str
    shape: tuple[int, ...]
    dtype: str
    values: list[float]
    provenance: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class FileRef:
    path: str
    """相对于 AdapterConfig.data_root，用 / 分隔。"""
    sha256: str
    size: int

    def to_json(self) -> dict[str, Any]:
        return {"path": self.path, "sha256": self.sha256, "size": self.size}
