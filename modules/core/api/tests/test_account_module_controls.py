"""Opt-in production controls over independent synthetic Storage lanes."""

import io
import json
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from urllib.parse import urlencode

import httpx
import pytest
from ear_adapter.recording_intake import RecordingIntake
from ear_api.account_module_controls import AccountModuleControls, ModulePreference
from ear_api.managed_extensions import load_managed_catalog
from ear_api.module_manifests import ModuleManifest, discover_installed_modules
from ear_api.multiuser import MultiuserSettings, create_multiuser_app
from ear_api.upstream import GatewayError, Upstream
from ear_contracts import DEFAULT_REGISTRY, Source, new_id
from ear_contracts.optional_sources import chat_specs
from ear_contracts.sequential import NewSequentialRecord
from ear_storage_client import AppendRaw, Context, Create
from ear_storage_client.queries import Page
from fastapi.testclient import TestClient
from pydantic import ValidationError

from .conftest import ADMIN, STORAGE_USER
from .test_evidence import END, START, ScriptedReader, source_evidence_record
from .test_multiuser import KEY_A, KEY_B, ORIGIN, auth
from .test_production_multiuser import (
    BODY,
    GPS_A,
    GPS_B,
    LOCATION,
    OTHER_STORAGE,
    ProductionStorage,
    gps,
    production_config,
)
from .test_source_timeline import URL
from .test_source_timeline import legacy_record as record

CONTROLS = "/v1/settings/module-controls"
RECORDING = "recording_upload"
LEGACY_DEVICES = {"moss_device": "cuda", "ecapa_device": "cpu", "panns_device": "cpu"}
LEGACY_SETTINGS = LEGACY_DEVICES | {
    "resident": True,
    "split_threshold": 1.0,
    "auto_process": True,
    "dynamic_tokens": True,
    "tokens_per_second": 32,
    "max_new_tokens": 2048,
}
STAGE_SWITCHES = {
    "speech_enabled": True,
    "ambient_enabled": True,
    "speech_auto_process": True,
    "ambient_auto_process": True,
}
DEVICES = LEGACY_SETTINGS | STAGE_SWITCHES
MODEL = "/v1/settings/account-model"
VIEWS = "/v1/web-views"
UPLOAD = "/v1/recording-uploads"
BASE_A = "https://first.example.invalid/v1"
BASE_B = "https://second.example.invalid:8443/models/v1"
TOKEN_A = "synthetic-alpha-credential"
TOKEN_B = "synthetic-bravo-credential"


def private(root):
    root.mkdir(mode=0o700)
    return root


def mutator(key):
    return {**auth(key), "Origin": ORIGIN}


@pytest.fixture
def lane(tmp_path, monkeypatch):
    owner = ProductionStorage(STORAGE_USER, GPS_A, admin=True)
    other = ProductionStorage(OTHER_STORAGE, GPS_B)
    controls = private(tmp_path / "controls")
    profiles = {
        f"preview-{name}": private(tmp_path / f"profile-{name}") / "model.json"
        for name in ("a", "b")
    }
    url_a, url_b = "http://storage-a.invalid", "http://storage-b.invalid"
    with TestClient(owner.app, base_url=url_a) as a, TestClient(other.app, base_url=url_b) as b:
        config = production_config(url_a, url_b)
        config.update(
            account_module_settings_directory=controls,
            account_model_profile_files=profiles,
            approved_model_base_urls=[BASE_A, BASE_B],
        )
        for name, account, token in zip(
            ("a", "b"), config["accounts"], (GPS_A, GPS_B), strict=True
        ):
            gps(account, token)
            account.update(
                recording_intake_root=str(tmp_path / f"spool-{name}"),
                recording_intake_owner=account["bindings"][0]["subject"],
                chat_evidence_read=True,
                source_evidence_read=True,
            )

        def closed_wire(req: httpx.Request) -> httpx.Response:
            assert req.url.host in {"storage-a.invalid", "storage-b.invalid"}
            storage = a if req.url.host == "storage-a.invalid" else b
            reply = storage.request(
                req.method, str(req.url), headers=req.headers, content=req.content
            )
            return httpx.Response(reply.status_code, headers=reply.headers, content=reply.content)

        def upstream(settings):
            # The dispatched lane still uses the real Storage HTTP codec and
            # credential checks; domain resolution and sockets are not used.
            return Upstream(settings, transport=httpx.MockTransport(closed_wire))

        monkeypatch.setattr("ear_api.app.Upstream", upstream)
        with TestClient(
            create_multiuser_app(MultiuserSettings.model_validate(config)), base_url=ORIGIN
        ) as web:
            yield web, owner, other, controls, profiles


def rows(web, key):
    response = web.get(CONTROLS, headers=auth(key))
    assert response.status_code == 200, response.text
    return response.json()["scope"], {row["id"]: row for row in response.json()["modules"]}


def control(web, key, module, enabled, expected=1, **extra):
    return web.put(
        CONTROLS + "/" + module,
        headers=mutator(key),
        json={"enabled": enabled, "expected_revision": expected, **extra},
    )


def views(web, key=None):
    response = web.get(VIEWS, headers=auth(key) if key else {})
    assert response.status_code == 200, response.text
    return {row["id"] for row in response.json()["modules"]}


def test_activity_tool_inherits_app_switch_and_invalidates_old_generations(tmp_path):
    root = tmp_path / "controls"
    root.mkdir(mode=0o700)
    catalog = load_managed_catalog(None, (), workers=("activity",))
    controls = AccountModuleControls(
        root, "owner", {key: catalog[key] for key in ("activity", "activity_notes")}
    )

    def update(module, enabled):
        current = controls.snapshot().saved(module)
        return controls.update(
            module,
            ModulePreference(enabled=enabled, expected_revision=current.revision),
            operator=False,
        )

    assert not controls.snapshot().enabled("activity")
    with pytest.raises(GatewayError, match="module_switch_inherited"):
        update("activity", True)

    enabled = update("activity_notes", True)
    saved = enabled.saved("activity")
    assert enabled.enabled("activity") and saved.enabled
    assert controls.row("activity", enabled)["switch_owner"] == "activity_notes"
    assert not update("activity_notes", False).enabled("activity")
    reenabled = update("activity_notes", True)
    assert reenabled.enabled("activity")
    assert reenabled.saved("activity").revision > saved.revision

    system = controls.snapshot(operator=True)
    controls.update(
        "activity_notes",
        ModulePreference(enabled=False, expected_revision=system.saved("activity_notes").revision),
        operator=True,
    )
    blocked = controls.snapshot()
    assert blocked.saved("activity").enabled
    assert not blocked.enabled("activity_notes")
    assert not blocked.enabled("activity")


