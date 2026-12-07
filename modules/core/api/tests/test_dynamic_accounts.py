"""C32 opt-in API integration with private temporary files and fake Storage only."""

from __future__ import annotations

import gc
import json
import os
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from ear_adapter.recording_intake import RecordingIntake
from ear_api import dynamic_accounts, interaction_paths, multiuser
from ear_api.account_directory import AccountDirectory
from ear_api.managed_accounts_http import ACCOUNT_RUNTIME
from ear_api.private_settings import PrivateSettingsFile
from ear_api.upstream import Upstream
from ear_contracts import new_id
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from .conftest import ADMIN, STORAGE_USER
from .test_managed_accounts_http import BASE, MODEL, SYSTEM, fail, private, write_headers
from .test_multiuser import KEY_A, ORIGIN, auth
from .test_production_multiuser import OTHER_STORAGE, ProductionStorage, production_config

C = "charlie"
D = "delta"
FRONT_C = "C" * 43
STORE_C = "c" * 43
FRONT_D = "D" * 43
STORE_D = "d" * 43
URLS = tuple(f"http://127.0.0.1:{port}" for port in (18290, 18291, 18292, 18293))


@dataclass
class Environment:
    config: dict[str, Any]
    directory: AccountDirectory
    admin: str
    static_user: str
    registry: Path
    resources: Path

    def target(self, subject: str) -> Path:
        return self.registry / f"{subject}.json"

    def enroll(self, subject: str, *, ready: bool = False) -> str:
        issue = self.directory.create(self.admin, subject=subject)
        assert self.directory.request_initialization(issue.credential) == "pending"
        if ready:
            assert self.directory.finish_initialization(subject, ready=True)
        return issue.credential.get_secret_value()

    def descriptor(self, subject: str = C) -> dict[str, Any]:
        root = private(self.resources / subject)
        spool = root / "spool"
        RecordingIntake(spool).arm_new_uploads()
        profile = private(root / "model-profile") / "profile.json"
        return {
            "version": 1,
            "account": {
                "storage_url": URLS[2 if subject == C else 3],
                "public_origin": ORIGIN,
                "recording_intake_root": str(spool),
                "recording_intake_owner": subject,
                "bindings": [
                    {
                        "subject": subject,
                        "role": "user",
                        "token": FRONT_C if subject == C else FRONT_D,
                        "storage_token": STORE_C if subject == C else STORE_D,
                    }
                ],
            },
            "model_profile_file": str(profile),
        }

    def publish(self, subject: str, dto: dict[str, Any] | bytes) -> None:
        store = PrivateSettingsFile(self.target(subject), 16384, "test")
        with store.locked(write=True) as fd:
            store.write(fd, json.dumps(dto).encode() if isinstance(dto, dict) else dto)

    def app(self):
        return multiuser.create_multiuser_app(
            multiuser.MultiuserSettings.model_validate(self.config)
        )


@pytest.fixture
def env(tmp_path: Path) -> Environment:
    config = production_config(*URLS[:2])
    directory_file = private(tmp_path / "identity") / "directory.json"
    directory = AccountDirectory(directory_file)
    admin = directory.bootstrap(subject="preview-b").credential.get_secret_value()
    user = directory.create(admin, subject="preview-a").credential.get_secret_value()
    registry = private(tmp_path / "published")
    resources = private(tmp_path / "resources")
    system_model = private(tmp_path / "system") / "model.json"
    system_model.write_text('{"model":"stock/default","revision":1}')
    system_model.chmod(0o600)
    config["accounts"][0]["model_settings_file"] = system_model
    config.update(
        account_directory_file=directory_file,
        managed_runtime_directory=registry,
        managed_runtime_resources_directory=resources,
        account_module_settings_directory=private(tmp_path / "controls"),
        approved_model_base_urls=[BASE],
    )
    return Environment(config, directory, admin, user, registry, resources)


