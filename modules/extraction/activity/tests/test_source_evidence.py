"""The generic payload is not trusted for activities or product actions by itself."""

from datetime import timedelta

import pytest
from ear_contracts import RawRecord
from ear_contracts.optional_sources import SOURCE_EVIDENCE_SPEC
from ear_contracts.source_evidence import SOURCE_EVIDENCE
from ear_extraction.activity_duration import meets_activity_floor
from ear_extraction.artifacts import validate_generated
from ear_extraction.demo import fixture_registry
from ear_extraction.domain import Activity, Generated, Rule
from ear_extraction.segmentation import Inputs
from ear_extraction.source_evidence import model_row, read_source_evidence
from ear_storage_client import AppendRaw, Context, MemoryStorage, TimeRange
from ear_storage_client.testing import make_raw, ts


def test_revisions_medium_agnostic_and_context_cannot_establish_duration_or_product():
    begin, ten, end = map(
        ts, ("2026-01-05T09:00:00Z", "2026-01-05T09:10:00Z", "2026-01-05T10:00:00Z")
    )
    store = MemoryStorage(fixture_registry().extend_core(SOURCE_EVIDENCE_SPEC))

    def make(id, channel, revision, kind, start, stop):
        return make_raw(
            SOURCE_EVIDENCE,
            {
                "source_id": id,
                "revision": revision,
                "kind": kind,
                "text": f"synthetic {revision}",
            },
            channel=channel,
            start=start,
            end=stop,
        )

    current = make("same-external-id", "mail", 2, "text", begin, begin)
    obsolete = make("same-external-id", "mail", 1, "text", begin, begin)
    other = make("same-external-id", "other", 1, "text", ten, ten)
    context = make("context", "assistant", 1, "context", begin, end)
    store.client("storage").write(
        [AppendRaw(r) for r in (current, obsolete, other, context)], Context.system()
    ).check()
    rows = read_source_evidence(store.client("extraction"), TimeRange(begin, end))
    assert {r.id for r in rows} == {current.id, other.id, context.id}
    assert all(isinstance(r, RawRecord) for r in rows)
    assert all("source_id" not in model_row(r) and "channel" not in model_row(r) for r in rows)
    by_id = {r.id: r for r in rows}
    activity = Activity(
        start=begin, end=end, title_md="Example", evidence_ids=[current.id, context.id]
    )
    assert not meets_activity_floor(activity, by_id, timedelta(minutes=10))
    assert meets_activity_floor(
        activity.model_copy(update={"evidence_ids": [current.id, other.id]}),
        by_id,
        timedelta(minutes=10),
    )
    with pytest.raises(ValueError, match="artifact_requires_supporting_evidence"):
        validate_generated(
            Generated(body_md="unsupported result", evidence_ids=[context.id]),
            Rule(scope="example", instruction="summarize"),
            Inputs(rows, [], []),
            rejudge=False,
        )
