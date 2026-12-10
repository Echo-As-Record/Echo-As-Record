"""Pure synthetic account flow: real worker, Gateway HTTP boundary/journal and note writes."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from ear_contracts import DataChanged, new_id
from ear_extraction.demo import fixture_registry
from ear_extraction.domain import Command, Interval, Rule
from ear_extraction.model_io import SYSTEM
from ear_extraction.portable import approved_window, run, transcript_tasks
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


def account_fixture(subject):
    store = MemoryStorage(fixture_registry())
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
        kind="extract", interval=Interval.model_validate({"start": START, "end": END})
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
        {"window_end": "2026-01-01T01:16:00Z"},
        {"window_start": END},
        {"window_end": ""},
        {"allow_model_calls": 1},
        {"allow_model_calls": False},
    ],
)
def test_missing_invalid_or_excessive_scope_stays_off(changes):
    assert approved_window(SETTINGS | changes) is None


def test_authorized_manual_interval_with_account_gateway(tmp_path):
    store, remote, tasks, evidence = account_fixture("one")
    other_store, _, other_tasks, other_evidence = account_fixture("two")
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