@pytest.fixture
def terminals(monkeypatch: pytest.MonkeyPatch):
    stores = (
        ProductionStorage(STORAGE_USER, "g" * 43, admin=True),
        ProductionStorage(OTHER_STORAGE, "h" * 43),
        ProductionStorage(STORE_C, "i" * 43),
        ProductionStorage(STORE_D, "j" * 43),
    )
    with (
        TestClient(stores[0].app, base_url=URLS[0]) as a,
        TestClient(stores[1].app, base_url=URLS[1]) as b,
        TestClient(stores[2].app, base_url=URLS[2]) as c,
        TestClient(stores[3].app, base_url=URLS[3]) as d,
    ):
        apps = dict(zip(URLS, (a, b, c, d), strict=True))

        def wire(req: httpx.Request) -> httpx.Response:
            terminal = apps[f"{req.url.scheme}://{req.url.netloc.decode()}"]
            reply = terminal.request(
                req.method, str(req.url), headers=req.headers, content=req.content
            )
            return httpx.Response(reply.status_code, headers=reply.headers, content=reply.content)

        def upstream(settings):
            return Upstream(settings, transport=httpx.MockTransport(wire))

        monkeypatch.setattr("ear_api.app.Upstream", upstream)
        yield stores


def test_hot_publish_isolates_four_lanes_and_reuses_apps(env, terminals, monkeypatch):
    static_a, static_b, dynamic_c, dynamic_d = terminals
    shared, record_c = new_id(), new_id()
    dynamic_c.seed([shared, record_c], "charlie")
    for terminal, marker in ((static_a, "static-a"), (static_b, "static-b"), (dynamic_d, D)):
        terminal.seed([shared], marker)
    path = f"/v1/records/activity/{shared}"
    apps: dict[str, list[weakref.ReferenceType[FastAPI]]] = {}
    create_app = multiuser.create_app

    def count(settings, **kwargs):
        app = create_app(settings, **kwargs)
        if settings.bindings:
            apps.setdefault(settings.bindings[0].subject, []).append(weakref.ref(app))
        return app

    monkeypatch.setattr(multiuser, "create_app", count)
    app = env.app()
    assert set(apps) == {"preview-a", "preview-b"}
    with TestClient(app, base_url=ORIGIN) as web:
        issued = web.post(
            "/v1/settings/accounts", headers=write_headers(env.admin), json={"subject": C}
        )
        assert issued.status_code == 201
        charlie = issued.json()["credential"]
        delta = env.enroll(D)
        for token, expected in ((env.static_user, "static-a-0"), (env.admin, "static-b-0")):
            reply = web.get(path, headers=auth(token))
            assert reply.status_code == 200, reply.text
            assert reply.json()["payload"]["title_md"] == expected
        assert web.get("/v1/session").json()["managed_account_runtime"] is True
        assert web.get(ACCOUNT_RUNTIME, headers=auth(env.admin)).json() == {
            "state": "uninitialized"
        }
        assert web.get(ACCOUNT_RUNTIME, headers=auth(charlie)).json() == {"state": "uninitialized"}
        for route in (path, MODEL, "/v1/session", "/v1/web-views", "/v1/settings/navigation"):
            fail(web.get(route, headers=auth(charlie)), 503, "personal_lane_unavailable")
        fail(web.get(ACCOUNT_RUNTIME), 401, "unauthenticated")
        fail(web.post(ACCOUNT_RUNTIME, headers=auth(charlie), json={}), 403, "origin_required")
        fail(
            web.post(
                ACCOUNT_RUNTIME,
                headers=write_headers(charlie) | {"Origin": "https://other.invalid"},
                json={},
            ),
            403,
            "cross_origin_denied",
        )
        for supplied in (
            {"subject": D},
            {"storage_url": URLS[3]},
            {"model_profile_file": "/tmp/bad"},
        ):
            fail(
                web.post(ACCOUNT_RUNTIME, headers=write_headers(charlie), json=supplied),
                422,
                "invalid_input",
            )
        for route in (
            ACCOUNT_RUNTIME + "/",
            ACCOUNT_RUNTIME + "/" + C,
            ACCOUNT_RUNTIME.replace("account", "%61ccount"),
        ):
            fail(web.get(route, headers=auth(charlie)), 404, "not_found")
        fail(web.put(ACCOUNT_RUNTIME, headers=write_headers(charlie), json={}), 404, "not_found")
        pending = web.post(ACCOUNT_RUNTIME, headers=write_headers(charlie), json={})
        assert pending.status_code == 202 and pending.json() == {"state": "pending"}
        c_dto, d_dto = env.descriptor(), env.descriptor(D)
        env.publish(C, c_dto)
        env.publish(D, d_dto)
        fail(web.get(path, headers=auth(charlie)), 503, "personal_lane_unavailable")
        assert C not in apps and D not in apps
        assert env.directory.finish_initialization(C, ready=True)
        assert env.directory.finish_initialization(D, ready=True)
        assert web.get(ACCOUNT_RUNTIME, headers=auth(charlie)).json() == {"state": "ready"}
        for token, expected in (
            (delta, "delta-0"),
            (charlie, "charlie-0"),
            (env.static_user, "static-a-0"),
            (env.admin, "static-b-0"),
            (charlie, "charlie-0"),
        ):
            reply = web.get(
                path, headers=auth(token) | {"X-Authenticated-User": C, "X-Forwarded-User": D}
            )
            assert reply.status_code == 200 and reply.json()["payload"]["title_md"] == expected
        assert {subject: len(built) for subject, built in apps.items()} == {
            "preview-a": 1,
            "preview-b": 1,
            C: 1,
            D: 1,
        }
        for token in (delta, env.static_user, env.admin):
            fail(web.get(f"/v1/records/activity/{record_c}", headers=auth(token)), 404, "not_found")
        assert {token for _, _, token in dynamic_c.requests} == {STORE_C}
        assert {token for _, _, token in dynamic_d.requests} == {STORE_D}
        assert (
            web.get("/v1/session", headers=auth(charlie)).json().get("managed_account_runtime")
            is None
        )
        assert web.get("/v1/session", headers=auth(charlie)).json().get("recording_upload") is None
        assert (
            web.get("/v1/settings/module-controls/recording_upload", headers=auth(charlie)).json()[
                "enabled"
            ]
            is False
        )
        fail(web.get(SYSTEM + "/model", headers=auth(charlie)), 403, "admin_required")
        promoted = env.directory.set_role(env.admin, subject=C, role="admin", expected_revision=1)
        assert promoted.revision == 2
        assert web.get(SYSTEM + "/model", headers=auth(charlie)).json()["model"] == "stock/default"
        assert web.get(path, headers=auth(charlie)).json()["payload"]["title_md"] == "charlie-0"
        update = {
            "base_url": BASE,
            "expected_revision": 1,
            "model": "synthetic/a",
            "api_key": "not-a-real-key",
        }
        fail(web.put(MODEL, headers=auth(charlie), json=update), 403, "origin_required")
        fail(
            web.put(
                MODEL,
                headers=write_headers(charlie),
                json=update | {"base_url": "https://denied.invalid/v1"},
            ),
            422,
            "account_model_base_not_approved",
        )
        reply = web.put(MODEL, headers=write_headers(charlie), json=update)
        assert reply.status_code == 200 and reply.json()["model"] == "synthetic/a"
        assert all(
            value not in reply.text
            for value in (update["api_key"], c_dto["model_profile_file"], STORE_C, FRONT_C)
        )
        assert web.get(MODEL, headers=auth(charlie)).json()["configured"] is True
        assert web.get(MODEL, headers=auth(delta)).json()["configured"] is False
        fail(web.get(MODEL, headers=auth(env.static_user)), 404, "not_found")
        assert len(apps[C]) == 1
    # No lifespan-owned resources or background tasks; the cache drops app references.
    gc.collect()
    assert apps[C][0]() is None and apps[D][0]() is None


