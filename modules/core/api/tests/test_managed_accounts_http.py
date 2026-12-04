"""The opt-in HTTP boundary, over synthetic independent Storage apps."""

from pathlib import Path
from threading import get_ident

import httpx
import pytest
from ear_api.account_directory import AccountDirectory
from ear_api.boundary import Boundary
from ear_api.multiuser import MultiuserSettings, create_multiuser_app
from ear_api.upstream import Upstream
from ear_contracts import new_id
from fastapi.testclient import TestClient
from pydantic import ValidationError

from .conftest import ADMIN, STORAGE_ADMIN, STORAGE_USER
from .test_multiuser import KEY_A, KEY_B, ORIGIN, auth
from .test_production_multiuser import (
    GPS_A,
    GPS_B,
    OTHER_STORAGE,
    ProductionStorage,
    production_config,
)

ME = "/v1/me"
ACCOUNTS = "/v1/settings/accounts"
SYSTEM = "/v1/settings/system"
MODEL = "/v1/settings/account-model"
CONTROLS = "/v1/settings/module-controls"
BASE = "https://model.example.invalid/v1"


def private(root: Path) -> Path:
    root.mkdir(mode=0o700)
    return root


def write_headers(token: str) -> dict[str, str]:
    return {**auth(token), "Origin": ORIGIN}


def edit(web, token, subject, action, revision, **data):
    return web.request(
        "PUT" if action == "role" else "POST",
        f"{ACCOUNTS}/{subject}/{action}",
        headers=write_headers(token),
        json={"expected_revision": revision, **data},
    )


def fail(reply, status, code):
    assert reply.status_code == status, reply.text
    assert reply.json() == {"code": code}
    assert reply.headers["cache-control"] == "no-store"


@pytest.fixture
def storage_calls():
    return []


@pytest.fixture
def managed(tmp_path, monkeypatch, request, storage_calls):
    a = ProductionStorage(STORAGE_USER, GPS_A, admin=True)
    b = ProductionStorage(OTHER_STORAGE, GPS_B)
    url_a, url_b = "http://storage-a.invalid", "http://storage-b.invalid"
    config = production_config(url_a, url_b)
    path = private(tmp_path / "accounts") / "accounts.json"
    directory = AccountDirectory(path)
    admin = directory.bootstrap(subject="preview-b")  # Operator is in the other lane.
    user = None
    if getattr(request, "param", True):
        user = directory.create(admin.credential, subject="preview-a").credential.get_secret_value()
    system_model = private(tmp_path / "global") / "model.json"
    system_model.write_text('{"model":"stock/default","revision":1}')
    system_model.chmod(0o600)
    spools = [tmp_path / "spool-a", tmp_path / "spool-b"]
    for lane, spool in zip(config["accounts"], spools, strict=True):
        lane["recording_intake_root"] = spool
        lane["recording_intake_owner"] = lane["bindings"][0]["subject"]
    config["accounts"][0].update(model_settings_file=system_model, max_body_bytes=1024)
    config.update(
        account_directory_file=path,
        account_module_settings_directory=private(tmp_path / "controls"),
        account_model_profile_files={
            subject: private(tmp_path / subject) / "profile.json"
            for subject in ("preview-a", "preview-b")
        },
        approved_model_base_urls=[BASE],
    )
    with TestClient(a.app, base_url=url_a) as left, TestClient(b.app, base_url=url_b) as right:
        wires = {"storage-a.invalid": left, "storage-b.invalid": right}

        def wire(req: httpx.Request) -> httpx.Response:
            storage_calls.append(req.url.host)
            storage = wires[req.url.host]
            reply = storage.request(
                req.method, str(req.url), headers=req.headers, content=req.content
            )
            return httpx.Response(reply.status_code, headers=reply.headers, content=reply.content)

        monkeypatch.setattr(
            "ear_api.app.Upstream", lambda s: Upstream(s, transport=httpx.MockTransport(wire))
        )
        with TestClient(
            create_multiuser_app(MultiuserSettings.model_validate(config)), base_url=ORIGIN
        ) as web:
            yield (
                web,
                admin.credential.get_secret_value(),
                user,
                a,
                b,
                path,
            )


