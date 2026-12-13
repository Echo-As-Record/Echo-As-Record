"""Fresh managed server: synthetic AccountDirectory/ASGI, no static data accounts."""

from pathlib import Path

import pytest
from ear_api import dynamic_accounts, multiuser
from ear_api.account_directory import AccountDirectory
from ear_api.managed_accounts_http import ACCOUNT_RUNTIME
from ear_contracts import new_id
from fastapi.testclient import TestClient
from pydantic import ValidationError

from .test_dynamic_accounts import C, Environment
from .test_dynamic_accounts import terminals as terminals
from .test_managed_accounts_http import BASE, MODEL, fail, private, write_headers
from .test_multiuser import ORIGIN, auth


@pytest.fixture
def fresh_env(tmp_path: Path) -> Environment:
    path = private(tmp_path / "identity") / "accounts.json"
    directory = AccountDirectory(path)
    admin = directory.bootstrap(subject="operator").credential.get_secret_value()
    registry, resources = private(tmp_path / "registry"), private(tmp_path / "resources")
    config = {
        "mode": "production",
        "managed_accounts_only": True,
        "accounts": [],
        "server": {"public_origin": ORIGIN},
        "account_directory_file": path,
        "managed_runtime_directory": registry,
        "managed_runtime_resources_directory": resources,
        "account_module_settings_directory": private(tmp_path / "controls"),
        "approved_model_base_urls": [BASE],
    }
    return Environment(config, directory, admin, "", registry, resources)


def test_empty_accounts_have_only_unbound_presentation(fresh_env):
    settings = multiuser.MultiuserSettings.model_validate(fresh_env.config)
    assert settings.accounts == ()
    neutral = settings.presentation_settings()
    assert neutral.bindings == () and neutral.public_origin == ORIGIN
    assert not neutral.test_no_auth and neutral.model_settings_file is None
    assert neutral.recording_intake_root is None
    assert settings.server is not None
    with pytest.raises(ValueError, match="explicit unbound server"):
        dynamic_accounts.DynamicAccounts(fresh_env.registry, fresh_env.resources, (), ())


@pytest.mark.parametrize(
    "field",
    [
        "managed_accounts_only",
        "server",
        "account_directory_file",
        "managed_runtime_directory",
        "managed_runtime_resources_directory",
        "account_module_settings_directory",
        "approved_model_base_urls",
    ],
)
def test_empty_requires_explicit_opt_in_server_and_complete_runtime(fresh_env, field):
    fresh_env.config.pop(field)
    with pytest.raises(ValidationError):
        multiuser.MultiuserSettings.model_validate(fresh_env.config)


@pytest.mark.parametrize(
    "change",
    [
        {"mode": "preview"},
        {"managed_accounts_only": False},
        {"managed_accounts_only": "true"},
        {"managed_accounts_only": 1},
        {"approved_model_base_urls": []},
        {"account_models_disabled": True},  # Cannot coexist with approved destinations.
        {"account_models_disabled": 1, "approved_model_base_urls": []},
        {"account_models_disabled": "true", "approved_model_base_urls": []},
        {"account_models_disabled": False, "approved_model_base_urls": []},
        {"allow_public_https": 1},
        {"allow_public_https": "true"},
        {
            "allow_public_https": True,
            "account_models_disabled": True,
            "approved_model_base_urls": [],
        },
        {"account_model_profile_files": {}},
        {"server": {}},
        {"server": {"public_origin": "http://external.invalid:18186"}},
        {"server": {"public_origin": "http://127.0.0.1:18186/path"}},
        {"server": {"public_origin": "http://user:pass@127.0.0.1:18186"}},
        {"server": {"public_origin": "http://127.0.0.1:18186?x=1"}},
        {"server": {"public_origin": ORIGIN, "test_no_auth": True}},
        {"server": {"public_origin": ORIGIN, "bindings": []}},
    ],
)
def test_managed_only_invalid_or_ambiguous_config_is_closed(fresh_env, change):
    with pytest.raises(ValidationError):
        multiuser.MultiuserSettings.model_validate(fresh_env.config | change)


def test_no_models_requires_explicit_empty_allowlist(fresh_env):
    cfg = fresh_env.config | {"account_models_disabled": True}
    del cfg["approved_model_base_urls"]
    with pytest.raises(ValidationError):
        multiuser.MultiuserSettings.model_validate(cfg)