def test_internal_deny_covers_published_unloaded_and_withdrawn_lanes(env, monkeypatch):
    charlie = env.enroll(C, ready=True)
    with TestClient(env.app(), base_url=ORIGIN) as web:
        # Simulate an alias already in the directory before publication. No
        # legitimate deployment issues either internal bearer to an account.
        token_iter = iter((FRONT_C, STORE_C))
        monkeypatch.setattr(
            "ear_api.account_directory.secrets.token_urlsafe", lambda _: next(token_iter)
        )
        for subject in ("improper-front", "improper-storage"):
            issue = env.directory.create(env.admin, subject=subject)
            assert (
                web.get("/v1/me", headers=auth(issue.credential.get_secret_value())).status_code
                == 200
            )
        env.publish(C, env.descriptor())
        for token in (FRONT_C, STORE_C):
            fail(web.get("/v1/me", headers=auth(token)), 401, "unauthenticated")
        env.target(C).unlink()
        for token in (FRONT_C, STORE_C):
            fail(web.get("/v1/me", headers=auth(token)), 401, "unauthenticated")
        fail(web.get(MODEL, headers=auth(charlie)), 503, "personal_lane_unavailable")
        assert web.get("/v1/me", headers=auth(env.static_user)).status_code == 200


@pytest.mark.parametrize(
    "defect",
    [
        "bool-version",
        "extra",
        "duplicate",
        "wrong-subject",
        "admin",
        "external",
        "journal",
        "public-origin",
        "static-dir",
        "static-endpoint",
        "own-origin",
        "internal-front",
        "internal-storage",
        "foreign-spool",
        "spool-alias",
        "missing-spool",
        "uninitialized-spool",
        "profile-in-spool",
        "profile-link",
        "spool-file-link",
        "binding-public",
        "binding-hardlink",
        "binding-symlink",
        "binding-fifo",
    ],
)
def test_malformed_or_aliased_lanes_do_not_route(env, defect):
    charlie = env.enroll(C, ready=True)
    app = env.app()
    dto = env.descriptor()
    account = dto["account"]
    spool = Path(account["recording_intake_root"])
    profile = Path(dto["model_profile_file"])
    binding = account["bindings"][0]
    if defect == "bool-version":
        dto["version"] = True
    elif defect == "extra":
        dto["not_in_contract"] = False
    elif defect == "wrong-subject":
        binding["subject"] = D
        account["recording_intake_owner"] = D
    elif defect == "admin":
        binding["role"] = "admin"
    elif defect == "external":
        account["external_modules_directory"] = None
    elif defect == "journal":
        account["execution_journal"] = str(env.resources / "journal")
    elif defect == "public-origin":
        account["public_origin"] = "https://elsewhere.invalid"
    elif defect == "static-dir":
        account["static_dir"] = str(env.resources)
    elif defect == "static-endpoint":
        account["storage_url"] = "http://[::ffff:127.0.0.1]:18290/"
    elif defect == "own-origin":
        account["storage_url"] = ORIGIN
    elif defect == "internal-front":
        binding["token"] = STORAGE_USER
    elif defect == "internal-storage":
        binding["storage_token"] = ADMIN
    elif defect == "foreign-spool":
        account["recording_intake_root"] = env.descriptor(D)["account"]["recording_intake_root"]
    elif defect == "spool-alias":
        alias = spool.with_name("alias")
        alias.symlink_to(spool, target_is_directory=True)
        account["recording_intake_root"] = str(alias)
    elif defect == "missing-spool":
        (spool / "intake.sqlite3").unlink()
    elif defect == "uninitialized-spool":
        (spool / "intake.sqlite3").write_bytes(b"")
    elif defect == "profile-in-spool":
        dto["model_profile_file"] = str(spool / "profile.json")
    elif defect == "profile-link":
        profile.symlink_to(env.config["account_directory_file"])
    elif defect == "spool-file-link":
        (spool / "intake.sqlite3").unlink()
        (spool / "intake.sqlite3").hardlink_to(env.config["accounts"][0]["model_settings_file"])
    if defect == "duplicate":
        env.publish(C, b'{"version":1,' + json.dumps(dto).encode()[1:])
    elif defect == "binding-fifo":
        os.mkfifo(env.target(C), 0o600)
    elif defect == "binding-symlink":
        env.target(C).symlink_to(env.config["account_directory_file"])
    else:
        env.publish(C, dto)
        if defect == "binding-public":
            env.target(C).chmod(0o640)
        elif defect == "binding-hardlink":
            (env.registry.parent / "mirror").hardlink_to(env.target(C))
    with TestClient(app, base_url=ORIGIN) as web:
        fail(web.get(MODEL, headers=auth(charlie)), 503, "personal_lane_unavailable")
        assert web.get("/v1/me", headers=auth(env.static_user)).status_code == 200
    if defect == "uninitialized-spool":
        assert (spool / "intake.sqlite3").read_bytes() == b""