def test_distinct_scope_global_ceiling_and_revocation(lane):
    web, owner, other, controls, _ = lane
    assert web.get(CONTROLS).status_code == 401
    assert web.get(CONTROLS, headers=auth("q" * 43)).status_code == 401
    assert all(not views(web, key) for key in (None, KEY_A, KEY_B, ADMIN))
    assert not list(controls.iterdir())
    scope, user = rows(web, KEY_A)
    assert scope == "account"
    categories = {row["category"] for row in user.values()}
    assert categories == {"preprocessing", "application"}
    assert "raw_materials" not in user  # This lane has no device receipt service.
    assert all(not row["enabled"] and not row["effective_enabled"] for row in user.values())
    assert user["recording_upload"]["readiness"] == "runtime_not_ready"
    assert set(user).isdisjoint({"legacy_ear", "collect_librechat", "librechat"})
    assert user["location_upload"]["ready"] is True
    assert user["activity_notes"]["ready"] is True
    assert web.get("/v1/session", headers=auth(KEY_A)).json()["account_module_controls"]
    assert not web.get("/v1/session", headers=auth(ADMIN)).json().get("recording_upload")
    for key in (KEY_A, KEY_B, ADMIN):
        h = auth(key)
        response = web.get("/v1/settings/navigation", headers=h)
        assert response.status_code == 200
        assert {"collection-modules", "application-modules", "preprocessing-modules"} <= {
            item["id"] for group in response.json()["groups"] for item in group["items"]
        }
    scope, shared = rows(web, ADMIN)
    assert scope == "global"
    assert all(row["ready"] is None and row["effective_enabled"] is None for row in shared.values())
    assert all(row["enabled"] and row["revision"] == 1 for row in shared.values())
    assert control(web, KEY_A, "activity_notes", True).json()["effective_enabled"] is True
    assert views(web, KEY_A) == {"activity_notes"}
    assert views(web, KEY_B) == set()
    assert rows(web, ADMIN)[1] == shared  # Account writes never change the global snapshot.
    assert control(web, KEY_B, "activity_notes", True).status_code == 200
    result = control(web, ADMIN, "activity_notes", False)
    assert result.status_code == 200 and result.json()["scope"] == "global"
    assert views(web, KEY_A) == views(web, KEY_B) == set()
    for key in (KEY_A, KEY_B):
        result = web.get(CONTROLS + "/activity_notes", headers=auth(key)).json()
        assert result["enabled"] is True and result["effective_enabled"] is False
        assert result["revision"] == 2
    assert control(web, ADMIN, "activity_notes", True, 2).status_code == 200
    assert views(web, KEY_A) == views(web, KEY_B) == {"activity_notes"}
    assert control(web, KEY_A, "activity_notes", False, 1).status_code == 409
    assert control(web, KEY_A, "activity_notes", True, 2).json()["revision"] == 2
    for forbidden in ("extraction", "core", "unknown", "recording_demo"):
        assert control(web, KEY_A, forbidden, False).status_code == 404
    assert web.get(CONTROLS + "?subject=preview-b", headers=auth(KEY_A)).status_code == 422
    assert (
        web.put(
            CONTROLS + "/activity_notes",
            headers=mutator(KEY_A),
            json={"enabled": False, "expected_revision": 2, "subject": "preview-b"},
        ).status_code
        == 422
    )
    assert (
        web.put(
            CONTROLS + "/activity_notes",
            headers=auth(KEY_A),
            json={
                "enabled": False,
                "expected_revision": 2,
            },
        ).status_code
        == 403
    )
    assert web.get("/v1/timeline", headers=auth(KEY_A)).status_code == 200
    owner.upstream_admin = False
    assert web.get(CONTROLS, headers=auth(ADMIN)).status_code == 403
    assert control(web, ADMIN, "activity_notes", False, 3).status_code == 403
    owner.revoked.add(STORAGE_USER)
    assert web.get(CONTROLS, headers=auth(KEY_A)).status_code == 401
    assert control(web, KEY_A, "activity_notes", False, 2).status_code == 401
    assert web.get(CONTROLS, headers=auth(KEY_B)).status_code == 200
    assert {token for _, _, token in other.requests} == {OTHER_STORAGE}