@pytest.mark.parametrize("approved", [[], [BASE]])
def test_managed_public_mode_projects_explicit_grant_to_own_profile(fresh_env, terminals, approved):
    env = fresh_env
    env.config.update(allow_public_https=True, approved_model_base_urls=approved)
    user = env.enroll(C, ready=True)
    env.publish(C, env.descriptor())
    with TestClient(env.app(), base_url=ORIGIN) as web:
        assert web.get(MODEL, headers=auth(user)).json()["allow_public_https"] is True
        for i, base in enumerate([*approved, "https://model-a.example.com/v1"]):
            reply = web.put(
                MODEL,
                headers=write_headers(user),
                json={
                    "expected_revision": i + 1,
                    "base_url": base,
                    "model": "fixture",
                    "api_key": "secret-01234",
                },
            )
            assert reply.status_code == 200 and reply.json()["base_url"] == base
            assert "secret-01234" not in reply.text


def test_full_managed_account_with_no_approved_models(fresh_env, terminals):
    env = fresh_env
    env.config.update(account_models_disabled=True, approved_model_base_urls=[])
    user = env.enroll(C, ready=True)
    dto = env.descriptor()
    env.publish(C, dto)
    profile = Path(dto["model_profile_file"])
    with TestClient(env.app(), base_url=ORIGIN) as web:
        assert web.get("/v1/session").json()["managed_account_runtime"] is True
        assert web.get(MODEL, headers=auth(user)).json() == {
            "configured": False,
            "has_api_key": False,
            "base_url": None,
            "model": None,
            "revision": 1,
            "approved_base_urls": [],
        }
        fail(
            web.put(
                MODEL,
                headers=write_headers(user),
                json={"expected_revision": 1, "base_url": BASE, "model": "mine", "api_key": "key"},
            ),
            422,
            "account_model_base_not_approved",
        )
        assert not profile.exists()
        # A prior private credential is not an approval and cannot select a destination.
        profile.write_text(
            '{"base_url":"https://previous.invalid","model":"old-model",'
            '"api_key":"old-credential","revision":2}'
        )
        profile.chmod(0o600)
        stale = web.get(MODEL, headers=auth(user))
        assert stale.json() == {
            "configured": False,
            "has_api_key": True,
            "base_url": None,
            "model": None,
            "revision": 2,
            "approved_base_urls": [],
        }
        assert "old-credential" not in stale.text
        assert web.get("/v1/settings/system/model", headers=auth(env.admin)).json() == {
            "mode": "account"
        }


def test_static_mode_keeps_minimum_and_cannot_mix_server(fresh_env):
    from .test_multiuser import configuration

    original = configuration()
    assert len(multiuser.MultiuserSettings.model_validate(original).accounts) == 2
    for change in (
        {"accounts": []},
        {"accounts": original["accounts"][:1]},
        {"server": {"public_origin": ORIGIN}},
        {"managed_accounts_only": True},
        {"account_models_disabled": True, "approved_model_base_urls": []},
    ):
        with pytest.raises(ValidationError):
            multiuser.MultiuserSettings.model_validate(original | change)
    with pytest.raises(ValidationError):
        multiuser.MultiuserSettings.model_validate(
            fresh_env.config | {"accounts": original["accounts"]}
        )


def test_bootstrap_admin_creates_first_dynamic_lane_default_off_no_model_fallback(
    fresh_env, terminals
):
    env = fresh_env
    record = new_id()
    terminals[2].seed([record], "fresh-only")
    route = f"/v1/records/activity/{record}"
    with TestClient(env.app(), base_url=ORIGIN) as web:
        assert web.get("/health/live").status_code == 200
        assert web.get("/results/").status_code == 200
        assert web.get("/v1/session").json()["managed_account_runtime"] is True
        fail(web.get(route), 401, "unauthenticated")
        assert web.get("/v1/me", headers=auth(env.admin)).json() == {
            "subject": "operator",
            "role": "admin",
        }
        fail(web.get(route, headers=auth(env.admin)), 503, "personal_lane_unavailable")
        issued = web.post(
            "/v1/settings/accounts", headers=write_headers(env.admin), json={"subject": C}
        )
        assert issued.status_code == 201
        token = issued.json()["credential"]
        pending = web.post(ACCOUNT_RUNTIME, headers=write_headers(token), json={})
        assert pending.status_code == 202 and pending.json() == {"state": "pending"}
        dto = env.descriptor()
        env.publish(C, dto)
        fail(web.get(route, headers=auth(token)), 503, "personal_lane_unavailable")
        assert env.directory.finish_initialization(C, ready=True)
        assert web.get(route, headers=auth(token)).json()["payload"]["title_md"] == "fresh-only-0"
        assert web.get(MODEL, headers=auth(token)).json()["configured"] is False
        assert not Path(dto["model_profile_file"]).exists()
        assert not web.get(
            "/v1/settings/module-controls/recording_upload", headers=auth(token)
        ).json()["enabled"]
        assert "recording_upload" not in web.get("/v1/session", headers=auth(token)).json()
        for binding in dto["account"]["bindings"]:
            for key in ("token", "storage_token"):
                fail(web.get(route, headers=auth(binding[key])), 401, "unauthenticated")
        fail(web.get(route, headers=auth(env.admin)), 503, "personal_lane_unavailable")
    assert all(not terminal.requests for terminal in (terminals[0], terminals[1], terminals[3]))


