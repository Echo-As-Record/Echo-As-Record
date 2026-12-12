"""First cross-module loop, NOT the eight-step MVP acceptance.

Synthetic input -> attribution/extraction -> correction without downstream changes.
Platform: MemoryStorage. Model: deterministic fake, NOT gateway HTTP or real LLM.
Feedback uses the API input model, NOT the HTTP authentication/status endpoints.
No external actions run. Includes independent v1.2 rule selection; no deployment.
"""

from typing import Literal

from ear_api.models import FeedbackInput
from ear_contracts import (
    ReevaluationRequested,
    SemanticRecord,
    new_id,
)
from ear_contracts.sequential import SequentialRecord
from ear_extraction.demo import DemoGateway
from ear_extraction.domain import Call
from ear_extraction.orchestration import ExtractionService
from ear_location_attribution.matching import MatchConfig as LocationConfig
from ear_location_attribution.service import AttributionService as LocationService
from ear_recording_attribution.feedback import feedback_result_id
from ear_recording_attribution.matching import MatchConfig
from ear_recording_attribution.service import AttributionService
from ear_storage.core_deployment import core_mvp_registry
from ear_storage_client import AppendRaw, Context, MemoryStorage, Query
from ear_storage_client.testing import make_raw, make_sequential

from tests.synthetic_observations import observations, publish


class SyntheticModel(DemoGateway):
    def __init__(self):
        self.calls: list[Call] = []
        self.subject: str | None = None

    def complete(self, call: Call) -> dict:
        self.calls.append(call)
        if call.purpose == "segmentation":
            # The synthetic meeting is witnessed from the first to last utterance.
            speech = [r for r in call.data["evidence"] if r["data_type"] == "transcript_segment"]
            return {
                "activities": [
                    {
                        "start": speech[0]["event_start"],
                        "end": speech[-1]["event_end"],
                        "title_md": "Synthetic meeting",
                        "evidence_ids": [r["id"] for r in speech],
                    }
                ]
            }
        if call.purpose not in {"generation", "reevaluation"}:
            return super().complete(call)
        selected = next(
            r for r in call.data["attributions"] if r["payload"]["subject_id"] == self.subject
        )
        instruction = call.data["rule"]["payload"]["instruction"]
        body = (
            "Synthetic unchanged note."
            if instruction == "fixed"
            else "Synthetic owner: " + selected["payload"]["target_id"]
        )
        if call.purpose == "reevaluation" and body == call.data["old_artifact"]["body_md"]:
            return {"unchanged": True}
        result = {"body_md": body, "evidence_ids": [call.data["evidence"][0]["id"]]}
        if instruction != "fixed":
            result["action"] = {"kind": "reminder", "title": body, "due_at": "2026-11-06T09:00:00Z"}
        return result


def feedback(
    storage: MemoryStorage,
    module: Literal["extraction", "attribution"],
    command: dict,
) -> str:
    normalized = FeedbackInput(
        request_id=new_id(), module=module, command=command
    ).normalized_command()
    record = make_raw(
        "feedback",
        {
            "module": "recording_attribution" if module == "attribution" else module,
            "command": normalized,
        },
        start="2026-11-05T10:00:00Z",
        channel="api",
    )
    storage.client("api").write([AppendRaw(record)], Context.feedback(record.id)).check()
    return record.id


def rows(storage: MemoryStorage, kind: str) -> list[SemanticRecord]:
    result = storage.client("api").query(Query(kind)).items
    assert all(isinstance(r, SemanticRecord) for r in result)
    return [r for r in result if isinstance(r, SemanticRecord)]