def test_application_reads_follow_lane_policy_without_masking_core_records(lane, monkeypatch):
    web, owner, other, _, _ = lane
    timeline = "/v1/timeline?limit=1"
    sources = URL + "&kind=audio_ref&limit=1"
    not_found = {"code": "not_found"}
    data = {}

    def shared_coverage(upstream, binding, days, *, include_chat, shift):
        assert not include_chat and shift is None
        assert days == [{"start": START, "end": END}]
        assert (binding.subject, upstream.settings.storage_url) in {
            ("preview-a", "http://storage-a.invalid"),
            ("preview-b", "http://storage-b.invalid"),
        }
        with upstream.client(binding):
            bits = "1" + "0" * 287 if binding.subject == "preview-a" else "0" * 287 + "1"
            return {
                "slot_seconds": 300,
                "timeline": {"state": "ready", "days": [bits]},
                "activity": {"state": "ready", "days": ["0" * 288]},
            }

    monkeypatch.setattr(Upstream, "week_coverage", shared_coverage)
    for key, storage, marker in ((KEY_A, owner, "alpha"), (KEY_B, other, "bravo")):
        activity_ids = new_id(), new_id()
        storage.seed(activity_ids, marker)
        artifact_id = new_id()
        date = datetime(2026, 1, 1, tzinfo=UTC)
        storage.storage.client("extraction").write(
            [
                Create(
                    "artifact",
                    artifact_id,
                    {"activity_id": activity_ids[0], "body_md": f"note-{marker}"},
                    event_start=date,
                    event_end=date + timedelta(hours=1),
                )
            ],
            Context.system(),
        ).check()
        audio = [
            record("audio_ref", "synthetic", file_ref=f"synthetic-{marker}-{i}") for i in range(2)
        ]
        storage.storage.client("adapter").write(
            [
                AppendRaw(NewSequentialRecord(**row.model_dump(exclude={"version", "ingested_at"})))
                for row in audio
            ],
            Context.system(),
        ).check()
        data[key] = activity_ids, artifact_id, {row.id for row in audio}, marker

    for path in (timeline, sources):
        assert web.get(path).status_code == 401
        assert web.get(path, headers=auth(ADMIN)).status_code == 403
        for key in (KEY_A, KEY_B):
            reply = web.get(path, headers=auth(key))
            assert reply.status_code == 404 and reply.json() == not_found
            assert reply.headers["cache-control"] == "no-store"
    assert not owner.requests and not other.requests  # No projections were started.

    assert control(web, KEY_A, "activity_notes", True).status_code == 200
    assert control(web, KEY_B, "sequential_records", True).status_code == 200
    assert views(web, KEY_A) == {"activity_notes"}
    assert views(web, KEY_B) == {"sequential_records"}
    assert web.get(timeline, headers=auth(KEY_B)).status_code == 404
    assert web.get(sources, headers=auth(KEY_A)).status_code == 404
    a_page = web.get(timeline, headers=auth(KEY_A))
    b_page = web.get(sources, headers=auth(KEY_B))
    assert a_page.status_code == b_page.status_code == 200
    assert a_page.json()["items"][0]["id"] in data[KEY_A][0]
    assert b_page.json()["items"][0]["id"] in data[KEY_B][2]
    # Stock query surfaces don't start recording or extraction. These fixtures have
    # only the current reader enabled and no model route/provider to contact.
    assert not rows(web, KEY_A)[1]["recording_upload"]["effective_enabled"]
    assert not rows(web, KEY_B)[1]["recording_upload"]["effective_enabled"]
    note_page = web.get("/v1/apps/activity_notes/records/artifact", headers=auth(KEY_A))
    assert note_page.status_code == 200
    assert [r["payload"]["body_md"] for r in note_page.json()["items"]] == ["note-alpha"]
    path = f"/v1/apps/activity_notes/records/activity/{data[KEY_A][0][0]}?version=1"
    assert web.get(path, headers=auth(KEY_A)).json()["payload"]["title_md"] == "alpha-0"
    assert web.get(path, headers=auth(KEY_B)).status_code == 404
    canonical_stream = sources.replace("/v1/", "/v1/apps/sequential_records/", 1)
    observed = web.get(canonical_stream, headers=auth(KEY_B)).json()
    assert observed["items"] == b_page.json()["items"]
    assert web.get(canonical_stream, headers=auth(KEY_A)).status_code == 404
    cursors = a_page.json()["next_cursor"], b_page.json()["next_cursor"]
    assert all(cursors)
    continuations = {
        key: path + "&" + urlencode({"cursor": cursor})
        for key, path, cursor in ((KEY_A, timeline, cursors[0]), (KEY_B, sources, cursors[1]))
    }
    for key, path in continuations.items():
        assert web.get(path, headers=auth(key)).status_code == 200

    # A personal switch and a global ceiling both stop subsequent pages using
    # already-issued cursors; neither needs to change Storage's authorization.
    assert control(web, KEY_A, "activity_notes", False, 2).status_code == 200
    assert control(web, ADMIN, "sequential_records", False).status_code == 200
    before = owner.requests.copy(), other.requests.copy()
    for key, path in continuations.items():
        reply = web.get(path, headers=auth(key))
        assert reply.status_code == 404 and reply.json() == not_found
    assert (owner.requests, other.requests) == before

    for key, (activity_ids, artifact_id, audio_ids, marker) in data.items():
        h = auth(key)
        assert views(web, key) == set()
        listing = web.get("/v1/records/activity", headers=h)
        assert {row["id"] for row in listing.json()["items"]} == set(activity_ids)
        detail = f"/v1/records/activity/{activity_ids[0]}"
        assert web.get(detail + "?version=1", headers=h).status_code == 200
        history = web.get(detail + "/history", headers=h)
        assert [row["payload"]["title_md"] for row in history.json()["items"]] == [f"{marker}-0"]
        artifact = web.get(f"/v1/records/artifact/{artifact_id}", headers=h)
        assert artifact.json()["payload"]["body_md"] == f"note-{marker}"
        audio = web.get("/v1/records/audio_ref", headers=h)
        assert {row["id"] for row in audio.json()["items"]} == audio_ids
        intervals = web.get(
            URL.replace("/v1/source-timeline", "/v1/recording-intervals"), headers=h
        )
        assert intervals.status_code == 200 and len(intervals.json()["items"]) == 2
        coverage = web.get("/v1/week-coverage", params={"days": f"{START}/{END}"}, headers=h)
        assert coverage.status_code == 200
        bits = coverage.json()["timeline"]["days"][0]
        assert bits.index("1") == (0 if key == KEY_A else 287)
    assert web.get(f"/v1/records/artifact/{data[KEY_A][1]}", headers=auth(KEY_B)).status_code == 404

    assert control(web, ADMIN, "sequential_records", True, 2).status_code == 200
    assert web.get(sources, headers=auth(KEY_B)).status_code == 200
    other.revoked.add(OTHER_STORAGE)
    assert web.get(sources, headers=auth(KEY_B)).status_code == 401


