"""Production package snapshot, per-account grants, dependency status and caller realm."""

import hmac
import json
import time

import pytest
from ear_api.managed_extensions import load_managed_catalog
from ear_api.multiuser import MultiuserSettings
from fastapi.testclient import TestClient
from pydantic import ValidationError

from .test_account_module_controls import control, rows, views
from .test_dynamic_accounts import FRONT_C, C, D
from .test_dynamic_accounts import env as env
from .test_dynamic_accounts import terminals as terminals
from .test_multiuser import ORIGIN, auth

APP = "trial_map"
PROC = "trial_preprocess"
CHANNEL = "trial_fix"
PERMIT = "/v1/module-tasks/permit"


def package(root, module, category, *, requires=(), view=False):
    path = root / module
    path.mkdir(mode=0o700)
    manifest = {
        "api_version": 1,
        "metadata": {
            "id": module,
            "category": category,
            "name": module,
            "description": "synthetic test package",
        },
        "requires": list(requires),
    }
    if view:
        manifest["frontend"] = {
            "view_id": module.replace("_", "-"),
            "label": "Map",
            "assets": ["map.js"],
        }
        (path / "map.js").write_text("/* reviewed */")
    (path / "manifest.json").write_text(json.dumps(manifest))
    return path


def setup(env, tmp_path):
    root = tmp_path / "packages"
    root.mkdir(mode=0o700)
    package(root, CHANNEL, "collection")
    package(root, PROC, "preprocessing", requires=[CHANNEL])
    package(root, APP, "application", requires=[PROC], view=True)
    package(root, "not_approved", "application", view=True)
    env.config.update(
        managed_modules_directory=root,
        managed_module_grants=[APP, PROC, CHANNEL],
        managed_module_callers=[
            dict(module_id=PROC, subject=C, token="Q" * 43, permit_only=True),
            dict(module_id=PROC, subject=C, token="Z" * 43, permit_only=False),
        ],
    )
    return root


def test_production_extension_lifecycle(env, terminals, tmp_path):
    root = setup(env, tmp_path)
    c = env.enroll(C, ready=True)
    d = env.enroll(D, ready=True)
    env.publish(C, env.descriptor(C))
    env.publish(D, env.descriptor(D))
    asset = f"/results/module-assets/{APP}/map.js"
    with TestClient(env.app(), base_url=ORIGIN) as web:
        assert APP not in views(web, c) and APP not in views(web, d)
        assert web.get("/results/module-assets/not_approved/map.js").status_code == 404
        assert {APP, CHANNEL, PROC} <= rows(web, c)[1].keys() and "not_approved" not in rows(
            web, c
        )[1]
        r = control(web, c, APP, True)
        assert r.status_code == 200, r.text
        assert r.json()["readiness"] == "dependency_unavailable" and r.json()[
            "unavailable_dependencies"
        ] == [PROC]
        for key in [PROC, CHANNEL]:
            assert control(web, c, key, True).status_code == 200
        assert (
            APP in views(web, c) and APP not in views(web, d) and APP not in views(web, env.admin)
        )
        # Changing JS in place does not change bytes until a new trusted snapshot is loaded.
        (root / APP / "map.js").write_text("/* next release */")
        assert web.get(asset).text == "/* reviewed */"
        assert web.get(PERMIT, headers=auth("Q" * 43)).json() == dict(
            module_id=PROC, subject=C, enabled=True
        )
        assert (
            web.post("/v1/module-tasks/claim", headers=auth("Q" * 43), json={}).status_code == 403
        )
        assert web.get(PERMIT, headers=auth(c)).status_code == 401
        assert web.get("/v1/me", headers=auth("Q" * 43)).status_code == 401
        assert control(web, c, CHANNEL, False, 2).status_code == 200
        assert web.get(PERMIT, headers=auth("Z" * 43)).json()["enabled"] is False
        assert rows(web, c)[1][APP]["unavailable_dependencies"] == [CHANNEL]
        assert control(web, c, CHANNEL, True, 3).status_code == 200
        assert (
            control(web, env.static_user, CHANNEL, True).status_code == 200
        )  # static prebound personal lane
        assert rows(web, env.admin)[1][CHANNEL]["enabled"] is False  # admin sees only own lane
        assert (
            web.put(
                "/v1/settings/system/module-controls/" + PROC,
                headers=auth(env.admin) | {"Origin": ORIGIN},
                json={"enabled": False, "expected_revision": 1},
            ).status_code
            == 200
        )
        assert not web.get(PERMIT, headers=auth("Q" * 43)).json()["enabled"] and APP not in views(
            web, c
        )
        assert (
            web.put(
                "/v1/settings/system/module-controls/" + PROC,
                headers=auth(env.admin) | {"Origin": ORIGIN},
                json={"enabled": True, "expected_revision": 2},
            ).status_code
            == 200
        )
    # Move the package alone, preserve queues and preferences. No other views/controls broken.
    old = root / PROC
    parked = tmp_path / "hold"
    assert old.parent == root and not parked.exists()
    old.rename(parked)
    with TestClient(env.app(), base_url=ORIGIN) as web:
        row = rows(web, c)[1][APP]
        assert (
            row["enabled"]
            and not row["effective_enabled"]
            and row["unavailable_dependencies"] == [PROC]
        )
        assert (
            APP not in views(web, c)
            and PROC not in rows(web, c)[1]
            and "recording_upload" in rows(web, c)[1]
        )
        assert web.get(asset).text == "/* next release */"
    assert parked.parent == tmp_path and not old.exists()
    parked.rename(old)
    with TestClient(env.app(), base_url=ORIGIN) as web:
        assert APP in views(web, c) and APP not in views(web, d)