@pytest.mark.parametrize("collision", ["endpoint", "credential"])
@pytest.mark.usefixtures("terminals")
def test_two_published_dynamic_lanes_cannot_share_resources(env, collision):
    charlie, delta = env.enroll(C, ready=True), env.enroll(D)
    c, d = env.descriptor(), env.descriptor(D)
    env.publish(C, c)
    with TestClient(env.app(), base_url=ORIGIN) as web:
        assert web.get(MODEL, headers=auth(charlie)).status_code == 200
        if collision == "endpoint":
            d["account"]["storage_url"] = c["account"]["storage_url"].replace("127.0.0.1", "127.1")
        else:
            d["account"]["bindings"][0]["storage_token"] = FRONT_C
        env.publish(D, d)
        # Collision detected before Delta is marked ready or ever accesses its lane.
        fail(web.get(MODEL, headers=auth(charlie)), 503, "personal_lane_unavailable")
        assert env.directory.finish_initialization(D, ready=True)
        fail(web.get(MODEL, headers=auth(delta)), 503, "personal_lane_unavailable")
        env.target(C).unlink()
        # Cannot repurpose a previously loaded assignment's endpoint or bearer.
        fail(web.get(MODEL, headers=auth(delta)), 503, "personal_lane_unavailable")


@pytest.mark.usefixtures("terminals")
def test_cached_lane_rechecks_file_resources_and_current_lifecycle(env, monkeypatch):
    charlie = env.enroll(C, ready=True)
    dto = env.descriptor()
    env.publish(C, dto)
    with TestClient(env.app(), base_url=ORIGIN) as web:
        assert web.get(MODEL, headers=auth(charlie)).status_code == 200
        env.publish(C, b"invalid")
        fail(web.get(MODEL, headers=auth(charlie)), 503, "personal_lane_unavailable")
        env.publish(C, dto)
        assert web.get(MODEL, headers=auth(charlie)).status_code == 200
        profile_dir = Path(dto["model_profile_file"]).parent
        old = profile_dir.rename(profile_dir.with_name("old-profile"))
        private(profile_dir)
        fail(web.get(MODEL, headers=auth(charlie)), 503, "personal_lane_unavailable")
        profile_dir.rmdir()
        old.rename(profile_dir)

        read = AccountDirectory.runtime_status

        def cancel_after_admission(directory, subject):
            env.directory.disable(env.admin, subject=subject, expected_revision=1)
            return read(directory, subject)

        with monkeypatch.context() as patch:
            patch.setattr(AccountDirectory, "runtime_status", cancel_after_admission)
            fail(web.get(MODEL, headers=auth(charlie)), 503, "personal_lane_unavailable")
        fail(web.get(MODEL, headers=auth(charlie)), 401, "unauthenticated")
        env.directory.remove(env.admin, subject=C, expected_revision=2)
        fail(web.get(MODEL, headers=auth(charlie)), 401, "unauthenticated")
        assert env.target(C).is_file() and profile_dir.is_dir()