def test_managed_only_system_controls_are_global_and_durable(fresh_env, terminals):
    env = fresh_env
    user = env.enroll(C, ready=True)
    env.publish(C, env.descriptor())
    base = "/v1/settings/system/module-controls"
    path = base + "/recording_upload"
    personal = "/v1/settings/module-controls/recording_upload"
    write = write_headers(env.admin)
    with TestClient(env.app(), base_url=ORIGIN) as web:
        rows = web.get(base, headers=auth(env.admin)).json()
        assert rows["scope"] == "global"
        assert any(x["id"] == "recording_upload" and x["has_fields"] for x in rows["modules"])
        config = web.get(path, headers=auth(env.admin)).json()
        assert config["effective_enabled"] is None and config["ready"] is None
        assert config["values"] == {
            "moss_device": "cuda",
            "ecapa_device": "cpu",
            "panns_device": "cpu",
            "resident": True,
            "split_threshold": 1.0,
            "auto_process": True,
            "speech_enabled": True,
            "ambient_enabled": True,
            "speech_auto_process": True,
            "ambient_auto_process": True,
            "dynamic_tokens": True,
            "tokens_per_second": 32,
            "max_new_tokens": 2048,
        }
        inner = web.put(
            personal, headers=write_headers(user), json={"enabled": True, "expected_revision": 1}
        ).json()
        assert inner["enabled"] and inner["effective_enabled"] and not inner["fields"]
        change = {
            "enabled": False,
            "expected_revision": config["revision"],
            "values": config["values"]
            | {"moss_device": "cpu", "speech_enabled": False, "ambient_auto_process": False},
        }
        fail(web.get(base), 401, "unauthenticated")
        fail(web.get(path, headers=auth(user)), 403, "admin_required")
        fail(web.put(path, headers=write_headers(user), json=change), 403, "admin_required")
        fail(web.put(path, headers=auth(env.admin), json=change), 403, "origin_required")
        fail(web.put(path, headers=write, json=change | {"subject": C}), 422, "invalid_input")
        changed = web.put(path, headers=write, json=change).json()
        assert changed["revision"] == config["revision"] + 1
        assert changed["values"] == change["values"]
        fail(web.put(path, headers=write, json=change), 409, "module_revision_conflict")
    # A new server instance observes the same global ceiling; the account's own
    # preference, revision and settings are untouched, not recopied from global.
    with TestClient(env.app(), base_url=ORIGIN) as web:
        assert web.get(path, headers=auth(env.admin)).json() == changed
        own = web.get(personal, headers=auth(user)).json()
        assert own["enabled"] and not own["effective_enabled"]
        assert own["revision"] == inner["revision"] and own["values"] == {}


def test_managed_only_model_reports_account_mode_without_shared_fallback(fresh_env):
    env = fresh_env
    user = env.directory.create(env.admin, subject=C).credential.get_secret_value()
    model = "/v1/settings/system/model"
    with TestClient(env.app(), base_url=ORIGIN) as web:
        fail(web.get(model), 401, "unauthenticated")
        fail(web.get(model, headers=auth(user)), 403, "admin_required")
        assert web.get(model, headers=auth(env.admin)).json() == {"mode": "account"}
        fail(web.get(model, params={"subject": C}, headers=auth(env.admin)), 422, "invalid_input")
        fail(
            web.put(model, headers=write_headers(env.admin), json={"revision": 1, "model": "fake"}),
            404,
            "not_found",
        )
        fail(web.get(MODEL, headers=auth(env.admin)), 503, "personal_lane_unavailable")
    assert not list(env.resources.iterdir())