def test_admin_uses_same_bearer_for_own_data_personal_settings_and_explicit_system_aliases(managed):
    web, admin, user, a, b, _ = managed
    assert web.get(ME, headers=auth(admin)).json() == {"subject": "preview-b", "role": "admin"}
    assert web.get(ME, headers=auth(user)).json() == {"subject": "preview-a", "role": "user"}
    assert json_session(web, admin)["account_model_settings"] is True
    shared, private_a = new_id(), new_id()
    a.seed((shared, private_a), "synthetic-a")
    b.seed((shared,), "synthetic-b")
    route = f"/v1/records/activity/{shared}"
    for token, title in ((admin, "synthetic-b-0"), (user, "synthetic-a-0")):
        result = web.get(route, headers={**auth(token), "X-Forwarded-User": "preview-a"})
        assert result.status_code == 200
        assert result.json()["payload"]["title_md"] == title
    fail(web.get(f"/v1/records/activity/{private_a}", headers=auth(admin)), 404, "not_found")
    fail(web.get(route + "?subject=preview-a", headers=auth(admin)), 422, "invalid_input")
    assert {token for _, _, token in a.requests} == {STORAGE_USER}
    assert {token for _, _, token in b.requests} == {OTHER_STORAGE}

    profile = {
        "expected_revision": 1,
        "model": "mine/model",
        "base_url": BASE,
        "api_key": "synthetic-secret",
    }
    reply = web.put(MODEL, headers=write_headers(admin), json=profile)
    assert reply.status_code == 200 and reply.json()["model"] == "mine/model"
    assert profile["api_key"] not in reply.text
    assert web.get(MODEL, headers=auth(user)).json()["configured"] is False
    assert web.get(CONTROLS, headers=auth(admin)).json()["scope"] == "account"
    edit_path = CONTROLS + "/activity_notes"
    assert (
        web.put(
            edit_path, headers=write_headers(admin), json={"expected_revision": 1, "enabled": True}
        ).json()["scope"]
        == "account"
    )
    assert web.get(edit_path, headers=auth(user)).json()["enabled"] is False

    global_controls = SYSTEM + "/module-controls"
    global_model = SYSTEM + "/model"
    for path in (global_controls, global_controls + "/activity_notes", global_model):
        fail(web.get(path, headers=auth(user)), 403, "admin_required")
        fail(web.get(path), 401, "unauthenticated")
    before_b = b.requests.copy()
    assert web.get(global_controls, headers=auth(admin)).json()["scope"] == "global"
    global_edit = global_controls + "/activity_notes"
    assert web.get(global_edit, headers=auth(admin)).json()["ready"] is None
    reply = web.put(
        global_edit, headers=write_headers(admin), json={"expected_revision": 1, "enabled": False}
    )
    assert reply.json()["scope"] == "global" and reply.json()["enabled"] is False
    assert web.get(global_model, headers=auth(admin)).json() == {
        "model": "stock/default",
        "revision": 1,
    }
    assert web.put(
        global_model, headers=write_headers(admin), json={"model": "stock/changed", "revision": 1}
    ).json() == {"model": "stock/changed", "revision": 2}
    assert a.requests[-1] == ("GET", "v1/management/plugins", STORAGE_ADMIN)
    assert b.requests == before_b  # Global calls never hit the managed admin's lane.
    assert web.get(MODEL, headers=auth(admin)).json()["model"] == "mine/model"
    assert web.get(edit_path, headers=auth(admin)).json()["effective_enabled"] is False
    a.upstream_admin = False
    fail(web.get(global_model, headers=auth(admin)), 403, "forbidden")
    assert web.get(MODEL, headers=auth(admin)).status_code == 200
    before_a = a.requests.copy()
    b.revoked.add(OTHER_STORAGE)
    fail(web.get(route, headers=auth(admin)), 401, "unauthenticated")
    assert web.get(ME, headers=auth(admin)).status_code == 200  # Identity, not lane readiness.
    assert a.requests == before_a

    for path in (
        "/v1/settings/model",
        "/v1/settings/modules",
        SYSTEM + "/account-model",
        "/v1/plugins",
        "/v1/module-center",
        "/v1/management/results",
        "/v1/management/history/jobs/known",
    ):
        fail(web.get(path, headers=auth(admin)), 404, "not_found")


def json_session(web, token):
    reply = web.get("/v1/session", headers=auth(token))
    assert reply.status_code == 200
    return reply.json()