def test_compare_and_swap_serializes_and_write_failure_preserves_previous(lane, monkeypatch):
    web, _, _, controls, _ = lane
    barrier = Barrier(2)

    def request(_):
        barrier.wait(timeout=5)
        return control(web, KEY_A, "recording_upload", True)

    with ThreadPoolExecutor(max_workers=2) as executor:
        replies = list(executor.map(request, (0, 1)))
    assert sorted(reply.status_code for reply in replies) == [200, 409]
    assert [r.json()["code"] for r in replies if r.status_code == 409] == [
        "module_revision_conflict"
    ]
    file = controls / "account-preview-a.json"
    assert file.stat().st_mode & 0o777 == 0o600
    snapshot = file.read_bytes()
    assert json.loads(snapshot)["modules"]["recording_upload"] == {"enabled": True, "revision": 2}
    assert [p.name for p in controls.iterdir()] == [file.name]

    def failed_replace(*_args, **_kwargs):
        raise OSError("synthetic disk failure")

    with monkeypatch.context() as patch:
        patch.setattr("ear_api.private_settings.os.replace", failed_replace)
        reply = control(web, KEY_A, "recording_upload", False, 2)
    assert reply.status_code == 503 and reply.json() == {"code": "module_settings_unavailable"}
    assert file.read_bytes() == snapshot
    assert list(controls.iterdir()) == [file]
    file.chmod(0o644)
    assert web.get(CONTROLS, headers=auth(KEY_A)).status_code == 503
    assert web.get(CONTROLS, headers=auth(KEY_B)).status_code == 200
    assert web.get(CONTROLS, headers=auth(ADMIN)).status_code == 200  # No private lane read.


def test_disabled_recording_and_gps_reject_real_posts_but_keep_receipts(lane, tmp_path):
    web, owner, other, _, _ = lane
    wav = io.BytesIO()
    with wave.open(wav, "wb") as writer:
        writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        writer.writeframes(b"\0" * 8000)
    headers = {
        "Content-Type": "audio/wav",
        "X-Recording-Started-At": "2026-01-01T00:00:00Z",
    }

    def upload(key):
        return web.post(UPLOAD, headers={**mutator(key), **headers}, content=wav.getvalue())

    def gps_upload(key, suffix=""):
        return web.post(
            LOCATION + suffix,
            headers={**mutator(key), "X-Location-Upload-Confirm": "true"},
            json=BODY,
        )

    for key in (KEY_A, KEY_B):
        assert upload(key).json() == {"code": "recording_upload_disabled"}
        assert gps_upload(key).json() == {"code": "location_upload_disabled"}
        assert gps_upload(key, "/preview").json() == {"code": "location_upload_disabled"}
    assert not owner.requests and not other.requests
    # RecordingIntake initializes the configured spool at construction, but
    # disabled uploads must leave both queues and GPS storage untouched.
    assert not RecordingIntake(tmp_path / "spool-a").recent_receipts()
    assert not RecordingIntake(tmp_path / "spool-b").recent_receipts()
    assert not owner.location and not other.location
    # The settings surface reflects a real readiness lease without confusing
    # it with policy (or signalling that it started the worker).
    intake = RecordingIntake(tmp_path / "spool-a")
    intake.arm_new_uploads()
    with intake.worker() as worker, worker.advertise_ready():
        item = web.get(CONTROLS + "/recording_upload", headers=auth(KEY_A)).json()
        assert item["ready"] is True and item["readiness"] == "module_ready"
        assert item["enabled"] is False and item["effective_enabled"] is False
        assert upload(KEY_A).status_code == 503
    toggle = control(web, KEY_A, "recording_upload", True).json()
    assert toggle["effective_enabled"] and not toggle["ready"]
    assert control(web, KEY_A, "location_upload", True).status_code == 200
    assert views(web, KEY_A) == {"recording_upload", "location_upload"}
    result = upload(KEY_A)
    assert result.status_code == 202, result.text
    receipt = f"{UPLOAD}/{result.json()['id']}"
    result = gps_upload(KEY_A)
    assert result.status_code == 202, result.text
    gps_detail = f"{LOCATION}/{result.json()['id']}"
    assert not web.get(UPLOAD, headers=auth(KEY_A)).json()["processing"]
    assert (
        control(web, ADMIN, RECORDING, False, values=DEVICES | {"moss_device": "cpu"}).status_code
        == 200
    )
    assert control(web, KEY_A, "location_upload", False, 2).status_code == 200
    assert upload(KEY_A).status_code == 503 and gps_upload(KEY_A).status_code == 503
    assert upload(KEY_B).status_code == 503 and gps_upload(KEY_B).status_code == 503
    assert views(web, KEY_A) == set()
    assert web.get(receipt, headers=auth(KEY_A)).json()["state"] == "queued"
    assert web.get(gps_detail, headers=auth(KEY_A)).status_code == 200
    assert web.get(gps_detail, headers=auth(KEY_B)).status_code == 404