def test_declared_settings_reach_only_the_bound_application_task(env, terminals, tmp_path):
    from ear_module_sdk import TaskSettings

    root = setup(env, tmp_path)
    path = root / CHANNEL / "manifest.json"
    manifest = json.loads(path.read_bytes())
    manifest["settings"] = {
        "version": 1,
        "fields": {
            "language": {
                "type": "string",
                "scope": "account",
                "label": "语言",
                "description": "合成参数",
                "default": "auto",
                "choices": ["auto", "zh", "en"],
            }
        },
    }
    path.write_text(json.dumps(manifest))
    endpoint = "/v1/module-tasks/settings"
    actors = []
    for subject, permit, caller, language in ((C, "X", "Y", "zh"), (D, "J", "K", "en")):
        user = env.enroll(subject, ready=True)
        env.publish(subject, env.descriptor(subject))
        for key, only in ((permit, True), (caller, False)):
            env.config["managed_module_callers"].append(
                dict(module_id=CHANNEL, subject=subject, token=key * 43, permit_only=only)
            )
        actors.append((user, permit * 43, caller * 43, language))
    with TestClient(env.app(), base_url=ORIGIN) as web:
        snapshots = []
        for user, permit, caller, language in actors:
            assert web.get(endpoint, headers=auth(caller)).status_code == 403
            detail = control(web, user, CHANNEL, True, values={"language": language}).json()
            assert detail["apply_status"] == "bound_module_read"
            assert web.get(endpoint, headers=auth(permit)).status_code == 403
            assert web.get(endpoint, headers=auth(user)).status_code == 401
            assert web.get(endpoint + "?subject=" + D, headers=auth(caller)).status_code == 422
            result = web.get(endpoint, headers=auth(caller))
            assert result.status_code == 200, result.text
            snapshots.append(TaskSettings.from_claim(result.json()))
        user, _, caller, _ = actors[0]
        assert control(web, user, CHANNEL, True, 2, values={"language": "auto"}).status_code == 200
        next_task = TaskSettings.from_claim(web.get(endpoint, headers=auth(caller)).json())
        assert (next_task.values["language"], next_task.account_revision) == ("auto", 3)
        with (
            snapshots[0].as_json_file(directory=tmp_path) as first,
            snapshots[1].as_json_file(directory=tmp_path) as second,
        ):
            assert json.loads(first.read_bytes()) == {"language": "zh"}
            assert json.loads(second.read_bytes()) == {"language": "en"}


def test_production_caller_rejects_revoked_and_aliased_credentials(env, terminals, tmp_path):
    setup(env, tmp_path)
    c = env.enroll(C)
    env.publish(C, env.descriptor(C))
    with TestClient(env.app(), base_url=ORIGIN) as web:
        denial = web.get(PERMIT, headers=auth("Q" * 43))
        assert denial.status_code == 403 and denial.json() == {"code": "module_caller_inactive"}
        assert env.directory.finish_initialization(C, ready=True)
        for m in (CHANNEL, PROC):
            assert control(web, c, m, True).status_code == 200
        assert web.get(PERMIT, headers=auth("Q" * 43)).json()["enabled"]
        assert web.get(PERMIT + "?subject=" + D, headers=auth("Q" * 43)).status_code == 422
        assert (
            web.get(
                PERMIT, headers=auth("Q" * 43) | {"Origin": "https://wrong.invalid"}
            ).status_code
            == 403
        )
        env.directory.disable(
            env.admin, subject=C, expected_revision=env.directory.authenticate(c).revision
        )
        denial = web.get(PERMIT, headers=auth("Q" * 43))
        assert denial.status_code == 403 and denial.json() == {"code": "module_caller_inactive"}