def test_issuance_pending_and_sticky_retirement_without_provisioning(managed):
    web, admin, user, a, b, path = managed
    fail(web.get(ACCOUNTS, headers=auth(user)), 403, "admin_required")
    fail(
        web.post(ACCOUNTS, headers=write_headers(user), json={"subject": "pending"}),
        403,
        "admin_required",
    )
    filesystem = set(path.parent.parent.rglob("*"))
    # This name also exists as an internal operator, not an ordinary lane.
    create = web.post(ACCOUNTS, headers=write_headers(admin), json={"subject": "operator"})
    assert create.status_code == 201 and create.headers["cache-control"] == "no-store"
    assert "set-cookie" not in create.headers
    issued = create.json()
    old = issued["credential"]
    assert issued["account"] == {
        "subject": "operator",
        "role": "user",
        "state": "active",
        "revision": 1,
    }
    assert web.get(ME, headers=auth(old)).json() == {"subject": "operator", "role": "user"}
    for route in (
        "/health/ready",
        "/v1/session",
        "/v1/web-views",
        "/v1/settings/navigation",
        "/v1/records/activity",
        "/v1/recording-uploads",
        "/v1/location-uploads",
        MODEL,
        CONTROLS,
    ):
        fail(web.get(route, headers=auth(old)), 503, "personal_lane_unavailable")
    fail(
        web.post("/v1/recording-uploads", headers=write_headers(old), content=b"synthetic"),
        503,
        "personal_lane_unavailable",
    )
    assert set(path.parent.parent.rglob("*")) == filesystem
    fail(edit(web, admin, "preview-b", "disable", 1), 409, "last_active_admin")
    assert edit(web, admin, "operator", "disable", 1).json()["state"] == "disabled"
    fail(web.get(ME, headers=auth(old)), 401, "unauthenticated")
    fail(edit(web, admin, "operator", "reenable", 1), 409, "account_revision_conflict")
    reenable = edit(web, admin, "operator", "reenable", 2)
    assert reenable.status_code == 200 and reenable.headers["cache-control"] == "no-store"
    fresh = reenable.json()["credential"]
    assert fresh != old and web.get(ME, headers=auth(fresh)).status_code == 200
    fail(web.get(ME, headers=auth(old)), 401, "unauthenticated")
    tombstone = edit(web, admin, "operator", "remove", 3)
    assert tombstone.json()["state"] == "removed" and tombstone.json()["revision"] == 4
    fail(web.get(ME, headers=auth(fresh)), 401, "unauthenticated")
    fail(edit(web, admin, "operator", "reenable", 4), 409, "account_state_conflict")
    fail(
        web.post(ACCOUNTS, headers=write_headers(admin), json={"subject": "operator"}),
        409,
        "account_subject_reserved",
    )
    listing = web.get(ACCOUNTS, headers=auth(admin))
    assert listing.json()["accounts"][-1] == tombstone.json()
    for secret in (admin, user, old, fresh, KEY_A, KEY_B, ADMIN, STORAGE_ADMIN):
        assert secret not in listing.text
    assert not a.requests and not b.requests


@pytest.mark.parametrize("managed", [False], indirect=True, ids=["unseeded-personal-subject"])
def test_create_cannot_register_an_unseeded_personal_subject(managed, storage_calls):
    web, admin, _, a, _, path = managed
    a.seed((new_id(),), "historical")
    assert [
        row["subject"] for row in web.get(ACCOUNTS, headers=auth(admin)).json()["accounts"]
    ] == ["preview-b"]
    before = path.read_bytes()

    for role in ("user", "admin"):
        fail(
            web.post(
                ACCOUNTS, headers=write_headers(admin), json={"subject": "preview-a", "role": role}
            ),
            409,
            "account_subject_reserved",
        )
    fail(edit(web, admin, "preview-a", "reenable", 1), 409, "account_recovery_required")
    assert path.read_bytes() == before
    assert web.get(ME, headers=auth(admin)).json() == {"subject": "preview-b", "role": "admin"}
    fail(web.get(ME, headers=auth(KEY_A)), 401, "unauthenticated")
    assert storage_calls == []


def test_prebound_subject_reenable_requires_recovery_without_changing_bearers(
    managed, storage_calls
):
    web, admin, user, _, _, path = managed
    before = path.read_bytes()
    fail(edit(web, admin, "preview-a", "reenable", 1), 409, "account_recovery_required")
    assert path.read_bytes() == before
    assert web.get(ME, headers=auth(user)).json() == {"subject": "preview-a", "role": "user"}

    promoted = edit(web, admin, "preview-a", "role", 1, role="admin")
    assert promoted.status_code == 200 and promoted.json()["role"] == "admin"
    disabled = edit(web, admin, "preview-a", "disable", 2)
    assert disabled.status_code == 200 and disabled.json()["state"] == "disabled"
    fail(web.get(ME, headers=auth(user)), 401, "unauthenticated")
    before = path.read_bytes()
    fail(edit(web, admin, "preview-a", "reenable", 3), 409, "account_recovery_required")
    assert path.read_bytes() == before
    fail(web.get(ME, headers=auth(user)), 401, "unauthenticated")
    assert web.get(ME, headers=auth(admin)).json() == {"subject": "preview-b", "role": "admin"}

    removed = edit(web, admin, "preview-a", "remove", 3)
    assert removed.status_code == 200 and removed.json()["state"] == "removed"
    assert storage_calls == []