@pytest.mark.parametrize(
    "defect",
    [
        "no-directory",
        "no-policy",
        "no-allowlist",
        "no-resources",
        "preview",
        "public",
        "private-files",
        "controls",
        "spool",
        "same-root",
        "nested",
        "symlink",
    ],
)
def test_runtime_config_rejects_unsafe_layout(env, defect):
    if defect == "no-directory":
        del env.config["account_directory_file"]
    elif defect == "no-policy":
        del env.config["account_module_settings_directory"]
    elif defect == "no-allowlist":
        del env.config["approved_model_base_urls"]
    elif defect == "no-resources":
        del env.config["managed_runtime_resources_directory"]
    elif defect == "preview":
        env.config["mode"] = "preview"
    elif defect == "public":
        env.resources.chmod(0o755)
    elif defect == "private-files":
        env.config["managed_runtime_directory"] = env.config["account_directory_file"].parent
    elif defect == "controls":
        env.config["managed_runtime_directory"] = env.config["account_module_settings_directory"]
    elif defect == "spool":
        env.config["accounts"][1]["recording_intake_root"] = env.resources / "spool"
    elif defect == "same-root":
        env.config["managed_runtime_resources_directory"] = env.registry
    elif defect == "nested":
        env.config["managed_runtime_resources_directory"] = private(env.registry / "nested")
    else:
        alias = env.registry.parent / "alias"
        alias.symlink_to(env.registry, target_is_directory=True)
        env.config["managed_runtime_directory"] = alias
    with pytest.raises(ValidationError):
        multiuser.MultiuserSettings.model_validate(env.config)


