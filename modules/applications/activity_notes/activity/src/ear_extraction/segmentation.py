"""Evidence assembly and deterministic checks around model-produced activity boundaries."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from ear_contracts import RawRecord, SemanticRecord, format_utc
from ear_contracts.sequential import SequentialRecord
from ear_contracts.source_evidence import SOURCE_EVIDENCE
from ear_storage_client import Query, Reader, TimeRange, iter_query

from ear_extraction.attribution_reads import relations_for
from ear_extraction.domain import Activity, Blocked, Interval, Segmentation, Waiting
from ear_extraction.persistence import records, semantic
from ear_extraction.source_evidence import EvidenceRecord, model_row, read_source_evidence

RAW_TYPES = (
    "transcript_segment",
    "ambient_sound",
    "gps_point",
    "gps_geocode",
    "phone_info",
    "local_speaker",
)
REFERENCES = re.compile(r"\[\[(person|place):([^\]]+)\]\]")


@dataclass
class Inputs:
    raw: Sequence[EvidenceRecord]
    attributions: list[SemanticRecord]
    entities: list[SemanticRecord]
    transcript_only: bool = False

    def public(self, *, anonymous: bool = False, link_ids: bool = True) -> dict:
        if self.transcript_only:
            return {"evidence": evidence_rows(self.raw, transcript_only=True, link_ids=link_ids)}
        data = {"evidence": evidence_rows(self.raw)}
        if not anonymous:
            data["attributions"] = [r.model_dump(mode="json") for r in self.attributions]
            # Only names are semantic entity inputs; references never reach the model.
            # Preserve absence versus null, and depend on name even when absent.
            data["entities"] = [
                {
                    "id": r.id,
                    "data_type": r.data_type,
                    "payload": {k: r.payload[k] for k in ("name",) if k in r.payload},
                }
                for r in self.entities
            ]
        return data


def evidence_rows(
    raw: Sequence[EvidenceRecord], *, transcript_only: bool = False, link_ids: bool = True
) -> list[dict]:
    if not transcript_only:
        return [
            model_row(r)
            if isinstance(r, RawRecord) and r.data_type == SOURCE_EVIDENCE
            else r.model_dump(mode="json", exclude={"display_text"})
            for r in raw
        ]
    rows = []
    for r in raw:
        text = r.payload.get("text")
        if r.data_type != "transcript_segment" or not isinstance(text, str):
            raise Blocked("transcript_evidence_invalid")
        row = {
            "event_start": format_utc(r.event_start),
            "event_end": format_utc(r.event_end),
            "text": text,
        }
        if link_ids:
            row["id"] = r.id
        rows.append(row)
    return rows


def raw_inputs(
    reader: Reader,
    interval: Interval,
    *,
    transcript_only: bool = False,
    allow_empty_transcript: bool = False,
    source_evidence: bool = False,
    max_transcript_records: int | None = None,
    transcript_row_limit_error: str | None = None,
) -> list[EvidenceRecord]:
    time = TimeRange(interval.start, interval.end)
    if transcript_only:
        transcripts: list[EvidenceRecord] = []
        for r in iter_query(reader, Query("transcript_segment", time=time)):
            if not isinstance(r, SequentialRecord) or r.data_type != "transcript_segment":
                raise Blocked("transcript_evidence_invalid")
            if max_transcript_records is not None and len(transcripts) >= max_transcript_records:
                raise Blocked(
                    transcript_row_limit_error or "automatic_timeline_raw_row_budget_exceeded"
                )
            transcripts.append(r)
        if not transcripts and not allow_empty_transcript:
            # No capture/readiness record is consulted. Absence is not proof of silence.
            raise Blocked("transcript_evidence_unavailable")
        return sorted(transcripts, key=lambda r: (r.event_start, r.id))
    for kind, relation in zip(
        ("voiceprint", "gps_point"), relations_for(reader.registry), strict=True
    ):
        if reader.count(Query(kind, time=time, unreferenced_by=(relation, "subject_id"))):
            raise Waiting("attributions_pending")
    if reader.count(Query("gps_point", time=time, unreferenced_by=("gps_geocode", "gps_point_id"))):
        raise Waiting("geocode_pending")
    raw: list[EvidenceRecord] = []
    point_channels: dict[str, str] = {}
    geocode_sources: list[tuple[str, str]] = []
    for kind in RAW_TYPES:
        for r in iter_query(reader, Query(kind, time=time)):
            if not isinstance(r, SequentialRecord) or r.data_type != kind:
                raise Blocked("observation_envelope_invalid")
            raw.append(r)
            if kind == "gps_point":
                point_channels[r.id] = r.collection_channel_id
            elif kind == "gps_geocode":
                geocode_sources.append((r.payload["gps_point_id"], r.collection_channel_id))
    # A geocode inherits its point's event interval and channel. The global
    # unreferenced count above alone cannot detect a foreign-channel claim.
    if any(point_channels.get(point_id) != channel for point_id, channel in geocode_sources):
        raise Blocked("geocode_source_mismatch")
    if source_evidence:
        raw.extend(read_source_evidence(reader, time))
    raw.sort(key=lambda r: (r.event_start, r.id))
    return raw


def inputs(reader: Reader, interval: Interval, *, source_evidence: bool = False) -> Inputs:
    raw = raw_inputs(reader, interval, source_evidence=source_evidence)
    attrs = [
        a
        for relation in relations_for(reader.registry)
        for a in records(reader, relation, interval)
    ]
    attrs.sort(key=lambda a: (a.event_start or interval.start, a.id))
    entities = {}
    for a in attrs:
        kind, id = a.payload.get("target_type"), a.payload.get("target_id")
        if kind not in {"person", "place"} or a.data_type != f"{kind}_attribution":
            raise Waiting("attribution_target_pending")
        entity = semantic(reader, id, kind)
        entities[entity.id] = entity
    return Inputs(raw, attrs, list(entities.values()))


def check_refs(text: str, entities: list[SemanticRecord]) -> None:
    allowed = {(r.data_type, r.id) for r in entities}
    refs = REFERENCES.findall(text)
    if any(ref not in allowed for ref in refs):
        raise ValueError("unknown_entity_reference")
    if "[[" in REFERENCES.sub("", text):
        raise ValueError("invalid_reference_syntax")


def validate_anonymous_activity(activity: Activity) -> None:
    if "[[" in activity.title_md + activity.description_md:
        raise ValueError("segmentation_must_use_anonymous_titles")


def validate_activity(
    activity: Activity, interval: Interval, evidence: Sequence[EvidenceRecord]
) -> None:
    if activity.start < interval.start or activity.end > interval.end:
        raise ValueError("activity_out_of_range")
    by_id = {r.id: r for r in evidence}
    for id in activity.evidence_ids:
        if id not in by_id:
            raise ValueError("unknown_evidence_reference")
        r = by_id[id]
        if not TimeRange(activity.start, activity.end).overlaps(r.event_start, r.event_end):
            raise ValueError("evidence_outside_activity")


def validate_segments(
    result: Segmentation, interval: Interval, evidence: Sequence[EvidenceRecord]
) -> None:
    if not result.activities and not result.empty_reason.strip():
        raise ValueError("empty_segmentation_requires_reason")
    previous = interval.start
    for a in result.activities:
        validate_activity(a, interval, evidence)
        if a.start < previous:
            raise ValueError("overlapping_or_unsorted_activities")
        previous = a.end
