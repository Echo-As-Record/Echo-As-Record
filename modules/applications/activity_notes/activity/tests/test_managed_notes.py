"""Run real manual feedback, evidence, durable calls and note persistence with a fake model."""

from datetime import timedelta
from typing import Literal

import pytest
from ear_contracts import format_utc, new_id
from ear_extraction.demo import fixture_registry, submit
from ear_extraction.domain import Blocked, Call, Command, Interval, Rule
from ear_extraction.managed_notes import MAX_MANAGED_NOTES_WINDOW, ManagedRecordingNotes
from ear_extraction.orchestration import ExtractionService
from ear_extraction.persistence import records
from ear_storage_client import AppendRaw, Context, Create, MemoryStorage
from ear_storage_client.testing import make_sequential, ts

START = ts("2026-11-19T01:23:42.700Z")
WINDOW = Interval(start=START, end=START + MAX_MANAGED_NOTES_WINDOW)
ADAPTER = "ear-native/0.1.0+c32-fixture"


class Model:
    def __init__(self):
        self.calls: list[Call] = []
        self.propose_action = False

    def complete(self, call):
        self.calls.append(call)
        evidence = call.data["evidence"]
        ids = [row["id"] for row in evidence]
        if call.purpose == "segmentation":
            return {
                "activities": [
                    {
                        "start": evidence[0]["event_start"],
                        "end": evidence[-1]["event_end"],
                        "title_md": "Synthetic recording",
                        "evidence_ids": ids,
                    }
                ]
            }
        assert call.purpose == "generation"
        return {
            "body_md": "# Synthetic note",
            "evidence_ids": ids,
            **(
                {
                    "action": {
                        "kind": "reminder",
                        "title": "Must not be proposed",
                        "due_at": "2026-11-20T01:00:00Z",
                    }
                }
                if self.propose_action
                else {}
            ),
        }


class World:
    def __init__(self, *, seed_rule=True, rule_action=None, legacy=False):
        self.store = MemoryStorage(fixture_registry())
        self.client = self.store.client("extraction")
        self.gateway = Model()
        self.rule_id = new_id()
        self.other_id = new_id()
        self.rule = Rule(scope="Recorded activity", instruction="Write notes", action=rule_action)
        if seed_rule:
            self.client.write(
                [
                    Create("rule", self.rule_id, self.rule.model_dump(mode="json")),
                ],
                Context.system(),
            ).check()
        alternative = Rule(scope="Other", instruction="Private instruction", action="calendar")
        self.client.write(
            [
                Create("rule", self.other_id, alternative.model_dump(mode="json")),
            ],
            Context.system(),
        ).check()
        self.service = ExtractionService(
            self.client,
            self.gateway,
            transcript_only=legacy,
            transcript_summary_rule_id=self.rule_id if legacy else None,
            transcript_allowed_windows=(WINDOW,) if legacy else (),
            managed_recording_notes=(
                None
                if legacy
                else ManagedRecordingNotes(rule_id=self.rule_id, adapter_version=ADAPTER)
            ),
        )
        self.service.subscribe()

    def seed(self, start, end, **changes):
        payload = {
            "text": "Synthetic recording transcript",
            "audio_ref_id": new_id(),
            "local_speaker_id": new_id(),
            "voiceprint_id": None,
            "model_version": "fixture",
            "language": "en",
            "overlap": False,
            "upstream": {"speech_segment_id": "s", "audio_chunk_id": "c"},
        }
        payload.update(changes.pop("payload", {}))
        row = make_sequential(
            "transcript_segment",
            payload,
            start=start,
            end=end,
            **(
                {
                    "collection_channel_id": "phone:synthetic-a",
                    "preprocessor_id": "recording",
                    "preprocessor_version": ADAPTER.split("/", 1)[1],
                }
                | changes
            ),
        )
        self.store.client("adapter").write([AppendRaw(row)], Context.system()).check()
        return row

    def run(
        self,
        interval: Interval = WINDOW,
        *,
        kind: Literal["extract", "reextract", "extract_once"] = "extract",
        **fields,
    ):
        return self.process(submit(self.store, Command(kind=kind, interval=interval, **fields)))

    def process(self, run_id):
        self.service.process(run_id)
        run = self.client.get_system_record(run_id)
        assert run is not None
        return run

    def assert_no_send_or_business_write(self, run, reason):
        assert run.payload["error"] == reason
        assert run.payload["gateway_calls"] == [] and self.gateway.calls == []
        for kind in ("activity", "rule_selection", "artifact", "action_suggestion"):
            assert not records(self.client, kind)


