"""纯函数：一段旧 Ear Evidence → 统一输入格式的原始数据。

不读写 ①、不发网络请求、不读文件；需要的外部数据（声纹向量、音频文件位置）由 runtime 先取好传入。
各类型 payload 的字段说明见 ai-docs/payloads.md。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ear_collect_legacy.ear_api import (
    AudioChunk,
    AudioEvent,
    CaptureEvidence,
    ContextEvent,
    ContextSnapshot,
    Embedding,
    SensorObservation,
    SpeakerResolution,
    SpeechSegment,
)
from ear_collect_legacy.ear_api import Capture as EarCapture
from ear_contract_primitives.ids import deterministic_id
from ear_contracts import format_utc
from ear_contracts.sequential import NewSequentialRecord

from ear_adapter._audio import AmbientEvent as AmbientEvent
from ear_adapter._audio import FileRef, SpeakerResult, _Builder, audio_records, identity_key, utc
from ear_adapter._audio_config import AdapterConfig
from ear_adapter.recording_envelope import recording_rows, require_channel

AUDIO_STAGES = ("speech_segment", "audio_event", "speaker_resolution")
"""这些感知阶段都成功跑完（available 或 empty）才导入；failed / partial 是降级结果，不导入。
例外：没有语音时旧 Ear 把 speaker_resolution 标成 missing，这也算完整。
传感和手机上下文有多少导多少。"""


@dataclass(frozen=True, slots=True)
class Ready:
    capture: EarCapture


@dataclass(frozen=True, slots=True)
class Waiting:
    """暂时不能导入，之后会自动重试。"""

    reason: str


@dataclass(frozen=True, slots=True)
class Blocked:
    """需要人处理（例如旧 Ear 的某个阶段失败、结果降级）。

    每轮仍会重读，旧 Ear 重新处理成功后自动导入。
    """

    reason: str


Readiness = Ready | Waiting | Blocked


def readiness(evidence: CaptureEvidence) -> Readiness:
    """判断这段录音现在能不能导入。只导入第一次完整跑完的结果（见 config.ADAPTER_VERSION）。"""
    captures = evidence.of_type("capture", EarCapture)
    if len(captures) != 1:
        return Blocked(f"Evidence 里应有 1 条 capture，实际 {len(captures)} 条")
    if not evidence.analyzable or evidence.ended_at is None:
        return Waiting("感知尚未开始或录音尚未结束")
    states = {a.type: a.state for a in evidence.availability}
    for stage in AUDIO_STAGES:
        state = states.get(stage)
        if state in ("failed", "partial"):
            # 旧 Ear 的某个阶段任务没成功（例如模型加载失败被锁住），
            # run 仍会「跑完」，但结果是降级的。
            # 不导入：同一 adapter_version 只导入一次，导入降级结果就再也换不回来。每轮都会重读，
            # 旧 Ear 修好并重新处理后自动导入。
            what = "失败" if state == "failed" else "部分失败"
            return Blocked(f"旧 Ear 的 {stage} 阶段{what}（降级结果，等待旧 Ear 重新处理）")
        if (
            stage == "speaker_resolution"
            and state == "missing"
            and states.get("speech_segment") == "empty"
        ):
            continue  # 没人说话，旧 Ear 不做说话人分析：完整结果，只是没有转写
        if state not in ("available", "empty"):
            return Waiting(f"{stage} 阶段尚未完成（{state}）")
    resolutions = evidence.of_type("speaker_resolution", SpeakerResolution)
    if states.get("speaker_embedding") == "available" and not any(
        r.embedding_ref for r in resolutions
    ):
        # 旧 Ear 对没有 embedding_readers 授权的服务隐藏 embedding_ref。照常导入会得到
        # 一批没有声纹的数据，而且同一版本不会再导入：必须拦下。
        return Blocked("旧 Ear 有声纹但看不到引用：② 的 token 缺少 embedding_readers 授权")
    return Ready(captures[0])


def capture_key(capture: EarCapture) -> str:
    """一段录音在所有处理批次里都不变的键：设备 + 上游记录 id + 音频哈希。"""
    return f"{capture.instance_id}:{capture.record_id}:{capture.audio_ref.sha256}"


def audio_ref_id(capture: EarCapture, config: AdapterConfig) -> str:
    """这段录音的 audio_ref 的 id。它已存在，说明这段录音已整批导入过。"""
    require_channel(config.collection_channel_id)
    return deterministic_id(
        utc(capture.started_at),
        "audio_ref",
        config.adapter_version,
        identity_key(config, capture_key(capture)),
    )


def _digest(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def capture_records(
    evidence: CaptureEvidence,
    *,
    audio_file: FileRef,
    embeddings: Mapping[str, Embedding],
    config: AdapterConfig,
) -> list[NewSequentialRecord]:
    """Convert complete old Ear Evidence, including its optional sensor/context data."""
    channel_id = require_channel(config.collection_channel_id)
    state = readiness(evidence)
    if not isinstance(state, Ready):
        raise ValueError(f"录音尚不能导入：{state.reason}")
    capture = state.capture
    assert evidence.ended_at is not None
    resolutions = []
    for r in evidence.of_type("speaker_resolution", SpeakerResolution):
        embedding = embeddings.get(r.resolution_id) if r.embedding_ref is not None else None
        if embedding is None and r.embedding_ref is not None:
            raise ValueError(f"缺少声纹向量：{r.resolution_id}")
        resolutions.append(
            SpeakerResult(
                r.resolution_id,
                r.diarization_scope_id,
                r.local_speaker_id,
                tuple(r.evidence_segment_ids),
                embedding,
                r.sample_quality,
            )
        )
    audio = audio_records(
        config=config,
        ckey=capture_key(capture),
        started_at=capture.started_at,
        ended_at=capture.ended_at or evidence.ended_at,
        audio_file=audio_file,
        media_type=capture.audio_ref.media_type,
        upstream={
            "service": "ear",
            "capture_id": capture.capture_id,
            "record_id": capture.record_id,
            "group_id": capture.group_id,
            "pipeline_run_id": evidence.pipeline_run_id,
        },
        chunks={c.audio_chunk_id: c for c in evidence.of_type("audio_chunk", AudioChunk)},
        segments=evidence.of_type("speech_segment", SpeechSegment),
        resolutions=resolutions,
        events=evidence.of_type("audio_event", AudioEvent),
    )
    return recording_rows(audio, channel_id, producer="ear-audio") + context_records(
        evidence, capture, config
    )


def context_records(
    evidence: CaptureEvidence, capture: EarCapture, config: AdapterConfig
) -> list[NewSequentialRecord]:
    device = capture.instance_id
    b = _Builder(config)
    observations = sorted(
        evidence.of_type("sensor_observation", SensorObservation),
        key=lambda o: (o.observed_at, o.sensor_observation_id),
    )
    for o in observations:
        if o.location is None:
            continue  # IMU 等不在 MVP 的原始数据类型里，原始数据留在上游文件
        at = utc(o.observed_at)
        loc = o.location
        b.add(
            "gps_point",
            f"{device}:gps:{format_utc(at)}:{loc.latitude}:{loc.longitude}",
            at,
            at,
            {
                "latitude": loc.latitude,
                "longitude": loc.longitude,
                "accuracy_m": loc.accuracy_m,
                "upstream": {"sensor_observation_id": o.sensor_observation_id},
            },
        )

    snapshots = sorted(
        evidence.of_type("context_snapshot", ContextSnapshot),
        key=lambda c: (c.observed_at, c.context_snapshot_id),
    )
    for c in snapshots:
        at = utc(c.observed_at)
        b.add(
            "phone_info",
            f"{device}:phone_info:snapshot:{format_utc(at)}:{_digest(c.state)}",
            at,
            at,
            {
                "kind": "snapshot",
                "state": c.state,
                "upstream": {"context_snapshot_id": c.context_snapshot_id},
            },
        )
    context_events = sorted(
        evidence.of_type("context_event", ContextEvent),
        key=lambda c: (c.occurred_at, c.context_event_id),
    )
    for c in context_events:
        if c.inferred:
            continue  # 旧 Ear 推断出来的事件不是确定计算的结果，不算原始数据
        at = utc(c.occurred_at)
        b.add(
            "phone_info",
            f"{device}:phone_info:event:{format_utc(at)}:{c.event_type}:{_digest(c.details)}",
            at,
            at,
            {
                "kind": "event",
                "event_type": c.event_type,
                "details": c.details,
                "upstream": {"context_event_id": c.context_event_id},
            },
        )

    return recording_rows(b.records, config.collection_channel_id, producer="ear-audio")