def test_chat_gate_covers_both_read_paths_without_starting_runtime(lane):
    web, owner, other, root, _ = lane
    row = record("chat_message", "librechat", source_system="librechat", text="synthetic-message")
    evidence = source_evidence_record(
        source_id="synth",
        revision=1,
        kind="text",
        text="synthetic-channel-evidence",
    ).model_copy(update={"source": Source(device="synthetic", channel="librechat", user="default")})
    owner.client = ScriptedReader(lambda _: Page((row,), None))
    owner.client.registry = DEFAULT_REGISTRY.extend_core(*chat_specs())
    owner.client.records.update({entry.id: entry for entry in (row, evidence)})
    timeline = URL + "&kind=chat_message&source=librechat"
    direct = f"/v1/source-evidence/{row.id}"
    generic = f"/v1/source-evidence/{evidence.id}"
    for key in (KEY_A, KEY_B):
        for path in (timeline, direct, generic):
            assert web.get(path, headers=auth(key)).status_code == 404
    # ID-based generic evidence must classify the stored channel first when
    # generic source-evidence itself was enabled. Chat timeline never queries.
    assert owner.client.gets == [row.id, evidence.id] and not owner.client.queries
    assert sum(path == "v1/read" for _, path, _ in other.requests) == 2
    for module in ("librechat", "collect_librechat", "legacy_ear"):
        assert control(web, KEY_A, module, True).status_code == 404
        assert control(web, ADMIN, module, True).status_code == 404

    # An upgraded account may retain its previously authorized historical reads.
    def old_policy(filename, enabled):
        saved = root / filename
        saved.write_text(
            json.dumps(
                {
                    "version": 1,
                    "modules": {
                        "librechat": {"enabled": enabled, "revision": 2},
                    },
                }
            )
        )
        saved.chmod(0o600)

    old_policy("account-preview-a.json", True)
    assert web.get("/v1/session", headers=auth(KEY_A)).json()["chat_evidence_read"]
    assert web.get(timeline, headers=auth(KEY_A)).status_code == 404
    assert not owner.client.queries
    assert control(web, KEY_B, "sequential_records", True).status_code == 200
    assert web.get(timeline, headers=auth(KEY_B)).status_code == 404  # LibreChat still off.
    for path in (direct, generic):
        assert web.get(path, headers=auth(KEY_A)).status_code == 200
        assert web.get(path, headers=auth(KEY_B)).status_code == 404
    assert control(web, KEY_A, "sequential_records", True).status_code == 200
    assert web.get(timeline, headers=auth(KEY_A)).status_code == 200
    old_policy("global.json", False)
    for path in (timeline, direct, generic):
        assert web.get(path, headers=auth(KEY_A)).status_code == 404
    assert web.get("/v1/records/chat_message", headers=auth(KEY_A)).status_code == 404


def test_personal_profile_exact_allowlist_secret_write_only_and_scope(lane, monkeypatch):
    import socket

    web, owner, other, _, profiles = lane

    def no_dns(*_args, **_kwargs):
        pytest.fail("personal settings must not resolve or contact a model provider")

    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    assert web.get(MODEL).status_code == 401
    assert web.get(MODEL, headers=auth(ADMIN)).status_code == 403
    assert web.get(MODEL + "?account=preview-b", headers=auth(KEY_A)).status_code == 422
    initial = {
        "revision": 1,
        "base_url": None,
        "model": None,
        "configured": False,
        "has_api_key": False,
        "approved_base_urls": [BASE_A, BASE_B],
    }
    assert web.get(MODEL, headers=auth(KEY_A)).json() == initial
    assert web.get(MODEL, headers=auth(KEY_B)).json() == initial
    assert web.get("/v1/session", headers=auth(KEY_A)).json()["account_model_settings"]
    assert not web.get("/v1/session", headers=auth(ADMIN)).json().get("account_model_settings")
    update = {"base_url": BASE_A, "model": "synthetic/a", "expected_revision": 1}

    def send(key: str = KEY_A, /, **overrides: object):
        return web.put(MODEL, headers=mutator(key), json=update | overrides)

    reply = send()
    assert reply.status_code == 422 and reply.json() == {"code": "account_model_key_required"}
    assert send(ADMIN, api_key=TOKEN_A).status_code == 403
    assert (
        web.put(MODEL, headers=auth(KEY_A), json=update | {"api_key": TOKEN_A}).status_code == 403
    )
    for base in (
        BASE_A + "/",
        BASE_A + "/other",
        "http://first.example.invalid/v1",
        "https://first.example.invalid:443/v1",
        "https://127.0.0.1/v1",
        "https://first.example.invalid.evil.invalid/v1",
        BASE_A + "?query=1",
    ):
        reply = send(base_url=base, api_key=TOKEN_A)
        assert reply.status_code == 422 and TOKEN_A not in reply.text
    for invalid in (
        {"api_key": None},
        {"api_key": "bad token"},
        {"api_key": ""},
        {"api_key": TOKEN_A, "model": "x/" + TOKEN_A},
        {"api_key": TOKEN_A, "account": "preview-b"},
        {"api_key": TOKEN_A, "expected_revision": True},
    ):
        reply = send(**invalid)
        assert reply.status_code == 422 and TOKEN_A not in reply.text
    duplicate = web.put(
        MODEL,
        headers={**mutator(KEY_A), "Content-Type": "application/json"},
        content=json.dumps(update | {"api_key": TOKEN_A})[:-1] + ',"api_key":"other"}',
    )
    assert duplicate.status_code == 422 and TOKEN_A not in duplicate.text
    assert not any(p.exists() for p in profiles.values())
    stored = send(api_key=TOKEN_A)
    assert stored.status_code == 200, stored.text
    assert TOKEN_A not in stored.text and stored.json() == initial | {
        "revision": 2,
        "base_url": BASE_A,
        "model": "synthetic/a",
        "configured": True,
        "has_api_key": True,
    }
    assert stored.headers["cache-control"] == "no-store"
    assert send(api_key=TOKEN_B).json() == {"code": "account_model_conflict"}
    assert web.get(MODEL, headers=auth(KEY_A)).json() == stored.json()
    assert web.get(MODEL, headers=auth(KEY_B)).json() == initial
    assert send(expected_revision=2, base_url=BASE_B).json() == {
        "code": "account_model_key_required"
    }
    assert send(expected_revision=2, model="synthetic/changed").status_code == 200
    assert send(expected_revision=3, api_key=TOKEN_B, model="x/" + TOKEN_A).status_code == 422
    a = profiles["preview-a"]
    assert a.stat().st_mode & 0o777 == 0o600
    assert json.loads(a.read_bytes()) == {
        "revision": 3,
        "base_url": BASE_A,
        "model": "synthetic/changed",
        "api_key": TOKEN_A,
    }
    assert send(KEY_B, base_url=BASE_B, model="synthetic/b", api_key=TOKEN_B).status_code == 200
    assert TOKEN_B not in web.get(MODEL, headers=auth(KEY_B)).text
    assert "synthetic/changed" not in web.get(MODEL, headers=auth(KEY_B)).text
    owner.revoked.add(STORAGE_USER)
    assert web.get(MODEL, headers=auth(KEY_A)).status_code == 401
    assert send(expected_revision=3, api_key=TOKEN_B).status_code == 401
    assert {token for _, _, token in other.requests} == {OTHER_STORAGE}