@pytest.mark.parametrize("minutes,offset", [(15, 0), (11, 73), (10, 1081)])
def test_arbitrary_manual_scope_keeps_native_evidence_and_stock_floor(minutes, offset):
    w = World()
    start = START + timedelta(seconds=offset)
    end = start + timedelta(minutes=minutes)
    scope = Interval(start=start, end=end)
    rows = [
        w.seed(start + timedelta(seconds=offset), start + timedelta(seconds=offset + 30))
        for offset in range(0, minutes * 60, 30)
    ]
    first, last = rows[0], rows[-1]
    before = w.seed(start - timedelta(seconds=3), start + timedelta(seconds=2))
    after = w.seed(end - timedelta(seconds=2), end + timedelta(seconds=3))
    # This raw input would make general extraction wait for attribution/geocoding.
    gps = make_sequential("gps_point", {"latitude": 1, "longitude": 2}, start=start)
    w.store.client("adapter").write([AppendRaw(gps)], Context.system()).check()

    run = w.run(scope)
    assert run.payload["status"] == "succeeded", run.payload
    assert [(row["purpose"], row["state"]) for row in run.payload["gateway_calls"]] == [
        ("segmentation", "returned"),
        ("generation", "returned"),
    ]
    assert run.payload["model_calls"] == []
    for call in w.gateway.calls:
        assert call.root_feedback_id == run.payload["root_feedback_id"]
        assert call.data["evidence"] == [
            {
                "id": row.id,
                "text": row.payload["text"],
                "event_start": format_utc(row.event_start),
                "event_end": format_utc(row.event_end),
            }
            for row in rows
        ]
        assert all(
            value not in call.model_dump_json()
            for value in (
                gps.id,
                before.id,
                after.id,
                w.other_id,
                first.payload["audio_ref_id"],
                last.payload["local_speaker_id"],
            )
        )
    assert w.gateway.calls[0].data["interval"] == scope.model_dump(mode="json")
    assert w.gateway.calls[1].data["rule"] == {"instruction": w.rule.instruction}
    (activity,) = records(w.client, "activity")
    (selection,) = records(w.client, "rule_selection")
    (note,) = records(w.client, "artifact")
    assert selection.payload == {"activity_id": activity.id, "rule_ids": [w.rule_id]}
    assert (note.payload["rule_id"], note.payload["rule_version"]) == (w.rule_id, 1)
    assert (note.payload["activity_id"], note.payload["run_id"]) == (activity.id, run.id)
    assert note.payload["evidence_ids"] == [row.id for row in rows]
    assert {dep.depends_on.id for dep in w.client.dependencies_of(note.id)} == {
        activity.id,
        w.rule_id,
        *(row.id for row in rows),
    }
    assert not records(w.client, "action_suggestion")


