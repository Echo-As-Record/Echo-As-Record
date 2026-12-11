"""Source-neutral, bounded projection for the opt-in general extraction pipeline."""

from collections.abc import Sequence

from ear_contracts import RawRecord, SemanticRecord, format_utc
from ear_contracts.sequential import SequentialRecord
from ear_contracts.source_evidence import SOURCE_EVIDENCE, SourceEvidencePayload
from ear_storage_client import PermissionDenied, Query, Reader, TimeRange, iter_query
from ear_storage_client.remote_errors import SnapshotUnavailable

from ear_extraction.domain import Blocked

EvidenceRecord = SequentialRecord | RawRecord

MAX_SOURCE_ROWS = 2_000


def read_source_evidence(reader: Reader, time: TimeRange) -> list[RawRecord]:
    # Revisions retain the same event range, so an interval lookup sees all
    # revisions of any object it sees at all. Arrival order is immaterial.
    latest: dict[tuple[str, str], tuple[int, RawRecord]] = {}
    try:
        for count, row in enumerate(iter_query(reader, Query(SOURCE_EVIDENCE, time=time)), 1):
            if count > MAX_SOURCE_ROWS:
                raise Blocked("source_evidence_row_budget_exceeded")
            if not isinstance(row, RawRecord) or row.data_type != SOURCE_EVIDENCE:
                raise Blocked("source_evidence_invalid")
            payload = SourceEvidencePayload.model_validate(row.payload)
            key = (row.source.channel, payload.source_id)
            previous = latest.get(key)
            if previous is not None:
                record = previous[1]
                if (row.event_start, row.event_end) != (record.event_start, record.event_end):
                    raise Blocked("source_evidence_inconsistent_time")
                if previous[0] == payload.revision and record.id != row.id:
                    raise Blocked("source_evidence_revision_conflict")
            if previous is None or previous[0] < payload.revision:
                latest[key] = payload.revision, row
    except SnapshotUnavailable:
        raise
    except PermissionDenied:
        raise Blocked("source_evidence_not_authorized") from None
    return [row for _, row in latest.values()]


def supports_activity(row: EvidenceRecord) -> bool:
    return row.data_type != SOURCE_EVIDENCE or row.payload["kind"] == "text"


def model_row(row: RawRecord) -> dict:
    return {
        "id": row.id,
        "data_type": SOURCE_EVIDENCE,
        "event_start": format_utc(row.event_start),
        "event_end": format_utc(row.event_end),
        "kind": row.payload["kind"],
        "text": row.payload["text"],
    }


def require_available_citations(rows: Sequence[EvidenceRecord], *payloads: dict) -> None:
    """Protect generic evidence in old results when using a reduced input profile."""
    visible = {row.id for row in rows}
    for payload in payloads:
        for id in payload.get("source_evidence_ids", ()):
            if id not in visible:
                raise Blocked("source_evidence_citation_unavailable")


def activity_citation_rows(reader: Reader, *records: SemanticRecord) -> list[RawRecord]:
    ids = list(
        dict.fromkeys(
            id for record in records for id in record.payload.get("source_evidence_ids", ())
        )
    )
    return [
        row
        for id in ids
        if isinstance((row := reader.get(id)), RawRecord) and row.data_type == SOURCE_EVIDENCE
    ]