def test_correction_preserves_existing_extraction_without_automatic_reevaluation():
    storage = MemoryStorage(core_mvp_registry(), duplicate_delivery=True)
    attribution = AttributionService.business(
        storage.client("recording_attribution"),
        config=MatchConfig(
            cosine_threshold=0.9,
            unnamed_margin=0.0,
            named_threshold=0.9,
            named_margin=0.0,
            aggregation="max",
            top_k=None,
            safe_anonymous_reuse=True,
        ),
    )
    attribution.subscribe()
    LocationService.business(
        storage.client("location_attribution"), config=LocationConfig(100)
    ).subscribe()
    inputs = observations()
    publish(storage.client("adapter"), inputs)
    [point] = storage.client("adapter").query(Query("gps_point")).items
    assert isinstance(point, SequentialRecord)
    # Offline synthetic map result, written by the actual adapter identity.
    geocode = make_sequential(
        "gps_geocode",
        {
            "gps_point_id": point.id,
            "status": "ok",
            "provider": "offline",
            "language": "en",
            "formatted_address": "Synthetic fixture address",
            "country": None,
            "province": None,
            "city": None,
            "district": None,
            "township": None,
            "street": None,
            "building_name": None,
            "building_type": None,
            "building_distance_m": None,
            "query_coordinate": {
                "latitude": point.payload["latitude"],
                "longitude": point.payload["longitude"],
                "crs": "WGS84",
            },
        },
        start=point.event_start,
        end=point.event_end,
        collection_channel_id=point.collection_channel_id,
        preprocessor_id="offline-fixture",
        preprocessor_version="1.0",
        display_text="Synthetic fixture address",
        dedup_key=f"{point.id}:geocode:offline",
    )
    storage.client("adapter").write([AppendRaw(geocode)], Context.system()).check()
    storage.run_until_idle()
    assert not storage.dead_letters
    assert len(rows(storage, "person")) == 2
    assert len(rows(storage, "place")) == 1
    assert len(rows(storage, "person_attribution")) == 2
    assert len(rows(storage, "place_attribution")) == 1
    event_count = len(storage.events)
    publish(storage.client("adapter"), inputs)
    assert len(storage.events) == event_count

    attrs = rows(storage, "person_attribution")
    original = attrs[0]
    target = next(a.payload["target_id"] for a in attrs if a.id != original.id)
    assert target != original.payload["target_id"]
    model = SyntheticModel()
    model.subject = original.payload["subject_id"]
    extraction = ExtractionService(storage.client("extraction"), model)
    extraction.subscribe()
    for instruction in ("owner", "fixed"):
        feedback(
            storage,
            "extraction",
            {
                "kind": "rule_create",
                "rule": {
                    "scope": "synthetic meeting",
                    "instruction": instruction,
                    "action": "reminder" if instruction == "owner" else None,
                },
            },
        )
        storage.run_until_idle()
        extraction.drain()
    feedback(
        storage,
        "extraction",
        {
            "kind": "extract",
            "interval": {
                "start": "2026-10-26T00:00:00Z",
                "end": "2026-10-27T00:00:00Z",
            },
        },
    )
    storage.run_until_idle()
    extraction.drain()
    storage.run_until_idle()
    assert all(r.payload["status"] == "succeeded" for r in extraction.runs())
    [activity] = rows(storage, "activity")
    before = {r.id: r for r in rows(storage, "artifact")}
    assert len(before) == 2
    [selection] = rows(storage, "rule_selection")
    assert set(selection.payload["rule_ids"]) == {r.payload["rule_id"] for r in before.values()}
    [old_suggestion] = rows(storage, "action_suggestion")

    calls_before = list(model.calls)
    root = feedback(
        storage,
        "attribution",
        {
            "kind": "correct_attribution",
            "subject_id": original.payload["subject_id"],
            "previous_target_id": original.payload["target_id"],
            "new_target_id": target,
            "expected_version": original.version,
        },
    )
    storage.run_until_idle()
    receipt = storage.client("api").get_system_record(feedback_result_id(root))
    assert receipt is not None and receipt.payload["status"] == "succeeded"
    corrected = storage.client("api").get(original.id)
    assert corrected is not None and corrected.payload["user_protected"] is True
    assert corrected.payload["target_id"] == target
    extraction.drain()
    storage.run_until_idle()
    assert not storage.dead_letters
    assert not any(isinstance(e, ReevaluationRequested) for e in storage.events)
    assert model.calls == calls_before
    assert rows(storage, "activity") == [activity]
    assert rows(storage, "rule_selection") == [selection]
    assert {r.id: r for r in rows(storage, "artifact")} == before
    assert rows(storage, "action_suggestion") == [old_suggestion]
    for ident in before:
        assert storage.client("extraction").dependencies_of(ident)