def test_runtime_off_preserves_static_directory_mode(env):
    for key in (
        "managed_runtime_directory",
        "managed_runtime_resources_directory",
        "approved_model_base_urls",
    ):
        del env.config[key]
    with TestClient(env.app(), base_url=ORIGIN) as web:
        assert web.get("/v1/session").json() == {
            "managed_accounts": True,
            "multiuser": True,
            "test_no_auth": False,
        }
        fail(web.get(ACCOUNT_RUNTIME, headers=auth(env.admin)), 404, "not_found")
        assert web.get("/v1/me", headers=auth(env.static_user)).status_code == 200
        fail(web.get("/v1/me", headers=auth(KEY_A)), 401, "unauthenticated")


def test_full_registry_admits_all_subjects_beyond_former_limits(env):
    settings = multiuser.MultiuserSettings.model_validate(env.config)
    registry = dynamic_accounts.DynamicAccounts(env.registry, env.resources, settings.accounts, ())
    dto = env.descriptor()
    for index in range(70):
        name = f"member-{index}"
        dto["account"].update(
            storage_url=f"http://127.0.0.1:{30000 + index}", recording_intake_owner=name
        )
        dto["account"]["bindings"][0].update(
            subject=name, token=f"{index:043d}", storage_token=f"s{index:042d}"
        )
        env.publish(name, dto)
    lanes = registry.view().lanes
    assert len(lanes) == 70
    for name, lane in lanes.items():
        registry.claim(name, lane)
    # The final publication is not silently truncated: a collision with the first
    # publication disqualifies both rather than routing a request across users.
    dto["account"]["storage_url"] = "http://127.0.0.1:30000"
    env.publish("member-69", dto)
    assert set(registry.view().lanes) == set(lanes) - {"member-0", "member-69"}


def test_port_reuse_requires_completed_purge_and_keeps_credentials_isolated(env, monkeypatch):
    first, second = (env.enroll(name, ready=True) for name in (C, D))
    env.publish(C, env.descriptor())
    a, b = ProductionStorage(STORE_C, "i" * 43), ProductionStorage(STORE_D, "j" * 43)
    private_record = new_id()
    a.seed([private_record], "old")
    with TestClient(a.app, base_url=URLS[2]) as old, TestClient(b.app, base_url=URLS[2]) as fresh:
        current = old

        def upstream(settings):
            def wire(req):
                assert str(settings.storage_url) == URLS[2]
                reply = current.request(
                    req.method, str(req.url), headers=req.headers, content=req.content
                )
                return httpx.Response(
                    reply.status_code, headers=reply.headers, content=reply.content
                )

            return Upstream(settings, transport=httpx.MockTransport(wire))

        monkeypatch.setattr("ear_api.app.Upstream", upstream)
        with TestClient(env.app(), base_url=ORIGIN) as web:
            path = f"/v1/records/activity/{private_record}"
            assert web.get(path, headers=auth(first)).status_code == 200
            row = env.directory.request_purge(
                env.admin, subject=C, expected_revision=1, confirm_subject=C
            )
            # Simulate only the host's publication withdrawal and listener handoff.
            # Completing purge needs separate executor integration evidence.
            assert env.target(C).resolve() == env.registry.resolve() / f"{C}.json"
            env.target(C).unlink()
            dto = env.descriptor(D)
            dto["account"]["storage_url"] = URLS[2]
            env.publish(D, dto)
            current = fresh
            fail(web.get(path, headers=auth(second)), 503, "personal_lane_unavailable")
            assert env.directory.finish_purge(
                C, physical=C, expected_revision=row.revision, success=True
            )
            fail(web.get(path, headers=auth(first)), 401, "unauthenticated")
            fail(web.get(path, headers=auth(second)), 404, "not_found")
            payload = {
                "base_url": BASE,
                "expected_revision": 1,
                "model": "synthetic/b",
                "api_key": "fixture",
            }
            assert web.put(MODEL, headers=write_headers(second), json=payload).status_code == 200
            assert web.get(MODEL, headers=auth(second)).json()["model"] == "synthetic/b"
            for historical_key in (FRONT_C, STORE_C):
                fail(web.get("/v1/me", headers=auth(historical_key)), 401, "unauthenticated")


