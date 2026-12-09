"""Regression tests for the private v1 compatibility adapter, not a public API."""

import pytest
from ear_api import module_access_v1, module_worker, multiuser
from ear_api.dynamic_accounts import UNAVAILABLE, DynamicAccounts
from ear_api.multiuser import MultiuserSettings
from fastapi.testclient import TestClient
from pydantic import ValidationError

from .test_dynamic_accounts import C, D
from .test_dynamic_accounts import env as env
from .test_dynamic_accounts import terminals as terminals
from .test_managed_extensions import PERMIT, PROC, setup
from .test_multiuser import ORIGIN, auth


def test_legacy_imports_and_deployment_keys_remain_usable(env, tmp_path):
    setup(env, tmp_path)
    config = MultiuserSettings.model_validate(env.config)
    assert multiuser.ManagedModuleWorker is module_access_v1.ManagedModuleWorker
    assert multiuser.InteractionWorker is module_worker.InteractionWorker
    assert multiuser.WORKER_PATHS == module_worker.WORKER_PATHS
    assert multiuser._claim_ticket is module_access_v1._claim_ticket
    assert not hasattr(multiuser, "_managed_endpoint")
    for name in ("managed_module_workers", "interaction_workers"):
        assert name in config.model_dump()
    assert MultiuserSettings.model_validate(config.model_dump()) == config
    assert config.settings_readers(C) == config.settings_workers(C) == {PROC}
    assert not config.settings_readers(D)
    with pytest.raises(ValidationError, match="distinct scheduler"):
        MultiuserSettings.model_validate(
            env.config | {"managed_module_workers": env.config["managed_module_workers"][:1]}
        )


def test_exact_paths_and_credentials_never_fall_back_to_user_auth(env, terminals, tmp_path):
    setup(env, tmp_path)
    login = env.enroll(C, ready=True)
    env.publish(C, env.descriptor(C))
    token = "Z" * 43
    with TestClient(env.app(), base_url=ORIGIN) as web:
        for path in (PERMIT, "/v1/module-worker/settings", *module_worker.WORKER_PATHS):
            assert web.get(path, headers=auth(login)).status_code == 401
            repeated = [("Authorization", "Bearer " + t) for t in (token, login)]
            assert web.get(path, headers=repeated).status_code == 401
        assert web.get(PERMIT, headers=auth(token)).json() == {
            "subject": C,
            "module_id": PROC,
            "enabled": False,
        }
        assert web.get(PERMIT.replace("permit", "%70ermit"), headers=auth(token)).status_code == 422
        assert web.get(PERMIT + "?subject=" + D, headers=auth(token)).status_code == 422
        assert web.get("/v1/me", headers=auth(token)).status_code == 401
        assert web.get("/v1/module-worker/settings", headers=auth(token)).json() == {
            "code": "module_worker_not_permitted"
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