def test_private_profile_rejects_unsafe_files_and_preserves_previous_on_replace_failure(
    lane, monkeypatch
):
    web, _, _, _, profiles = lane
    update = {
        "base_url": BASE_A,
        "model": "synthetic/a",
        "api_key": TOKEN_A,
        "expected_revision": 1,
    }
    h = mutator(KEY_A)
    assert web.put(MODEL, headers=h, json=update).status_code == 200
    path = profiles["preview-a"]
    saved = path.read_bytes()

    def failure(*_args, **_kwargs):
        raise OSError("synthetic IO failure")

    with monkeypatch.context() as patch:
        patch.setattr("ear_api.private_settings.os.replace", failure)
        reply = web.put(
            MODEL, headers=h, json=update | {"expected_revision": 2, "api_key": TOKEN_B}
        )
        assert reply.status_code == 503 and reply.json() == {"code": "account_model_unavailable"}
    assert list(path.parent.iterdir()) == [path] and path.read_bytes() == saved
    backup = path.with_name("alternate.json")
    path.rename(backup)
    path.symlink_to(backup)
    assert web.get(MODEL, headers=h).status_code == 503
    path.unlink()
    path.hardlink_to(backup)
    assert web.get(MODEL, headers=h).status_code == 503
    assert web.get(MODEL, headers=auth(KEY_B)).status_code == 200
    assert web.get(MODEL, headers=auth(ADMIN)).status_code == 403
    assert backup.read_bytes() == saved


@pytest.mark.parametrize(
    "case",
    [
        "preview",
        "unprotected",
        "missing",
        "linked",
        "spool",
        "static",
        "shared-profile-parent",
        "profile-for-admin",
        "missing-allowlist",
        "unsafe-allowlist",
        "profile-overlaps-settings",
    ],
)
def test_production_opt_ins_reject_unsafe_config(tmp_path, case):
    cfg = production_config()
    root = private(tmp_path / "controls")
    cfg["account_module_settings_directory"] = root
    if case == "preview":
        cfg["mode"] = "preview"
    elif case == "unprotected":
        root.chmod(0o755)
    elif case == "missing":
        root.rmdir()
    elif case == "linked":
        cfg["account_module_settings_directory"] = tmp_path / "alias"
        (tmp_path / "alias").symlink_to(root)
    elif case == "spool":
        cfg["accounts"][0].update(
            recording_intake_root=root / "queue", recording_intake_owner="preview-a"
        )
    elif case == "static":
        for account in cfg["accounts"]:
            account["static_dir"] = root
    else:
        parent = private(tmp_path / "account-a")
        files = {"preview-a": parent / "profile.json"}
        cfg.update(account_model_profile_files=files, approved_model_base_urls=[BASE_A])
        if case == "shared-profile-parent":
            files["preview-b"] = parent / "profile-b.json"
        elif case == "profile-for-admin":
            files["operator"] = parent / "profile.json"
        elif case == "missing-allowlist":
            del cfg["approved_model_base_urls"]
        elif case == "unsafe-allowlist":
            cfg["approved_model_base_urls"] = ["https://127.0.0.1/v1"]
        elif case == "profile-overlaps-settings":
            files["preview-a"] = root / "profile.json"
    with pytest.raises(ValidationError):
        MultiuserSettings.model_validate(cfg)


@pytest.fixture
def typed_lane(monkeypatch, request):
    catalog = dict(discover_installed_modules())
    item = catalog[RECORDING]
    synthetic = {"scope": "account", "label": "Synthetic option", "description": "Test only"}
    data = item.manifest.model_dump()
    data["settings"]["fields"].update(
        sample_count=synthetic | {"type": "integer", "default": 2, "min": 1, "max": 5},
        short_labels=synthetic | {"type": "boolean", "default": False},
    )
    manifest = ModuleManifest.model_validate(data)
    catalog[RECORDING] = replace(item, manifest=manifest)
    monkeypatch.setattr(
        "ear_api.managed_extensions.discover_installed_modules", lambda **_: catalog
    )
    return request.getfixturevalue("lane"), catalog


def test_recording_stock_fields_are_admin_only_and_not_reported_applied(lane):
    web, _, _, controls, _ = lane
    url = f"{CONTROLS}/{RECORDING}"
    admin_row = rows(web, ADMIN)[1][RECORDING]
    assert admin_row["has_fields"] and not {"fields", "values"} & admin_row.keys()
    assert not rows(web, KEY_A)[1][RECORDING]["has_fields"]
    detail = web.get(url, headers=auth(ADMIN)).json()
    assert detail["values"] == DEVICES
    assert all(
        field["choices"] == (["cpu", "cuda", "npu"] if key == "moss_device" else ["cpu", "cuda"])
        and field["apply"] == "restart"
        for key, field in detail["fields"].items()
        if key in LEGACY_DEVICES
    )
    for key in STAGE_SWITCHES:
        switch = detail["fields"][key]
        assert (switch["type"], switch["apply"]) == ("boolean", "live")
        assert switch["default"] is True
    assert detail["fields"]["resident"]["type"] == "boolean"
    assert detail["fields"]["dynamic_tokens"]["type"] == "boolean"
    for name, low, high in (("tokens_per_second", 8, 128), ("max_new_tokens", 128, 2048)):
        field = detail["fields"][name]
        assert (field["type"], field["min"], field["max"]) == ("integer", low, high)
    threshold = detail["fields"]["split_threshold"]
    assert (threshold["type"], threshold["min"], threshold["max"]) == ("number", 1, 30)
    assert control(web, ADMIN, RECORDING, True, values=DEVICES).json() == detail
    assert not list(controls.iterdir())  # Defaults are not materialized by a no-op.
    values = DEVICES | {"moss_device": "cpu"}
    reply = control(web, ADMIN, RECORDING, False, values=values)
    assert reply.status_code == 200, reply.text
    assert reply.json() == detail | {"values": values, "revision": 2, "enabled": False}
    assert reply.json()["apply_status"] == "scheduled_placement"
    assert reply.json()["restart_required"] is True
    assert reply.json()["effective_revision"] is None
    for key in (KEY_A, KEY_B):
        personal = web.get(url, headers=auth(key)).json()
        assert personal["fields"] == personal["values"] == {}
        assert personal["apply_status"] == "not_applicable"
        assert personal["restart_required"] is False and not personal["effective_enabled"]


