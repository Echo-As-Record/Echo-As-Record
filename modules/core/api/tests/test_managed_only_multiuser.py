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


def test_static_mode_keeps_minimum_and_cannot_mix_server(fresh_env):
    from .test_multiuser import configuration

    original = configuration()
    assert len(multiuser.MultiuserSettings.model_validate(original).accounts) == 2
    for change in (
        {"accounts": []},
        {"accounts": original["accounts"][:1]},
        {"server": {"public_origin": ORIGIN}},
        {"managed_accounts_only": True},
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
