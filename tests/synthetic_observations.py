"""Already-normalized synthetic observations for downstream lifecycle tests (no importers)."""

import json
from pathlib import Path

from ear_contracts.sequential import NewSequentialRecord
from ear_storage_client import AppendRaw, Context


def observations(*, distinct_people=True):
    rows = json.loads((Path(__file__).parent / "fixtures/observations.json").read_bytes())
    if distinct_people:
        for row in rows:
            if row["data_type"] == "voiceprint":
                payload = row["payload"]
                first = payload["upstream"]["resolution_id"].endswith("-1")
                payload["embedding"]["values"] = [1.0, 0.0, 0.0] if first else [0.0, 1.0, 0.0]
    return rows


def publish(storage, rows):
    ops = [AppendRaw(NewSequentialRecord.model_validate_json(json.dumps(row))) for row in rows]
    storage.write(ops, Context.system()).check()