def test_only_admin_can_select_npu_for_moss(lane):
    web, _, _, _, _ = lane
    for key in ("ecapa_device", "panns_device"):
        assert (
            control(web, ADMIN, RECORDING, True, values=DEVICES | {key: "npu"}).status_code == 422
        )
    selected = DEVICES | {"moss_device": "npu"}
    result = control(web, ADMIN, RECORDING, True, values=selected)
    assert result.status_code == 200 and result.json()["values"] == selected
    for token in (KEY_A, KEY_B):
        row = web.get(f"{CONTROLS}/{RECORDING}", headers=auth(token)).json()
        assert row["fields"] == row["values"] == {}


def test_recording_old_device_preferences_pick_up_processing_defaults(lane):
    web, _, _, controls, _ = lane
    old = LEGACY_DEVICES | {"moss_device": "cpu"}
    entry = {"enabled": True, "revision": 7, "values": old}
    path = controls / "global.json"
    path.touch(mode=0o600)
    path.write_text(json.dumps({"version": 1, "modules": {RECORDING: entry}}))
    detail = web.get(f"{CONTROLS}/{RECORDING}", headers=auth(ADMIN)).json()
    assert detail["values"] == DEVICES | old and detail["revision"] == 7
    assert json.loads(path.read_text())["modules"][RECORDING] == entry
    for invalid in (
        {"resident": 1},
        {"split_threshold": True},
        {"split_threshold": 30.01},
        {"auto_process": 0},
        *({key: 0} for key in STAGE_SWITCHES),
        {"dynamic_tokens": 0},
        {"tokens_per_second": 7},
        {"tokens_per_second": 129},
        {"tokens_per_second": 32.5},
        {"max_new_tokens": 127},
        {"max_new_tokens": 2049},
        {"max_new_tokens": True},
    ):
        reply = control(web, ADMIN, RECORDING, True, 7, values=detail["values"] | invalid)
        assert reply.status_code == 422
    values = detail["values"] | {
        "resident": False,
        "split_threshold": 1.5,
        "dynamic_tokens": False,
        "tokens_per_second": 128,
        "max_new_tokens": 128,
    }
    assert control(web, ADMIN, RECORDING, True, 7, values=values).json()["revision"] == 8
    assert control(web, KEY_A, RECORDING, True).status_code == 200
    binding = AccountModuleControls(controls, "preview-a", discover_installed_modules())
    task = binding.bind_for_task(RECORDING)()
    assert task is not None and task.global_settings.values == values


def test_recording_stage_defaults_preserve_old_global_pause_and_revision(lane):
    web, _, _, controls, _ = lane
    old = LEGACY_SETTINGS | {"auto_process": False, "tokens_per_second": 48}
    entry = {"enabled": True, "revision": 7, "values": old}
    path = controls / "global.json"
    path.touch(mode=0o600)
    raw = json.dumps({"version": 1, "modules": {RECORDING: entry}})
    path.write_text(raw)
    assert control(web, KEY_A, RECORDING, True).status_code == 200
    binding = AccountModuleControls(controls, "preview-a", discover_installed_modules())
    task = binding.bind_for_task(RECORDING)()
    assert task is not None and task.global_settings.revision == 7
    assert task.global_settings.values == old | STAGE_SWITCHES
    detail = web.get(f"{CONTROLS}/{RECORDING}", headers=auth(ADMIN)).json()
    assert detail["values"] == task.global_settings.values and detail["revision"] == 7
    # Defaults are resolved, not written during a read or an unchanged settings save.
    assert control(web, ADMIN, RECORDING, True, 7, values=detail["values"]).json() == detail
    assert path.read_text() == raw
    changed = detail["values"] | {"speech_auto_process": False, "ambient_enabled": False}
    assert control(web, ADMIN, RECORDING, True, 7, values=changed).json()["revision"] == 8
    updated = binding.bind_for_task(RECORDING)()
    assert updated is not None and updated.global_settings.values == changed
    assert task.global_settings.values == old | STAGE_SWITCHES
    assert json.loads(path.read_text())["modules"][RECORDING]["values"] == changed