def test_caller_rejects_either_credential_collision_before_dispatch(env, terminals, tmp_path):
    setup(env, tmp_path)
    env.enroll(C, ready=True)
    env.publish(C, env.descriptor(C))
    for collision in (env.static_user, FRONT_C):
        env.config["managed_module_callers"][0]["token"] = collision
        with TestClient(env.app(), base_url=ORIGIN) as web:
            # Active login and observed private credential must never become caller permits.
            assert web.get(PERMIT, headers=auth(collision)).status_code == 401
            assert web.get(PERMIT, headers=auth("Z" * 43)).status_code == 401


def test_fail_closed_grants_and_catalog(env, tmp_path):
    root = setup(env, tmp_path)
    for edit in (
        dict(managed_module_grants=[APP, APP]),
        dict(managed_module_grants=["recording_upload"]),
        dict(managed_materials_directory=env.resources),
    ):
        with pytest.raises(ValidationError):
            MultiuserSettings.model_validate(env.config | edit)
    assert "not_approved" not in load_managed_catalog(root, [APP, PROC, CHANNEL])
    (root / APP / "map.js").chmod(0o666)
    with pytest.raises(ValueError, match="unsafe"):
        load_managed_catalog(root, [APP])
    (root / APP / "map.js").chmod(0o600)
    f = root / CHANNEL / "manifest.json"
    v = json.loads(f.read_text())
    v["requires"] = [APP]
    f.write_text(json.dumps(v))
    with pytest.raises(ValueError, match="cyclic"):
        load_managed_catalog(root, [APP, PROC, CHANNEL])


def test_claim_uses_bound_ticket_and_single_parameters_snapshot(
    env, terminals, tmp_path, monkeypatch
):
    root = setup(env, tmp_path)
    policy = root / PROC / "manifest.json"
    obj = json.loads(policy.read_text())
    field = {
        "type": "integer",
        "label": "选择",
        "description": "合成参数",
        "default": 1,
        "apply": "restart",
    }
    obj["settings_file"] = "settings.json"
    (policy.parent / "settings.json").write_text(
        json.dumps(
            {
                "version": 1,
                "fields": {
                    "precision": field | {"scope": "account"},
                    "batch": field | {"scope": "system"},
                },
            }
        )
    )
    policy.write_text(json.dumps(obj))
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    env.config["managed_materials_directory"] = data
    c = env.enroll(C, ready=True)
    env.publish(C, env.descriptor(C))
    seen = []

    def serve(root, subject, module, action, body, *, contract):
        assert contract is None  # v1 compatibility
        assert (root, subject, module, action) == (data, C, PROC, "claim")
        assert set(body) == {"operation", "expires"}
        seen.append(body)
        return 200, {"job": {"id": "synthetic"}}

    monkeypatch.setattr("ear_api.managed_material_http.task_operation", serve)
    now = int(time.time())
    op = "1" * 32

    def ticket(exp, subject=C, module=PROC, key="Q" * 43, domain="ear-module-task-claim-v2"):
        proof = hmac.digest(
            key.encode(),
            f"{domain}\n{subject}\n{module}\n{op}\n{exp}".encode(),
            "sha256",
        ).hex()
        return {"ticket": {"proof": proof, "expires": exp, "operation": op}}

    with TestClient(env.app(), base_url=ORIGIN) as web:
        assert control(web, c, CHANNEL, True).status_code == 200
        assert control(web, c, PROC, True, values={"precision": 7}).status_code == 200
        for actor, expected_status in [
            (c, "provided_on_claim"),
            (env.static_user, "host_not_wired"),
        ]:
            detail = web.get("/v1/settings/module-controls/" + PROC, headers=auth(actor)).json()
            assert (
                detail["apply_status"] == expected_status and detail["effective_revision"] is None
            )
        for body in (
            {},
            ticket(now + 35, domain="ear-module-claim-v1"),
            ticket(now - 10),
            ticket(now + 120),
            ticket(now + 35, D),
            ticket(now + 35, module=APP),
            ticket(now + 35, key="Z" * 43),
            {"subject": C, **ticket(now + 35)},
        ):
            denied = web.post("/v1/module-tasks/claim", headers=auth("Z" * 43), json=body)
            assert denied.status_code == 403 and denied.json() == {
                "code": "module_dispatch_required"
            }
        assert not seen
        for token, expect in [(env.admin, 401), (c, 401), ("Q" * 43, 403), ("Z" * 43, 200)]:
            r = web.post("/v1/module-tasks/claim", headers=auth(token), json=ticket(now + 35))
            assert r.status_code == expect, r.text
            if expect == 200:
                assert r.json()["job"]["settings"] == {
                    "admin": {"revision": 1, "values": {"batch": 1}},
                    "user": {"revision": 2, "values": {"precision": 7}},
                }
        assert len(seen) == 1


