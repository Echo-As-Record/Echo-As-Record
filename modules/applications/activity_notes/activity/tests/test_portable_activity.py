"""Pure synthetic account flow: real worker, Gateway HTTP boundary/journal and note writes."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from ear_contracts import DataChanged, new_id
from ear_extraction.domain import Command, Interval, Rule
from ear_extraction.managed_notes import PortableRecordingNotes
from ear_extraction.model_io import SYSTEM
from ear_extraction.portable import (
    MANUAL_EXTRACT_MAX_SECONDS,
    approved_window,
    run,
    transcript_tasks,
)
from ear_llm_gateway import Gateway, GatewayClient, ProviderResult, create_app
from ear_llm_gateway.journal import Journal
from ear_storage_client import AppendRaw, Context, Create, MemoryStorage, Query
from ear_storage_client.remote_errors import AuthenticationError
from ear_storage_client.testing import make_raw, make_sequential
from fastapi.testclient import TestClient

START, END = "2026-01-01T01:00:00Z", "2026-01-01T01:15:00Z"
SETTINGS = {"allow_model_calls": True, "window_start": START, "window_end": END}


class SyntheticRemote:
    def __init__(self, store, feedback):
        self.client = store.client("extraction")
        self.event = next(
            e for e in store.events if isinstance(e, DataChanged) and e.data_id == feedback.id
        )
        self.handler = None
        self.profiles = []
        self.lookups = []

    def get(self, rid):
        self.lookups.append(rid)
        return self.client.get(rid)

    def __getattr__(self, name):
        return getattr(self.client, name)

    def subscribe(self, *args):
        raise AssertionError("must not consume the shared queue")

    def manual_feedback_event(self, fid):
        return self.event if self.event.data_id == fid else None

    def snapshot(self, *, profile):
        self.profiles.append(profile)
        assert profile == "transcript_extraction"
        return self.client.snapshot()


class Provider:
    def __init__(self):
        self.seen = []

    def describe(self):
        return "fixture", 1

    def complete(self, call, **_):
        self.seen.append(call)
        evidence = call.data["evidence"]
        ids = [row["id"] for row in evidence]
        if call.purpose == "segmentation":
            return ProviderResult(
                {
                    "activities": [
                        {"start": START, "end": END, "title_md": "fixture", "evidence_ids": ids}
                    ]
                }
            )
        assert call.purpose == "generation"
        return ProviderResult({"body_md": "synthetic note", "evidence_ids": ids})


def account_fixture(subject, *, end=END, registry=None):
    if registry is None:
        from ear_extraction.demo import fixture_registry

        registry = fixture_registry()
    store = MemoryStorage(registry)
    rule = new_id()
    value = Rule(scope="synthetic recording", instruction="Write notes").model_dump(mode="json")
    store.client("extraction").write([Create("rule", rule, value)], Context.system()).check()
    evidence = make_sequential(
        "transcript_segment",
        {"text": "synthetic " + subject, "audio_ref_id": new_id(), "source_system": "ear-native"},
        start=START,
        end=END,
        preprocessor_id="recording",
        preprocessor_version="0.1.0+release.g2.a11.cuda-cpu-cpu",
    )
    store.client("adapter").write([AppendRaw(evidence)], Context.system()).check()
    command = Command(
        kind="extract", interval=Interval.model_validate({"start": START, "end": end})
    )
    feedback = make_raw(
        "feedback",
        {"module": "extraction", "command": command.model_dump(mode="json")},
        start=END,
        adapter_version="api-v1",
        device="api_" + subject,
        channel="api",
    )
    # This earlier, unconfirmed request is indistinguishable by interval, source and
    # command. Only the canonical ID returned by the confirmed action may be handled.
    prior_id = new_id()
    prior = feedback.model_copy(update={"id": prior_id, "dedup_key": prior_id})
    store.client("api").write([AppendRaw(prior)], Context.feedback(prior_id)).check()
    store.client("api").write([AppendRaw(feedback)], Context.feedback(feedback.id)).check()
    client = SyntheticRemote(store, feedback)
    port = transcript_tasks(
        cast(Any, client), rule_id=rule, adapter_version="ear-native/0.1.0+release"
    )
    return store, client, port, evidence


@pytest.mark.parametrize(
    "changes",
    [
        {"window_end": "2026-01-02T02:00:00+01:00"},
        {"window_end": "2026-01-02T01:00:00"},
        {"window_start": END},
        {"window_end": ""},
        {"allow_model_calls": 1},
        {"allow_model_calls": False},
    ],
)
def test_missing_or_invalid_scope_stays_off(changes):
    assert approved_window(SETTINGS | changes) is None


def test_wide_standing_authorization_scope_is_accepted():
    wide = approved_window(
        {
            "allow_model_calls": True,
            "window_start": "1970-01-01T00:00:00Z",
            "window_end": "2099-12-31T23:59:59Z",
        }
    )
    assert wide is not None
    assert wide.end - wide.start > timedelta(days=365 * 100)


def test_authorized_manual_interval_with_account_gateway(tmp_path):
    exercise_account_gateway(tmp_path)


def exercise_account_gateway(tmp_path, *, registry=None):
    store, remote, tasks, evidence = account_fixture("one", registry=registry)
    other_store, _, other_tasks, other_evidence = account_fixture("two", registry=registry)
    provider = Provider()
    routes = []

    def caller(token):
        if token != "a" * 43:
            raise AuthenticationError("invalid fixture identity")
        return nullcontext(store.client("extraction"))

    with closing(Journal(str(tmp_path / "journal.sqlite3"))) as journal:
        gateway = Gateway(
            callers=caller,
            writer=store.client("llm_gateway"),
            provider=provider,
            journal=journal,
            aliases={"default": "fixture"},
        )
        with TestClient(create_app(gateway)) as server:

            def forward(request):
                routes.append(request.url.path)
                reply = server.request(
                    request.method,
                    request.url.path,
                    content=request.content,
                    headers=dict(request.headers),
                )
                return httpx.Response(reply.status_code, json=reply.json())

            tr = httpx.MockTransport(forward)
            with (
                GatewayClient(
                    "http://gateway.invalid", "a" * 43, transport=tr, system=SYSTEM
                ) as model,
                GatewayClient(
                    "http://gateway.invalid", "b" * 43, transport=tr, system=SYSTEM
                ) as wrong,
            ):
                ctx = SimpleNamespace(
                    subject="one",
                    request_id=None,
                    account_settings=SETTINGS,
                    stopping=lambda: False,
                    admit=lambda: True,
                    authorized=lambda: True,
                    capabilities={"model.generate": model, "storage.transcript_extraction": tasks},
                )
                assert run(ctx) == "idle" and routes == [] and remote.lookups == []
                assert store.reader().count(Query("extraction_run")) == 0
                ctx.request_id = remote.event.data_id
                assert not wrong.available()
                ctx.capabilities.update(
                    {"model.generate": wrong, "storage.transcript_extraction": other_tasks}
                )
                assert run(ctx) == "unavailable"
                assert other_store.reader().count(Query("extraction_run")) == 0
                ctx.capabilities["model.generate"] = model
                assert run(ctx) == "refused"  # Other account's authenticated feedback source.
                assert other_store.reader().count(Query("extraction_run")) == 0
                ctx.capabilities.update(
                    {"model.generate": model, "storage.transcript_extraction": tasks}
                )
                ctx.account_settings = SETTINGS | {"allow_model_calls": False}
                assert run(ctx) == "disabled" and not provider.seen
                ctx.account_settings = SETTINGS | {"window_start": "2026-01-01T01:01:00Z"}
                assert run(ctx) == "refused" and not provider.seen
                ctx.account_settings = SETTINGS
                with ThreadPoolExecutor(max_workers=2) as workers:
                    results = list(workers.map(run, [ctx, ctx]))
                assert "processed" in results
                assert run(ctx) == "idle"
                assert store.reader().count(Query("extraction_run")) == 1
    assert [call.purpose for call in provider.seen] == ["segmentation", "generation"]
    assert all(
        other_evidence.id not in call.model_dump_json()
        and evidence.payload["audio_ref_id"] not in call.model_dump_json()
        for call in provider.seen
    )
    assert all(c.root_feedback_id == remote.event.data_id for c in provider.seen)
    other_feedback = [
        e
        for e in store.events
        if isinstance(e, DataChanged)
        and e.data_type == "feedback"
        and e.event_id != remote.event.event_id
    ]
    assert len(other_feedback) == 1
    assert other_feedback[0].data_id not in remote.lookups
    assert not remote.client.is_processed("extraction.jobs", other_feedback[0].event_id)
    assert remote.profiles == ["transcript_extraction"]
    notes = store.reader().query(Query("artifact")).items
    assert len(notes) == 1 and notes[0].payload["evidence_ids"] == [evidence.id]
    assert other_store.reader().count(Query("artifact")) == 0
    assert store.reader().count(Query("llm_call")) == 2


DAY_END = "2026-01-02T01:00:00Z"


def test_exact_rolling_utc_day_not_calendar_midnight():
    assert MANUAL_EXTRACT_MAX_SECONDS == 86400
    exact = approved_window(SETTINGS | {"window_end": DAY_END})
    assert exact and exact.end - exact.start == timedelta(days=1)
    assert approved_window(SETTINGS | {"window_end": "2026-01-01T01:15:01Z"}) is not None


@pytest.mark.parametrize("outcome", ["success", "total_budget", "unknown", "expired_lease"])
def test_exact_day_multiple_activities_pages_and_atomic_commit(monkeypatch, outcome):
    from ear_extraction import portable

    store, remote, tasks, first = account_fixture("day", end=DAY_END)
    # >100 rows verifies the default 100-row Query page isn't mistaken for end-of-input.
    # Force UTF-8 bounded chunking/merge and partial-note consolidation in this synthetic day.
    monkeypatch.setattr(PortableRecordingNotes, "max_request_bytes", 14 * 1024)
    if outcome == "total_budget":
        monkeypatch.setattr(portable, "MAX_PORTABLE_CALLS", 3)
    t = datetime.fromisoformat(START)
    end = datetime.fromisoformat(DAY_END)
    clock = [end]

    class ClockedService(portable._Service):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs, clock=lambda: clock[0])

    monkeypatch.setattr(portable, "_Service", ClockedService)
    first_id = new_id()

    def row(start, stop, text):
        return make_sequential(
            "transcript_segment",
            {"text": text, "audio_ref_id": first_id, "source_system": "ear-native"},
            start=start,
            end=stop,
            preprocessor_id="recording",
            preprocessor_version=first.preprocessor_version,
        )

    t += timedelta(minutes=15)
    rows = [
        row(t + timedelta(seconds=10 * i), t + timedelta(seconds=10 * (i + 1)), "合成记录" * 30)
        for i in range(105)
    ]
    afternoon = end - timedelta(hours=8)
    rows += [
        row(afternoon, afternoon + timedelta(minutes=20), "afternoon fixture"),
        row(end - timedelta(minutes=20), end, "evening fixture"),
    ]
    crossing = [
        row(t - timedelta(minutes=16), t - timedelta(minutes=14), "outside-start"),
        row(end - timedelta(seconds=1), end + timedelta(seconds=1), "outside-end"),
    ]
    store.client("adapter").write([AppendRaw(r) for r in rows + crossing], Context.system()).check()
    observed = set()
    purposes = []

    class DailyModel:
        def available(self):
            return True

        def complete(self, call):
            purposes.append(call.purpose)
            assert (
                store.reader().count(Query("activity"))
                == store.reader().count(Query("artifact"))
                == 0
            )
            if outcome == "unknown" and call.purpose == "generation":
                raise OSError("synthetic lost reply")
            if call.purpose == "merge_activities":
                return {"merge": True, "title_md": "one block"}
            if call.purpose == "consolidation":
                ids = [r["evidence_ids"][0] for r in call.data["partial_results"]]
                return {"body_md": "summary", "evidence_ids": ids}
            evidence = call.data["evidence"]
            assert not {r.id for r in crossing} & {r["id"] for r in evidence}
            ids = (
                [evidence[0]["id"], evidence[-1]["id"]]
                if len(evidence) > 1
                else [evidence[0]["id"]]
            )
            if call.purpose == "segmentation":
                observed.update(r["id"] for r in evidence)
                return {
                    "activities": [
                        {
                            "start": call.data["interval"]["start"],
                            "end": call.data["interval"]["end"],
                            "title_md": "synthetic",
                            "evidence_ids": ids,
                        }
                    ]
                }
            assert call.purpose == "generation"
            if outcome == "expired_lease" and rows[-1].id in ids:
                # The last reply came back after the owner's full-day lease expired.
                # Its known result must not publish this stale plan or repeat a model call.
                state = remote.client.get_system_record(remote.event.event_id)
                assert state is not None
                lease_end = datetime.fromisoformat(state.payload["lease_until"])
                assert lease_end - clock[0] >= timedelta(seconds=portable.MAX_PORTABLE_CALLS * 90)
                clock[0] = lease_end
            return {"body_md": "synthetic note", "evidence_ids": ids}

    model = DailyModel()
    interval = Interval.model_validate({"start": START, "end": DAY_END})

    def run_one(window):
        return tasks.run_one(
            cast(Any, model),
            window,
            feedback_id=remote.event.data_id,
            subject="day",
            admit=lambda: True,
            authorized=lambda: True,
        )

    wide_scope = Interval.model_validate(
        {"start": "1970-01-01T00:00:00Z", "end": "2099-12-31T23:59:59Z"}
    )
    _, overlong_remote, overlong_tasks, _ = account_fixture(
        "day", end="2026-01-02T01:00:00.000001Z"
    )
    assert (
        overlong_tasks.run_one(
            cast(Any, model),
            wide_scope,
            feedback_id=overlong_remote.event.data_id,
            subject="day",
            admit=lambda: True,
            authorized=lambda: True,
        )
        == "unavailable"
    )
    assert (
        run_one(Interval(start=interval.start + timedelta(microseconds=1), end=interval.end))
        == "refused"
    )
    assert (
        run_one(Interval(start=interval.start, end=interval.end - timedelta(microseconds=1)))
        == "refused"
    )
    assert not purposes
    assert run_one(wide_scope) == "processed"
    state = remote.client.get_system_record(remote.event.event_id)
    assert state is not None
    if outcome == "success":
        assert state.payload["status"] == "succeeded", state.payload["error"]
        assert observed == {first.id, *(r.id for r in rows)}
        assert {"merge_activities", "consolidation"} <= set(purposes)
        assert 5 < len(purposes) <= portable.MAX_PORTABLE_CALLS
        assert (
            store.reader().count(Query("activity")) == store.reader().count(Query("artifact")) == 3
        )
    else:
        assert (
            state.payload["error"]
            == {
                "unknown": "gateway_outcome_unknown",
                "total_budget": "transcript_max_calls_exceeded",
                "expired_lease": "portable_run_lease_expired",
            }[outcome]
        )
        if outcome == "total_budget":
            assert len(purposes) == 3
        elif outcome == "unknown":
            assert state.payload["gateway_calls"][-1]["state"] == "sending"
        assert (
            store.reader().count(Query("activity")) == store.reader().count(Query("artifact")) == 0
        )
    count = len(purposes)
    assert run_one(interval) == "idle" and len(purposes) == count


def test_only_matching_npu_release_and_model_can_feed_portable_notes():
    from ear_contracts.native_audio import NPU_MODEL_VERSION
    from ear_contracts.sequential import SequentialRecord

    store, _, _, written = account_fixture("npu")
    evidence = store.client("extraction").get(written.id)
    assert isinstance(evidence, SequentialRecord)
    base = "0.1.0+local-" + "c" * 64
    notes = PortableRecordingNotes(rule_id=new_id(), adapter_version="ear-native/" + base)
    row = evidence.model_copy(
        update={
            "preprocessor_version": base + ".g1.a2147483647.npu-cpu-cpu",
            "payload": evidence.payload | {"model_version": NPU_MODEL_VERSION},
        }
    )
    assert notes.accepts_version(row)
    assert not notes.accepts_version(row.model_copy(update={"payload": evidence.payload}))
    for suffix in [
        ".g1.a2147483648.npu-cpu-cpu",
        ".g01.a1.npu-cpu-cpu",
        ".g1.a1.cpu-npu-cpu",
        ".g1.a1.npu-cpu-npu",
        ".g2.a4.cuda-cpu-cpu",
        ".g2.a4.cpu-cpu-cpu",
    ]:
        assert not notes.accepts_version(
            row.model_copy(update={"preprocessor_version": base + suffix})
        )
    other = notes.model_copy(update={"adapter_version": "ear-native/" + base[:-1] + "a"})
    assert not other.accepts_version(row)
    compatible = PortableRecordingNotes(
        rule_id=other.rule_id,
        adapter_version=other.adapter_version,
        previous_recording_sha256="c" * 64,
        approved_interval=Interval.model_validate({"start": START, "end": END}),
    )
    current = row.model_copy(
        update={"id": new_id(), "preprocessor_version": base[:-1] + "a.g2.a1.npu-cpu-cpu"}
    )
    assert compatible.accepts_version(current) and compatible.accepts_version(row)
    assert not compatible.accepts_version(row.model_copy(update={"payload": evidence.payload}))
    assert not compatible.accepts_version(
        row.model_copy(update={"payload": row.payload | {"source_system": "other"}})
    )
    from ear_extraction.domain import Blocked

    interval = compatible.approved_interval
    assert interval is not None
    assert compatible.scoped_evidence([current, row], interval) == [current, row]
    unrelated = row.model_copy(update={"preprocessor_version": base[:-1] + "b.g1.a1.npu-cpu-cpu"})
    with pytest.raises(Blocked, match="evidence_unverified"):
        compatible.scoped_evidence([row, unrelated], interval)
    with pytest.raises(Blocked, match="interval_not_approved"):
        compatible.scoped_evidence(
            [row], Interval(start=interval.start, end=interval.end + timedelta(seconds=1))
        )


def test_only_operator_pinned_previous_local_digest_is_accepted(tmp_path):
    from ear_extraction.portable import bind_release

    base = {"recording_profile": "local-" + "d" * 64}
    valid = base | {"previous_recording_sha256": "a" * 64}
    assert bind_release(tmp_path, base) == base
    assert bind_release(tmp_path, valid) == valid
    for invalid in (None, True, "*", ["a" * 64], "a" * 63, "A" * 64, "d" * 64, "a" * 64 + "\n"):
        with pytest.raises(ValueError):
            bind_release(tmp_path, base | {"previous_recording_sha256": invalid})
    for extra in ({"recording_profile": "release"}, {"allow_any": True}):
        with pytest.raises(ValueError):
            bind_release(tmp_path, valid | extra)