def test_demotion_between_admission_and_mutation_is_rechecked_under_directory_lock(
    managed, monkeypatch
):
    web, admin, user, *_ = managed
    assert edit(web, admin, "preview-a", "role", 1, role="admin").status_code == 200
    original = AccountDirectory.create
    authenticate = AccountDirectory.authenticate
    boundary = Boundary._prepare
    loop_threads = []
    auth_threads = []
    write_threads = []

    def inspect_authenticate(directory, bearer):
        auth_threads.append(get_ident())
        return authenticate(directory, bearer)

    async def inspect_boundary(self, scope, receive):
        if scope["path"] == ACCOUNTS:
            loop_threads.append(get_ident())
        return await boundary(self, scope, receive)

    def after_admission(directory, bearer, **kwargs):
        write_threads.append(get_ident())
        directory.set_role(user, subject="preview-b", role="user", expected_revision=1)
        return original(directory, bearer, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Boundary, "_prepare", inspect_boundary)
        patch.setattr(AccountDirectory, "authenticate", inspect_authenticate)
        patch.setattr(AccountDirectory, "create", after_admission)
        denied = web.post(ACCOUNTS, headers=write_headers(admin), json={"subject": "not-created"})
        fail(denied, 403, "admin_required")
    assert len(loop_threads) == len(auth_threads) == len(write_threads) == 1
    assert loop_threads != auth_threads and loop_threads != write_threads
    assert web.get(ME, headers=auth(admin)).json()["role"] == "user"
    fail(web.get(SYSTEM + "/model", headers=auth(admin)), 403, "admin_required")
    fail(web.get(ACCOUNTS, headers=auth(admin)), 403, "admin_required")
    assert web.get(CONTROLS, headers=auth(admin)).json()["scope"] == "account"
    assert {row["subject"] for row in web.get(ACCOUNTS, headers=auth(user)).json()["accounts"]} == {
        "preview-a",
        "preview-b",
    }


def test_exact_boundary_and_directory_failure_never_fall_back(managed, monkeypatch):
    web, admin, _, a, b, path = managed
    h = write_headers(admin)
    for headers, code in (
        (auth(admin), "origin_required"),
        (h | {"Origin": ORIGIN + "/"}, "cross_origin_denied"),
        (h | {"Sec-Fetch-Site": "same-site"}, "cross_origin_denied"),
        (h | {"Host": "localhost:18286", "X-Forwarded-Host": "127.0.0.1:18286"}, "host_denied"),
        ([*h.items(), ("origin", ORIGIN)], "cross_origin_denied"),
    ):
        fail(web.post(ACCOUNTS, headers=headers, json={"subject": "never"}), 403, code)
    fail(
        web.get(ME, headers=[*h.items(), ("authorization", h["Authorization"])]),
        401,
        "unauthenticated",
    )
    fail(web.get(ME, headers=auth(admin), params={"subject": "preview-a"}), 422, "invalid_input")
    fail(web.request("GET", ACCOUNTS, headers=h, json={}), 422, "invalid_input")
    fail(web.post(ACCOUNTS, headers=h, data={"subject": "unused"}), 415, "json_required")
    fail(web.post(ACCOUNTS, headers=h, json={"subject": "a" * 1024}), 413, "body_too_large")
    fail(
        web.post(ACCOUNTS, headers=h | {"Content-Encoding": "gzip"}, json={}),
        415,
        "encoding_not_supported",
    )
    fail(
        web.post(ACCOUNTS, headers=h, json={"subject": "no", "authorization": admin}),
        422,
        "invalid_input",
    )
    fail(
        web.post(
            ACCOUNTS,
            headers=h | {"Content-Type": "application/json"},
            content=b'{"subject":"one","subject":"two"}',
        ),
        422,
        "invalid_input",
    )
    fail(edit(web, admin, "preview-a", "disable", True), 422, "invalid_input")

    prepare = Boundary._prepare
    ingress = []

    async def inspect(self, scope, receive):
        ingress.append(dict(scope["headers"]))
        return await prepare(self, scope, receive)

    with monkeypatch.context() as patch:
        patch.setattr(Boundary, "_prepare", inspect)
        injected = {**auth(admin), "Cookie": f"token={admin}", "X-Authenticated-User": "preview-a"}
        assert web.get("/health/live", headers=injected).status_code == 200
        assert b"authorization" not in ingress[-1]
        assert web.get("/v1/session", headers=injected).status_code == 200
        assert ingress[-1][b"authorization"] == f"Bearer {KEY_B}".encode()
        assert not {b"cookie", b"x-authenticated-user"} & ingress[-1].keys()
    calls = a.requests.copy(), b.requests.copy()
    for token in (ADMIN, KEY_A, KEY_B, STORAGE_ADMIN, STORAGE_USER):
        for target in (ME, "/v1/session", SYSTEM + "/model", "/v1/records/activity"):
            fail(web.get(target, headers=auth(token)), 401, "unauthenticated")
    fail(web.get(ME, headers={"Cookie": f"bearer={admin}"}), 401, "unauthenticated")
    path.write_text(f"invalid directory content {admin}")
    for target in (ME, ACCOUNTS, "/v1/records/activity", SYSTEM + "/model", "/v1/session"):
        fail(web.get(target, headers=auth(admin)), 503, "account_directory_unavailable")
        fail(web.get(target, headers=auth(KEY_B)), 401, "unauthenticated")
    assert web.get("/v1/session").json() == {
        "multiuser": True,
        "managed_accounts": True,
        "test_no_auth": False,
    }
    assert (a.requests, b.requests) == calls
    path.unlink()
    fail(web.get(ME, headers=auth(admin)), 503, "account_directory_unavailable")
    assert list(path.parent.iterdir()) == [path.with_name(path.name + ".initialized")]