@pytest.mark.parametrize("change,expected", [("disable", 401), ("rotate", 401), ("policy", 403)])
def test_upload_rechecks_at_local_admission_after_receiving_body(
    env, terminals, tmp_path, monkeypatch, change, expected
):
    from ear_api.account_module_controls import AccountModuleControls, ModulePreference
    from ear_api.managed_extensions import load_managed_catalog

    root = setup(env, tmp_path)
    materials = tmp_path / "materials"
    materials.mkdir(mode=0o700)
    bindings = materials / "bindings.json"
    bindings.write_text(
        json.dumps(
            dict(
                version=1,
                routes=[
                    dict(
                        kind="synthetic_point",
                        source=CHANNEL,
                        target=PROC,
                        versions=[1],
                        max_bytes=100,
                    )
                ],
                results={},
            )
        )
    )
    bindings.chmod(0o600)
    env.config["managed_materials_directory"] = materials
    c = env.enroll(C, ready=True)
    env.publish(C, env.descriptor(C))
    app = env.app()
    events = []
    controls = AccountModuleControls(
        env.config["account_module_settings_directory"],
        C,
        load_managed_catalog(root, [CHANNEL, PROC, APP]),
        managed_grants=[CHANNEL, PROC, APP],
    )
    orig = env.directory.authenticate(c)

    async def wrapped(scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/api/v1/source-materials":

            async def recv():
                msg = await receive()
                if msg["type"] == "http.request" and not events:
                    events.append("body")
                    if change == "policy":
                        controls.update(
                            CHANNEL,
                            ModulePreference(enabled=False, expected_revision=2),
                            operator=False,
                        )
                    else:
                        disabled = env.directory.disable(
                            env.admin, subject=C, expected_revision=orig.revision
                        )
                        if change == "rotate":
                            env.directory.reenable_with_new_credential(
                                env.admin, subject=C, expected_revision=disabled.revision
                            )
                return msg

            return await app(scope, recv, send)
        return await app(scope, receive, send)

    monkeypatch.setattr(
        "ear_api.managed_material_http._inbox", lambda *_: pytest.fail("must not touch inbox")
    )
    with TestClient(wrapped, base_url=ORIGIN) as web:
        for m in (CHANNEL, PROC):
            assert control(web, c, m, True).status_code == 200
        headers = auth(c) | {
            "Origin": ORIGIN,
            "Content-Type": "application/json",
            "X-Ear-Material-Kind": "synthetic_point",
            "X-Ear-Material-Version": "1",
            "X-Ear-Material-Id": "s1",
            "X-Ear-Material-Captured-At": "2026-01-01T00:00:00Z",
        }
        assert (
            web.post(
                "/api/v1/source-materials",
                headers=headers | {"X-Ear-Material-Subject": D},
                content=b"{}",
            ).status_code
            == 422
        )
        assert not events
        res = web.post("/api/v1/source-materials", headers=headers, content=b"{}")
        assert res.status_code == expected, res.text
        assert events == ["body"]


def test_late_ack_is_not_new_admission(env, terminals, tmp_path):
    from uuid import uuid4

    from ear_api.managed_material_http import initialize_inbox

    root = setup(env, tmp_path)
    # Intentionally asymmetric declarations: an approved route must still
    # reject both a target-incompatible and a source-incompatible material.
    for module, key, versions, extra in [
        (CHANNEL, "produces_materials", (1, 2), {"delivery": "source_material_v1"}),
        (
            PROC,
            "accepts_materials",
            (1, 3),
            {"produces_records": [PROC + "_result"], "handler": "material_worker_v1"},
        ),
    ]:
        path = root / module / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest.update(
            api_version=2,
            settings={"version": 1, "fields": {}},
            contract={key: [{"kind": "synthetic_point", "version": v} for v in versions], **extra},
        )
        manifest["metadata"]["version"] = "1.0"
        path.write_text(json.dumps(manifest))
    c = env.enroll(C, ready=True)
    env.publish(C, env.descriptor(C))
    data = tmp_path / "material"
    data.mkdir(mode=0o700)
    (data / C).mkdir(mode=0o700)
    (data / C / "inbox").mkdir(mode=0o700)
    env.config["managed_materials_directory"] = data
    initialize_inbox(data, C)
    f = data / "bindings.json"
    f.write_text(
        json.dumps(
            {
                "version": 1,
                "routes": [
                    {
                        "kind": "synthetic_point",
                        "source": CHANNEL,
                        "target": PROC,
                        "versions": [1, 2, 3],
                        "max_bytes": 128,
                    }
                ],
                "results": {},
            }
        )
    )
    f.chmod(0o600)
    headers = auth(c) | {
        "Origin": ORIGIN,
        "Content-Type": "application/json",
        "X-Ear-Material-Kind": "synthetic_point",
        "X-Ear-Material-Version": "1",
        "X-Ear-Material-Captured-At": "2026-01-01T00:00:00Z",
    }
    with TestClient(env.app(), base_url=ORIGIN) as web:

        def claim(client=web):
            op = uuid4().hex
            exp = int(time.time()) + 45
            proof = hmac.digest(
                b"Q" * 43, f"ear-module-task-claim-v2\n{C}\n{PROC}\n{op}\n{exp}".encode(), "sha256"
            ).hex()
            return client.post(
                "/v1/module-tasks/claim",
                headers=auth("Z" * 43),
                json={"ticket": {"operation": op, "expires": exp, "proof": proof}},
            )

        def complete(job, token="Z" * 43, **changes):
            return web.post(
                "/v1/module-tasks/complete",
                headers=auth(token),
                json={"id": job["id"], "claim_token": job["claim_token"], **changes},
            )

        for m in (CHANNEL, PROC):
            assert control(web, c, m, True).status_code == 200
        for version in (2, 3):
            rejected = web.post(
                "/api/v1/source-materials",
                headers=headers
                | {"X-Ear-Material-Id": f"bad-{version}", "X-Ear-Material-Version": str(version)},
                content=b"{}",
            )
            assert (
                rejected.status_code == 409 and "module_material_contract_mismatch" in rejected.text
            )
        for i in (1, 2):
            r = web.post(
                "/api/v1/source-materials",
                headers=headers | {"X-Ear-Material-Id": f"point-{i}"},
                content=b"{}",
            )
            assert r.status_code == 200, r.text
        # A replacement package no longer accepts the admitted v1 payload. A fresh
        # caller ticket must not expose it, mark it claimed or skip the FIFO head.
        processor_file = root / PROC / "manifest.json"
        old = processor_file.read_text()
        changed = json.loads(old)
        changed["contract"]["accepts_materials"] = [{"kind": "synthetic_point", "version": 3}]
        processor_file.write_text(json.dumps(changed))
        with TestClient(env.app(), base_url=ORIGIN) as upgraded:
            blocked = claim(upgraded)
            assert (
                blocked.status_code == 409 and "module_material_contract_mismatch" in blocked.text
            )
            assert "payload_base64" not in blocked.text and "claim_token" not in blocked.text
        processor_file.write_text(old)
        first = claim().json()["job"]
        assert first["material"]["material_id"] == "point-1"
        assert control(web, c, CHANNEL, False, 2).status_code == 200
        assert claim().status_code == 403
        assert complete(first, token="Q" * 43).status_code == 403
        assert complete(first, claim_token="0" * 64).status_code == 404
        assert complete(first, id=str(uuid4())).status_code == 404
        assert complete(first).json() == {"state": "dispatched"}
        assert control(web, c, CHANNEL, True, 3).status_code == 200
        second = claim().json()["job"]
        assert second["id"] != first["id"]
        env.directory.disable(
            env.admin, subject=C, expected_revision=env.directory.authenticate(c).revision
        )
        assert complete(second).status_code == 403
        assert claim().status_code == 403


@pytest.mark.parametrize("incompatible", [APP, PROC])
def test_v2_result_view_requires_producer_and_consumer_contracts(
    env, terminals, tmp_path, incompatible
):
    root = setup(env, tmp_path)
    data = tmp_path / "materials"
    data.mkdir(mode=0o700)
    env.config["managed_materials_directory"] = data
    result_type = f"{PROC}_result"
    f = data / "bindings.json"
    f.write_text(
        json.dumps(
            {"version": 1, "routes": [], "results": {APP: {"producer": PROC, "type": result_type}}}
        )
    )
    f.chmod(0o600)
    for key in (APP, PROC):
        path = root / key / "manifest.json"
        m = json.loads(path.read_text())
        records = [f"{PROC}_other" if incompatible == key else result_type]
        m.update(
            api_version=2,
            settings={"version": 1, "fields": {}},
            contract=(
                {"reads_records": records, "entry": "web"}
                if key == APP
                else {
                    "accepts_materials": [{"kind": "sample", "version": 1}],
                    "produces_records": records,
                    "handler": "material_worker_v1",
                }
            ),
        )
        m["metadata"]["version"] = "1"
        path.write_text(json.dumps(m))
    c = env.enroll(C, ready=True)
    env.publish(C, env.descriptor(C))
    with TestClient(env.app(), base_url=ORIGIN) as web:
        for key in (CHANNEL, PROC, APP):
            assert control(web, c, key, True).status_code == 200
        res = web.get("/v1/module-results/" + APP, headers=auth(c))
        assert res.status_code == 409 and "module_result_contract_mismatch" in res.text


def test_reinstall_drift_is_quarantined_by_module_and_scope_and_repaired_by_cas(
    env, terminals, tmp_path
):
    root = setup(env, tmp_path)
    mf = root / PROC / "manifest.json"
    obj = json.loads(mf.read_text())
    f = {
        "type": "integer",
        "default": 1,
        "label": "Scope",
        "description": "synthetic",
        "apply": "live",
    }
    fields = {"scale": f | {"scope": "account"}, "factor": f | {"scope": "system"}}
    obj["settings"] = {"version": 1, "fields": fields}
    mf.write_text(json.dumps(obj))
    c = env.enroll(C, ready=True)
    env.publish(C, env.descriptor(C))
    d = env.enroll(D, ready=True)
    env.publish(D, env.descriptor(D))
    system = "/v1/settings/system/module-controls/" + PROC
    personal = "/v1/settings/module-controls/" + PROC

    def global_update(web, rev, values):
        return web.put(
            system,
            headers=auth(env.admin) | {"Origin": ORIGIN},
            json={"enabled": True, "expected_revision": rev, "values": values},
        )

    with TestClient(env.app(), base_url=ORIGIN) as web:
        for token in (c, d):
            for m in (APP, CHANNEL):
                assert control(web, token, m, True).status_code == 200
        assert control(web, c, PROC, True, values={"scale": 19}).status_code == 200
        assert control(web, d, PROC, True).status_code == 200
        assert global_update(web, 1, {"factor": 8}).status_code == 200
        assert APP in views(web, c) and APP in views(web, d)
    # Reinstall same ID with removed global field and narrower user field.
    del fields["factor"]
    fields["scale"]["max"] = 4
    mf.write_text(json.dumps(obj))
    with TestClient(env.app(), base_url=ORIGIN) as web:
        assert (
            "activity_notes" in rows(web, c)[1]
            and control(web, c, "activity_notes", True).status_code == 200
        )
        assert (
            "activity_notes" in views(web, c)
            and APP not in views(web, c)
            and APP not in views(web, d)
        )
        row = web.get(personal, headers=auth(c)).json()
        assert (
            row["readiness"] == "configuration_conflict"
            and row["parameter_repair_required"]
            and row["global_parameter_conflict"]
        )
        assert row["values"] == {"scale": 1} and row["revision"] == 2
        assert rows(web, c)[1][APP]["unavailable_dependencies"] == [PROC]
        assert web.get(PERMIT, headers=auth("Q" * 43)).json()["enabled"] is False
        assert global_update(web, 1, {}).status_code == 409
        assert global_update(web, 2, {}).status_code == 200
        assert APP in views(web, d) and APP not in views(web, c)
        assert control(web, c, PROC, True, 2, values={"scale": 12}).status_code == 422
        assert control(web, c, PROC, True, 1, values={"scale": 3}).status_code == 409
        row = control(web, c, PROC, True, 2, values={"scale": 1}).json()
        assert (
            not row["parameter_repair_required"]
            and row["revision"] == 3
            and row["effective_enabled"]
        )
        assert APP in views(web, c) and web.get(PERMIT, headers=auth("Q" * 43)).json()["enabled"]