def test_registry_io_failure_does_not_open_managed_authentication(env, monkeypatch):
    app = env.app()
    env.publish(C, env.descriptor())
    env.publish(D, env.descriptor(D))
    with TestClient(app, base_url=ORIGIN) as web:
        read = PrivateSettingsFile.read

        def read_error(file, fd):
            if file.path == env.target(C):
                raise OSError("must not escape")
            return read(file, fd)

        with monkeypatch.context() as patch:
            patch.setattr(PrivateSettingsFile, "read", read_error)
            fail(web.get("/v1/me", headers=auth(env.static_user)), 503, "personal_lane_unavailable")
            fail(web.get("/v1/me", headers=auth(KEY_A)), 401, "unauthenticated")
        assert web.get("/v1/me", headers=auth(env.static_user)).status_code == 200
        fail(web.get("/v1/me", headers=auth(FRONT_C)), 401, "unauthenticated")


def test_runtime_internal_bearer_is_not_issued_by_managed_http(env, monkeypatch):
    env.publish(C, env.descriptor())
    monkeypatch.setattr("ear_api.account_directory.secrets.token_urlsafe", lambda _: FRONT_C)
    with TestClient(env.app(), base_url=ORIGIN) as web:
        fail(
            web.post(
                "/v1/settings/accounts",
                headers=write_headers(env.admin),
                json={"subject": "no-alias"},
            ),
            503,
            "account_directory_unavailable",
        )
        fail(web.get("/v1/me", headers=auth(FRONT_C)), 401, "unauthenticated")


def test_dynamic_resources_reject_an_unexpected_nested_mount(env, monkeypatch):
    charlie = env.enroll(C, ready=True)
    dto = env.descriptor()
    env.publish(C, dto)
    app = env.app()
    read_mounts = dynamic_accounts._mounts
    spool = Path(dto["account"]["recording_intake_root"])

    def nested_mounts():
        mounts = read_mounts()
        mounts[max(mounts) + 1] = interaction_paths._Mount("0:123", Path("/other/spool"), spool)
        return mounts

    monkeypatch.setattr(dynamic_accounts, "_mounts", nested_mounts)
    with TestClient(app, base_url=ORIGIN) as web:
        fail(web.get(MODEL, headers=auth(charlie)), 503, "personal_lane_unavailable")
        assert web.get("/v1/me", headers=auth(env.static_user)).status_code == 200


def test_runtime_resources_cannot_be_a_physical_alias_of_static_spool(env, monkeypatch):
    existing = private(env.resources.parent / "existing-spool")
    env.config["accounts"][1]["recording_intake_root"] = existing
    coordinates = interaction_paths._coordinates

    def alias(path, mounts, **kwargs):
        root, physical = coordinates(path, mounts, **kwargs)
        if path in (env.resources, existing):
            physical = ("0:123", Path("/shared/volume"))
        return root, physical

    monkeypatch.setattr(interaction_paths, "_coordinates", alias)
    with pytest.raises(ValidationError, match="unsafe production settings topology"):
        multiuser.MultiuserSettings.model_validate(env.config)
