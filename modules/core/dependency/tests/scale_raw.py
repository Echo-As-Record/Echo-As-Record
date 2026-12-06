"""Synthetic indexed test store: python -m modules.core.dependency.tests.scale_raw.

Measures scheduler I/O and admission only, not PostgreSQL query plans, HTTP,
fsync, journal or broker throughput. No production connection or input files.
"""

import json
from contextlib import nullcontext
from time import perf_counter
from typing import cast

from ear_contracts import DataChanged, SystemRecord, new_id, utcnow
from ear_contracts.sequential import SequentialRecord
from ear_dependency import DependencyService
from ear_storage_client import (
    MarkProcessed,
    MemoryStorage,
    Page,
    PutSystemRecord,
    Reader,
    StorageClient,
    WriteResult,
)
from ear_storage_client.testing import make_sequential


class Store:
    module = "dependency"

    def __init__(self):
        self.registry = MemoryStorage().registry
        now = utcnow()
        raw = make_sequential("gps_point", {"synthetic": True}, start=now)
        self.raw = SequentialRecord(**raw.model_dump(), version=1, ingested_at=now)
        self.records: dict[str, SystemRecord] = {}
        self.processed: set[str] = set()
        self.index: dict[tuple[str, str], set[str]] = {}
        self.queries = self.rows = 0

    def get(self, ident):
        return self.raw.model_copy(update={"id": ident})

    def is_processed(self, consumer, event_id):
        return event_id in self.processed

    def write(self, ops, context):
        # The real handle must keep audit and marker in one write batch.
        assert len(ops) == 2
        record, marker = ops
        assert isinstance(record, PutSystemRecord) and isinstance(marker, MarkProcessed)
        assert record.payload["status"] == "ignored" and record.payload["reason"] == "raw_append"
        assert marker.event_id not in self.processed
        now = utcnow()
        envelope = SystemRecord(
            id=record.id,
            data_type=record.data_type,
            revision=1,
            event_start=None,
            event_end=None,
            payload=dict(record.payload),
            writer="dependency",
            created_at=now,
            updated_at=now,
        )
        self.records[record.id] = envelope
        for key in ("schema_tag", "record_kind", "status", "reason"):
            self.index.setdefault((key, json.dumps(envelope.payload[key])), set()).add(record.id)
        self.processed.add(marker.event_id)
        return WriteResult(batch_id=new_id())

    def query(self, query):
        self.queries += 1
        candidates = [self.index.get((k, json.dumps(v)), set()) for k, v in query.where.items()]
        smallest = min(candidates, key=len)
        ids = sorted(ident for ident in smallest if all(ident in c for c in candidates))
        assert not query.contains and not query.cursor and len(ids) <= query.limit
        self.rows += len(ids)
        return Page(tuple(self.records[ident] for ident in ids), None)


class Service(DependencyService):
    def __init__(self, store):
        self._configure(cast(StorageClient, store))

    def _admission_reader(self):
        return nullcontext(cast(Reader, self.client))

    def _records_reader(self):
        return nullcontext(cast(Reader, self.client))


def run(count=200_000):
    store = Store()
    service = Service(store)
    start = interval = perf_counter()
    samples = []
    for index in range(1, count + 1):
        event = DataChanged(
            event_id=new_id(),
            occurred_at=utcnow(),
            data_type="gps_point",
            data_id=new_id(),
            operation="created",
            new_version=1,
            old_version=None,
            root_feedback_id="system",
            depth=0,
            skip_history=False,
        )
        service.handle(event)
        if index % 100 == 0:
            queries, rows = store.queries, store.rows
            service.tick()
            assert store.queries - queries == 8 and store.rows - rows == 0
        if index % 50_000 == 0:
            now = perf_counter()
            samples.append(
                {
                    "events": index,
                    "interval_seconds": round(now - interval, 3),
                    "queries_per_tick": 8,
                    "rows_per_tick": 0,
                }
            )
            interval = now
    assert len(store.records) == len(store.processed) == count
    print(
        json.dumps(
            {
                "events": count,
                "seconds": round(perf_counter() - start, 3),
                "audit_records": len(store.records),
                "samples": samples,
            }
        )
    )


if __name__ == "__main__":
    run()
