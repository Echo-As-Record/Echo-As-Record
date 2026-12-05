"""All scheduler state goes through the public SDK, never a private state dict."""

from ear_contracts import SystemRecord
from ear_storage_client import PutSystemRecord, Query, Reader, iter_query

from ear_dependency.domain import SCHEMA, Step, Trigger

Record = Step | Trigger


def load(reader: Reader, limit: int, *, history: bool = False) -> dict[str, tuple[Record, int]]:
    """Bound the working closure, including terminal evidence still needed by it.

    Existing v1 payloads need no migration. Full audit reads are explicit and
    separately bounded by the caller; ticks never request history.
    """
    records: dict[str, tuple[Record, int]] = {}

    def add(item: SystemRecord) -> None:
        if item.id in records:
            return
        if len(records) >= limit:
            raise RuntimeError("record_limit: no partial recovery or false completion")
        if item.payload.get("schema_tag") != SCHEMA:
            raise RuntimeError("invalid propagation envelope")
        cls = Step if item.payload.get("record_kind") == "step" else Trigger
        records[item.id] = (cls.model_validate(item.payload), item.revision)

    def query(where: dict, contains: dict | None = None) -> None:
        for item in iter_query(
            reader,
            Query(
                "propagation_record",
                where={"schema_tag": SCHEMA, **where},
                contains=contains or {},
                limit=min(limit + 1, 1000),
            ),
        ):
            if not isinstance(item, SystemRecord):
                raise RuntimeError("invalid propagation envelope")
            add(item)

    if history:
        query({})
        return records
    for status in ("open", "expanded", "waiting", "blocked"):
        query(
            {
                "record_kind": "trigger",
                "status": status,
                **({"reason": None} if status == "blocked" else {}),
            }
        )
    # Closed generations are fetched through unresolved triggers below. This
    # also recovers done+pending_causes after a crash without scanning done history.
    for state in ("pending", "intent", "requested", "blocked"):
        query({"record_kind": "step", "state": state, "successor_id": None})
    for record, _ in list(records.values()):
        if isinstance(record, Trigger):
            query({"record_kind": "step"}, {"trigger_ids": record.id})
    pending = list(records)
    visited: set[str] = set()
    while pending:
        ident = pending.pop()
        if ident in visited:
            continue
        visited.add(ident)
        record, _ = records[ident]
        if not isinstance(record, Step):
            continue
        for reference in record.upstream_step_ids + (
            [record.successor_id] if record.successor_id else []
        ):
            if reference not in records:
                item = reader.get_system_record(reference)
                if item is None:
                    raise RuntimeError("missing propagation reference")
                add(item)
            if not isinstance(records[reference][0], Step):
                raise RuntimeError("invalid propagation reference")
            pending.append(reference)
    return records


def latest(reader: Reader, target: str) -> tuple[Step, int] | None:
    """Target-local history preserves generation counts even after closure."""
    result: tuple[Step, int] | None = None
    for item in iter_query(
        reader,
        Query(
            "propagation_record",
            where={
                "schema_tag": SCHEMA,
                "record_kind": "step",
                "target_id": target,
                "successor_id": None,
            },
        ),
    ):
        if not isinstance(item, SystemRecord):
            raise RuntimeError("invalid propagation envelope")
        step = Step.model_validate(item.payload)
        if result is None or step.generation > result[0].generation:
            result = (step, item.revision)
    return result


def put(record: Record, revision: int | None = None) -> PutSystemRecord:
    return PutSystemRecord(
        "propagation_record", record.id, record.model_dump(mode="json"), expected_revision=revision
    )