def test_typed_controls_preserve_scope_and_share_toggle_cas(typed_lane, monkeypatch):
    lane, _ = typed_lane
    web, _, _, controls, _ = lane
    url = f"{CONTROLS}/{RECORDING}"

    def detail(key):
        return web.get(url, headers=auth(key)).json()

    defaults = {"sample_count": 2, "short_labels": False}
    assert detail(KEY_A)["values"] == detail(KEY_B)["values"] == defaults
    assert set(detail(ADMIN)["fields"]) == DEVICES.keys()
    patch = {"sample_count": 4, "short_labels": True}
    for invalid in (
        None,
        {},
        {"sample_count": 4},
        patch | {"moss_device": "cpu"},
        patch | {"sample_count": "4"},
        patch | {"sample_count": True},
        patch | {"sample_count": 6},
        patch | {"short_labels": 1},
    ):
        reply = control(web, KEY_A, RECORDING, True, values=invalid)
        assert reply.status_code == 422 and reply.json() == {"code": "invalid_input"}
    for invalid in (patch, DEVICES | {"sample_count": 2}, DEVICES | {"ecapa_device": "gpu"}):
        assert control(web, ADMIN, RECORDING, False, values=invalid).status_code == 422
    assert (
        web.put(
            url,
            headers=auth(KEY_A),
            json={
                "enabled": True,
                "expected_revision": 1,
                "values": patch,
            },
        ).status_code
        == 403
    )
    assert not list(controls.iterdir())

    barrier = Barrier(2)

    def save(count):
        barrier.wait(timeout=5)
        return control(web, KEY_A, RECORDING, True, values=patch | {"sample_count": count})

    with ThreadPoolExecutor(max_workers=2) as executor:
        replies = list(executor.map(save, (3, 4)))
    assert sorted(reply.status_code for reply in replies) == [200, 409]
    prior = next(reply.json() for reply in replies if reply.status_code == 200)
    assert prior == detail(KEY_A)
    assert prior["enabled"] and prior["revision"] == 2
    assert detail(ADMIN)["values"] == DEVICES and detail(ADMIN)["revision"] == 1
    assert detail(KEY_B)["values"] == defaults and detail(KEY_B)["revision"] == 1
    assert control(web, KEY_A, RECORDING, True, 2, values=prior["values"]).json() == prior
    assert control(web, KEY_A, RECORDING, False, 1).json() == {"code": "module_revision_conflict"}
    file = controls / "account-preview-a.json"
    saved = file.read_bytes()
    assert json.loads(saved)["modules"][RECORDING] == {
        "enabled": True,
        "revision": 2,
        "values": prior["values"],
    }

    def failed_replace(*_args, **_kwargs):
        raise OSError("synthetic disk failure")

    with monkeypatch.context() as m:
        m.setattr("ear_api.private_settings.os.replace", failed_replace)
        reply = control(web, KEY_A, RECORDING, False, 2, values=defaults)
    assert reply.status_code == 503 and reply.json() == {"code": "module_settings_unavailable"}
    assert file.read_bytes() == saved and list(controls.iterdir()) == [file]
    assert detail(KEY_A) == prior

    # Plain toggle clients retain typed values, even when disabling the module.
    disabled = control(web, KEY_A, RECORDING, False, 2).json()
    assert disabled["values"] == prior["values"] and disabled["revision"] == 3
    assert disabled["enabled"] is disabled["effective_enabled"] is False


def test_task_reader_bound_to_lane_resnapshots_without_acknowledging(typed_lane):
    lane, catalog = typed_lane
    web, _, _, controls, _ = lane
    binding_a = AccountModuleControls(controls, "preview-a", catalog)
    read_a = binding_a.bind_for_task(RECORDING)
    read_b = AccountModuleControls(controls, "preview-b", catalog).bind_for_task(RECORDING)
    with pytest.raises(GatewayError, match="not_found"):
        binding_a.bind_for_task("uninstalled")
    with pytest.raises(ValueError, match="invalid module controls lane"):
        AccountModuleControls(controls, "../other", catalog)
    assert read_a() is read_b() is None
    assert control(web, KEY_A, RECORDING, True).status_code == 200
    first = read_a()  # Also accepts the legacy file row with no values member.
    assert first is not None and read_b() is None
    assert (first.global_settings.revision, first.account_settings.revision) == (1, 2)
    assert first.global_settings.values == DEVICES
    assert first.account_settings.values == {"sample_count": 2, "short_labels": False}
    with pytest.raises(TypeError):
        first.account_settings.values["sample_count"] = 5  # type: ignore[index]
    with pytest.raises(FrozenInstanceError):
        first.global_settings.revision = 20  # type: ignore[misc]

    globals_next = DEVICES | {"moss_device": "cpu"}
    personal_next = {"sample_count": 5, "short_labels": True}
    assert control(web, ADMIN, RECORDING, True, values=globals_next).status_code == 200
    assert control(web, KEY_A, RECORDING, True, 2, values=personal_next).status_code == 200
    second = read_a()
    assert second is not None
    assert (second.global_settings.revision, second.account_settings.revision) == (2, 3)
    assert second.global_settings.values == globals_next
    assert second.account_settings.values == personal_next
    assert first.global_settings.values == DEVICES
    assert first.account_settings.values["sample_count"] == 2
    assert control(web, KEY_B, RECORDING, True).status_code == 200
    other = read_b()
    assert other is not None and other.global_settings == second.global_settings
    assert other.account_settings == first.account_settings

    assert control(web, ADMIN, RECORDING, False, 2).status_code == 200
    while_blocked = control(
        web, KEY_A, RECORDING, True, 3, values=personal_next | {"sample_count": 1}
    )
    assert while_blocked.status_code == 200 and not while_blocked.json()["effective_enabled"]
    assert while_blocked.json()["effective_revision"] is None
    assert read_a() is read_b() is None
    assert second.account_settings.values == personal_next  # No mutation in an in-flight task.
    assert control(web, ADMIN, RECORDING, True, 3).status_code == 200
    following = read_a()
    assert following is not None and following.account_settings.values["sample_count"] == 1
    assert (
        web.get(f"{CONTROLS}/{RECORDING}", headers=auth(ADMIN)).json()["effective_revision"] is None
    )


def test_persisted_values_are_checked_against_the_bound_scope(typed_lane):
    lane, catalog = typed_lane
    web, _, _, controls, _ = lane
    data = {
        "version": 1,
        "modules": {
            RECORDING: {"enabled": True, "revision": 2, "values": DEVICES},
        },
    }
    path = controls / "account-preview-a.json"
    path.touch(mode=0o600)
    path.write_text(json.dumps(data))
    url = f"{CONTROLS}/{RECORDING}"
    assert web.get(url, headers=auth(KEY_A)).json() == {"code": "module_settings_unavailable"}
    assert web.get(url, headers=auth(KEY_B)).status_code == 200
    assert web.get(url, headers=auth(ADMIN)).status_code == 200
    with pytest.raises(GatewayError, match="module_settings_unavailable"):
        AccountModuleControls(controls, "preview-a", catalog).bind_for_task(RECORDING)()
