"""Private task bindings, legacy rejection and resource fences."""

from importlib.util import find_spec
from inspect import signature

import pytest
from ear_api import multiuser
from ear_api.account_module_controls import AccountModuleControls
from ear_api.dynamic_accounts import UNAVAILABLE, DynamicAccounts
from ear_api.multiuser import MultiuserSettings
from fastapi.testclient import TestClient
from pydantic import ValidationError

from .test_dynamic_accounts import C, D
from .test_dynamic_accounts import env as env
from .test_dynamic_accounts import terminals as terminals
from .test_managed_extensions import PERMIT, PROC, setup
from .test_multiuser import ORIGIN, auth


def test_no_old_imports_or_aliases():
    for module in ("ear_api.module_access_v1", "ear_api.module_worker"):
        assert find_spec(module) is None
    for name in (
        "ManagedModuleWorker",
        "InteractionWorker",
        "WORKER_PATHS",
        "validate_worker_provisioning",
        "worker_endpoint",
        "_claim_ticket",
    ):
        assert not hasattr(multiuser, name)
    assert not hasattr(MultiuserSettings, "settings_workers")
    assert "settings_workers" not in signature(AccountModuleControls).parameters


def test_only_task_caller_bindings_are_accepted(env, tmp_path):
    setup(env, tmp_path)
    config = MultiuserSettings.model_validate(env.config)
    for name in ("managed_module_workers", "interaction_workers"):
        assert name not in config.model_dump()
        for value in ([], env.config["managed_module_callers"]):
            with pytest.raises(ValidationError, match="extra_forbidden") as error:
                MultiuserSettings.model_validate(env.config | {name: value})
            assert "Z" * 43 not in str(error.value)
    assert MultiuserSettings.model_validate(config.model_dump()) == config
    assert config.settings_readers(C) == {PROC}
    assert not config.settings_readers(D)
    with pytest.raises(ValidationError, match="distinct scheduler"):
        MultiuserSettings.model_validate(
            env.config | {"managed_module_callers": env.config["managed_module_callers"][:1]}
        )


def test_exact_paths_and_credentials_never_fall_back_to_user_auth(env, terminals, tmp_path):
    setup(env, tmp_path)
    login = env.enroll(C, ready=True)
    env.publish(C, env.descriptor(C))
    token = "Z" * 43
    with TestClient(env.app(), base_url=ORIGIN) as web:
        for path in (
            PERMIT,
            "/v1/module-tasks/settings",
            "/v1/module-tasks/claim",
            "/v1/module-tasks/complete",
        ):
            assert web.get(path, headers=auth(login)).status_code == 401
            repeated = [("Authorization", "Bearer " + t) for t in (token, login)]
            assert web.get(path, headers=repeated).status_code == 401
        for action in ("permit", "settings", "claim", "complete"):
            method = "POST" if action in {"claim", "complete"} else "GET"
            for key in (login, token):
                reply = web.request(method, "/v1/module-worker/" + action, headers=auth(key))
                assert reply.status_code in {401, 404}
                assert reply.json() in ({"code": "unauthenticated"}, {"code": "not_found"})
                assert key not in repr(reply.headers)
        assert web.get(PERMIT, headers=auth(token)).json() == {
            "subject": C,
            "module_id": PROC,
            "enabled": False,
        }
        assert web.get(PERMIT.replace("permit", "%70ermit"), headers=auth(token)).status_code == 422
        assert web.get(PERMIT + "?subject=" + D, headers=auth(token)).status_code == 422
        assert web.get("/v1/me", headers=auth(token)).status_code == 401
        assert web.get("/v1/module-tasks/settings", headers=auth(token)).json() == {
            "code": "module_caller_not_permitted"
        }


def test_module_and_personal_admission_share_resource_fence(env, terminals, tmp_path, monkeypatch):
    setup(env, tmp_path)
    login = env.enroll(C, ready=True)
    env.publish(C, env.descriptor(C))
    with TestClient(env.app(), base_url=ORIGIN) as web:
        assert web.get(PERMIT, headers=auth("Q" * 43)).status_code == 200
        validate = DynamicAccounts.validate_resources

        def changed(*args, **kwargs):
            # Simulate a mismatched generation after private admission but before
            # loading the personal app. Neither route may adopt this new binding.
            return (*validate(*args, **kwargs), (99, 99, 99))

        monkeypatch.setattr(DynamicAccounts, "validate_resources", changed)
        for path, key in (("/v1/settings/module-controls", login), (PERMIT, "Z" * 43)):
            result = web.get(path, headers=auth(key))
            assert result.status_code == 503
            assert result.json() == {"code": UNAVAILABLE}
