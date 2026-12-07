"""Optional adapters -> authenticated intake -> unchanged generic extractor for a fourth source."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import httpx
import pytest
from ear_contracts import DataChanged
from ear_contracts.source_evidence import SOURCE_EVIDENCE
from ear_extraction.domain import Command, Interval, Rule
from ear_extraction.orchestration import COMPLETION_CONSUMER, CONSUMER, ExtractionService
from ear_extraction.persistence import records
from ear_extraction.segmentation import RAW_TYPES
from ear_storage import AuthOperator, StorageService, migrate
from ear_storage.core_deployment import bootstrap_core
from ear_storage.source_evidence import (
    BUILTIN_SOURCE_MODULES,
    SourceEvidencePolicy,
    bootstrap_source_evidence,
)
from ear_storage_client import AppendRaw, Context, Query
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.testing import make_raw, make_sequential, ts

from .test_http_postgres import live_server

BEGIN = "2026-01-05T09:00:00Z"
LATER = "2026-01-05T09:15:00Z"
END = "2026-01-05T10:00:00Z"
MAIL = "samplemail"


class SyntheticModel:
    def __init__(self):
        self.evidence = []

    def complete(self, call):
        assert "Context alone" in call.data["source_evidence_policy"]
        if call.purpose == "selection":
            return {"rule_ids": [r["id"] for r in call.data["rules"]]}
        rows = call.data["evidence"]
        assert rows and all(
            set(row) == {"id", "event_start", "event_end", "data_type", "kind", "text"}
            for row in rows
        )
        self.evidence = rows
        ids = [row["id"] for row in rows if row["kind"] == "text"]
        if call.purpose == "segmentation":
            return {
                "activities": [
                    {
                        "start": BEGIN,
                        "end": END,
                        "title_md": "Synthetic review",
                        "evidence_ids": ids,
                    }
                ]
            }
        assert call.purpose == "generation"
        return {
            "body_md": "Synthetic note",
            "evidence_ids": ids,
            "action": {"kind": "reminder", "title": "Review", "due_at": END},
        }


@pytest.mark.postgres
def test_fourth_source_joins_processing_and_channel_settings_stay_independent(
    pg_dsn, tmp_path, monkeypatch
):
    from ear_api.module_settings import ModuleSettingsChange, ModuleSettingsStore

    from tools.channel_evidence.config import PREFIX

    tool = Path(__file__).resolve().parents[4] / "tools" / "ear_channel.py"
    spec = spec_from_file_location("ear_channel_cli", tool)
    assert spec is not None and spec.loader is not None
    cli = module_from_spec(spec)
    spec.loader.exec_module(cli)

    migrate(pg_dsn)
    bootstrap_core(pg_dsn)
    bootstrap_source_evidence(pg_dsn, (MAIL,))
    operator = AuthOperator(pg_dsn)
    inputs = {name: operator.issue_principal(name) for name in (*BUILTIN_SOURCE_MODULES, MAIL)}
    policy = SourceEvidencePolicy(tuple((name, p.principal_id) for name, p in inputs.items()))
    extraction = operator.issue_principal(
        "extraction",
        read_types=set(RAW_TYPES)
        | {
            SOURCE_EVIDENCE,
            "voiceprint",
            "person",
            "place",
            "person_attribution",
            "place_attribution",
            "feedback",
            "activity",
            "rule",
            "rule_selection",
            "artifact",
            "action_suggestion",
            "extraction_run",
            "extraction_completion",
        },
        subscribe_types=["feedback", "artifact", "rule_selection"],
    )
    for name in (CONSUMER, COMPLETION_CONSUMER):
        operator.reserve_consumer_identity(name, extraction.principal_id)
    api = operator.issue_principal("api", read_types=["feedback"])

    settings_path = tmp_path / "settings" / "modules.json"
    settings_path.parent.mkdir(mode=0o700)
    assert cli.main(["register-settings", "--settings-file", str(settings_path)]) == 0
    settings = ModuleSettingsStore(settings_path)
    assert {row["module_id"] for row in settings.list_modules()} == set(BUILTIN_SOURCE_MODULES)
    # Separate permissions, files, and applied revisions for all three adapters.
    for name in BUILTIN_SOURCE_MODULES:
        monkeypatch.setenv(PREFIX[name] + "INTAKE_TOKEN", inputs[name].token)

    with (
        live_server(StorageService(pg_dsn, source_evidence_policy=policy)) as url,
        RemoteStorageClient(api.token, url) as api_client,
        RemoteStorageClient(extraction.token, url) as core,
    ):
        for name in BUILTIN_SOURCE_MODULES:
            old = settings.get(name)
            desired = old["stored"] | {
                "intake_url": url,
                "intake_token": "env:" + PREFIX[name] + "INTAKE_TOKEN",
                "checkpoint_dir": str(tmp_path / name),
                "enabled": name != "uploaded_recording",
            }
            settings.update(
                name, ModuleSettingsChange(expected_revision=old["revision"], values=desired)
            )
            path = tmp_path / f"{name}.ndjson"
            if name == "legacy_ear":
                row = make_sequential(
                    "transcript_segment",
                    {"text": "legacy", "source_system": "ear"},
                    start=BEGIN,
                    end=LATER,
                    collection_channel_id="synthetic-legacy",
                    preprocessor_id="recording",
                    preprocessor_version="0.1.0",
                )
            elif name == "uploaded_recording":
                row = make_sequential(
                    "transcript_segment",
                    {"text": "upload", "source_system": "ear-native"},
                    start=BEGIN,
                    end=LATER,
                    collection_channel_id="synthetic-upload",
                    preprocessor_id="recording",
                    preprocessor_version="0.1.0",
                )
            else:
                row = make_sequential(
                    "chat_message",
                    {
                        "text": "assistant context",
                        "source_system": "librechat",
                        "role": "assistant",
                        "conversation_id": "chat1",
                        "message_id": "message1",
                        "revision": 1,
                    },
                    start=LATER,
                    collection_channel_id="synthetic-chat",
                    preprocessor_id="librechat-chat",
                    preprocessor_version="0.1.0",
                )
            if name != "uploaded_recording":
                path.write_text(row.model_dump_json() + "\n")
            command = [
                "submit",
                name,
                "--from-file",
                str(path),
                "--settings-file",
                str(settings_path),
            ]
            assert cli.main(command) == 0
            assert settings.get(name)["effective_revision"] == 2
            if name == "uploaded_recording":
                assert not (tmp_path / name).exists()
                # Enabling only this lane must not revise/restart either other lane.
                edit = settings.get(name)
                settings.update(
                    name,
                    ModuleSettingsChange(
                        expected_revision=2, values=edit["stored"] | {"enabled": True}
                    ),
                )
                path.write_text(row.model_dump_json() + "\n")
                assert cli.main(command) == 0
        assert settings.get("uploaded_recording")["effective_revision"] == 3
        assert (
            settings.get("legacy_ear")["effective_revision"]
            == settings.get("librechat")["effective_revision"]
            == 2
        )
        assert len(core.query(Query(SOURCE_EVIDENCE)).items) == 3

        # A fourth source doesn't need a Storage or Extraction source-specific branch.
        mail_id: str | None = None
        with httpx.Client(base_url=url, trust_env=False) as http:
            for revision, value in ((2, "revised email"), (1, "old email")):
                response = http.post(
                    "/v1/source-evidence",
                    headers={"Authorization": "Bearer " + inputs[MAIL].token},
                    json={
                        "source_id": "syn-mail",
                        "revision": revision,
                        "text": value,
                        "kind": "text",
                        "event_start": BEGIN,
                        "event_end": BEGIN,
                    },
                )
                assert response.status_code == 201
                if revision == 2:
                    mail_id = response.json()["id"]

        assert mail_id is not None
        model = SyntheticModel()
        worker = ExtractionService(core, model, source_evidence=True)

        def execute(value):
            feedback = make_raw(
                "feedback",
                {"module": "extraction", "command": value.model_dump(mode="json")},
                start=END,
            )
            (event,) = (
                api_client.write([AppendRaw(feedback)], Context.feedback(feedback.id))
                .check()
                .events
            )
            assert isinstance(event, DataChanged)
            worker.handle_event(event)
            worker.drain()
            run = core.get_system_record(event.event_id)
            assert run is not None and run.payload["status"] == "succeeded", run
            assert not run.payload["model_calls"]  # no model input or output in run audit

        execute(
            Command(
                kind="rule_create",
                rule=Rule(scope="review", instruction="Summarize", action="reminder"),
            )
        )
        execute(Command(kind="extract", interval=Interval(start=ts(BEGIN), end=ts(END))))
        (activity,) = records(core, "activity")
        (artifact,) = records(core, "artifact")
        (suggestion,) = records(core, "action_suggestion")
        assert suggestion.payload["state"] == "pending"
        assert (
            mail_id
            in activity.payload["source_evidence_ids"]
            == artifact.payload["source_evidence_ids"]
        )
        assert mail_id in {entry.depends_on.id for entry in core.dependencies_of(activity.id)}
        assert {row["text"] for row in model.evidence} == {
            "legacy",
            "upload",
            "Assistant response (context only): assistant context",
            "revised email",
        }
        assert [
            row["kind"] for row in model.evidence if row["text"].endswith("assistant context")
        ] == ["context"]