@pytest.mark.parametrize(
    "case",
    [
        "preview",
        "relative",
        "permissions",
        "missing",
        "symlink",
        "file-symlink",
        "spool",
        "static",
        "model",
        "profiles",
        "controls",
        "untrusted-ancestor",
    ],
)
def test_directory_parent_is_trusted_and_disjoint(tmp_path, case):
    config = production_config()
    root = private(tmp_path / "managed")
    path = root / "directory.json"
    config["account_directory_file"] = path
    a, b = config["accounts"]
    if case == "preview":
        config = {**config, "mode": "preview"}
        a["bindings"].pop()
    elif case == "relative":
        config["account_directory_file"] = Path("relative/accounts.json")
    elif case == "permissions":
        root.chmod(0o750)
    elif case == "missing":
        root.rmdir()
    elif case == "symlink":
        link = tmp_path / "linked"
        link.symlink_to(root)
        config["account_directory_file"] = link / path.name
    elif case == "file-symlink":
        path.symlink_to(tmp_path / "not-here")
    elif case == "spool":
        b["recording_intake_root"] = root / "spool"
    elif case == "static":
        a["static_dir"] = b["static_dir"] = tmp_path
    elif case == "model":
        a["model_settings_file"] = root / "model.json"
    elif case == "profiles":
        config.update(
            account_model_profile_files={"preview-b": root / "model"},
            approved_model_base_urls=[BASE],
        )
    elif case == "controls":
        config["account_module_settings_directory"] = root
    else:
        untrusted = private(tmp_path / "untrusted")
        untrusted.chmod(0o777)
        config["account_directory_file"] = private(untrusted / "sub") / path.name
    with pytest.raises(ValidationError):
        MultiuserSettings.model_validate(config)


def test_system_settings_do_not_exist_without_a_configured_map(tmp_path):
    config = production_config()
    config["accounts"][0]["bindings"].pop()
    config["account_module_settings_directory"] = private(tmp_path / "controls")
    path = private(tmp_path / "directory") / "directory.json"
    config["account_directory_file"] = path
    with TestClient(
        create_multiuser_app(MultiuserSettings.model_validate(config)), base_url=ORIGIN
    ) as web:
        assert not list(path.parent.iterdir())  # Startup never bootstraps.
        fail(web.get(ME, headers=auth("X" * 43)), 503, "account_directory_unavailable")
        admin = AccountDirectory(path).bootstrap(subject="pending").credential.get_secret_value()
        assert web.get(ME, headers=auth(admin)).json() == {"subject": "pending", "role": "admin"}
        for route in ("/model", "/module-controls", "/module-controls/activity_notes"):
            fail(web.get(SYSTEM + route, headers=auth(admin)), 404, "not_found")
        fail(web.get(SYSTEM + "/model", headers=auth(KEY_A)), 404, "not_found")
        assert web.get(ACCOUNTS, headers=auth(admin)).status_code == 200