@pytest.mark.parametrize(
    "problem,reason",
    [
        ("empty", "transcript_evidence_unavailable"),
        ("only_crossing", "transcript_evidence_unavailable"),
        ("blank", "managed_notes_recording_evidence_unverified"),
        ("other_adapter", "managed_notes_recording_evidence_unverified"),
        ("other_preprocessor", "managed_notes_recording_evidence_unverified"),
        ("other_channel", "managed_notes_recording_evidence_unverified"),
        ("bad_reference", "managed_notes_recording_evidence_unverified"),
        ("point", "managed_notes_recording_evidence_unverified"),
        ("missing_rule", "transcript_summary_rule_missing_or_superseded"),
        ("action_rule", "transcript_summary_rule_ineligible"),
        ("oversize", "managed_notes_interval_too_long"),
    ],
)
def test_unverified_input_fails_before_any_gateway_intent(problem, reason):
    w = World(
        seed_rule=problem != "missing_rule",
        rule_action="calendar" if problem == "action_rule" else None,
    )
    end = WINDOW.end
    if problem == "only_crossing":
        w.seed(START - timedelta(seconds=1), end)
    elif problem == "blank":
        w.seed(START, end, payload={"text": " \t "})
    elif problem == "other_channel":
        first = w.seed(START, end)
        w.seed(
            START,
            end,
            collection_channel_id="phone:synthetic-b",
            payload={"audio_ref_id": first.payload["audio_ref_id"]},
        )
    elif problem == "other_adapter":
        w.seed(START, end, preprocessor_version="0.1.0+other")
    elif problem == "other_preprocessor":
        w.seed(START, end, preprocessor_id="other")
    elif problem == "bad_reference":
        w.seed(START, end, payload={"audio_ref_id": None})
    elif problem == "point":
        w.seed(START, START)
    elif problem != "empty":
        w.seed(START, end)
    if problem == "oversize":
        end += timedelta(microseconds=1)
    run = w.run(Interval(start=START, end=end))
    assert run.payload["status"] == "blocked", run.payload
    w.assert_no_send_or_business_write(run, reason)


def test_new_manual_interval_cannot_repeat_an_unresolved_send(monkeypatch):
    w = World()
    w.seed(START, WINDOW.end)
    attempts = []

    def lost_response(call):
        attempts.append(call)
        raise RuntimeError("synthetic lost response")

    monkeypatch.setattr(w.gateway, "complete", lost_response)
    first = w.run()
    assert first.payload["error"] == "gateway_outcome_unknown"
    assert first.payload["gateway_calls"][0]["state"] == "sending"
    overlapping = Interval(start=START + timedelta(seconds=12), end=WINDOW.end)
    w.assert_no_send_or_business_write(w.run(overlapping), "overlapping_unresolved_model_call")
    assert len(attempts) == 1


def test_bypassing_manual_feedback_or_using_reextract_cannot_send():
    w = World()
    w.seed(START, WINDOW.end)
    with pytest.raises(Blocked, match="managed_notes_manual_extract_only"):
        w.service.schedule(WINDOW)
    cmd = Command(kind="extract", interval=WINDOW).model_dump(mode="json")
    for scheduled in (True, False):
        id = new_id()
        w.service._admit(id, cmd, Context.system(), scheduled=scheduled)
        w.assert_no_send_or_business_write(w.process(id), "managed_notes_manual_extract_only")
    w.assert_no_send_or_business_write(
        w.run(kind="reextract", preview={}),
        "managed_notes_manual_extract_only",
    )
    w.assert_no_send_or_business_write(
        w.run(kind="extract_once", target_id=new_id(), rule=w.rule),
        "managed_notes_manual_extract_only",
    )


def test_stock_default_floor_is_not_replaced_by_test_floor():
    w = World()
    w.seed(START, START + timedelta(minutes=9, seconds=59))
    run = w.run()
    assert run.payload["status"] == "succeeded"
    assert run.payload["detail"]["empty_reason"] == "no_supported_activity"
    assert [call.purpose for call in w.gateway.calls] == ["segmentation"]
    assert not records(w.client, "artifact")


def test_action_in_model_reply_cannot_write_a_note_or_suggestion():
    w = World()
    w.seed(START, WINDOW.end)
    w.gateway.propose_action = True
    run = w.run()
    assert run.payload["status"] == "failed"
    assert [call.purpose for call in w.gateway.calls] == ["segmentation", "generation"]
    for kind in ("activity", "rule_selection", "artifact", "action_suggestion"):
        assert not records(w.client, kind)


def test_legacy_allowlist_still_requires_an_exact_window():
    w = World(legacy=True)
    w.seed(START + timedelta(minutes=1), WINDOW.end)
    w.assert_no_send_or_business_write(
        w.run(Interval(start=START + timedelta(minutes=1), end=WINDOW.end)),
        "transcript_interval_not_allowed",
    )
    assert w.run().payload["status"] == "succeeded"
