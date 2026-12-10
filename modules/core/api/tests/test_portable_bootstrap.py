"""Portable installers share identity provisioning; they do not fabricate runtime state."""

import json
from pathlib import Path

import pytest
from ear_api.account_directory import AccountDirectory
from ear_api.directory_primitives import GatewayError
from ear_api.multiuser import MultiuserSettings, create_multiuser_app
from ear_api.portable_bootstrap import initialize
from starlette.testclient import TestClient

ORIGIN = "http://127.0.0.1:18186"


def layout(root: Path):
    for name in ("data", "config", "handoff"):
        (root / name).mkdir(mode=0o700, parents=True)
    return root / "data", root / "config/api.json", root / "handoff/owner.json", 18186


def test_portable_identity_only(tmp_path):
    args = layout(tmp_path)
    data, config, handoff, _ = args
    initialize(*args)
    assert handoff.stat().st_mode & 0o777 == 0o600
    token = json.loads(handoff.read_text())["credential"]
    document = json.loads(config.read_text())
    assert token not in config.read_text()
    assert token not in Path(document["account_directory_file"]).read_text()
    settings = MultiuserSettings.model_validate(document)
    with TestClient(create_multiuser_app(settings), base_url=ORIGIN) as web:
        assert web.get("/results/").status_code == 200
        caps = web.get("/v1/session").json()
        assert caps["managed_accounts"] and not caps.get("managed_account_runtime")
        assert web.get("/v1/me").status_code == 401
        create = "/v1/settings/accounts"
        headers = {"Authorization": f"Bearer {token}"}
        assert web.post(create, headers=headers, json={"subject": "demo"}).status_code == 403
        admin = headers | {"Origin": ORIGIN}
        reply = web.post(create, headers=admin, json={"subject": "demo"})
        assert reply.status_code == 201
        user = {"Authorization": "Bearer " + reply.json()["credential"], "Origin": ORIGIN}
        assert web.get("/v1/me", headers=user).json() == {"role": "user", "subject": "demo"}
        assert web.get(create, headers=user).status_code == 403
        assert web.post("/v1/settings/account-runtime", headers=user, json={}).status_code == 404
        assert web.get("/v1/session", headers=user).status_code == 503
    directory = AccountDirectory(data / "identity/accounts.json")
    assert directory.pending_initializations() == ()
    handoff.unlink()  # operator has moved it to private storage
    initialize(*args)
    assert not handoff.exists() and len(directory.list_accounts(token)) == 2
    with pytest.raises(ValueError):
        initialize(data, config, handoff, 18187)
    # Unconfigured existing modes must not become directory-only by default.
    with pytest.raises(ValueError):
        MultiuserSettings.model_validate(document | {"account_directory_only": False})
    with pytest.raises(ValueError):
        MultiuserSettings.model_validate(document | {"managed_runtime_directory": data})


@pytest.mark.parametrize("damage", ["identity", "config", "partial", "foreign"])
def test_never_resets_partial_installation(tmp_path, damage):
    args = layout(tmp_path / "first")
    data, config, handoff, port = args
    if damage == "partial":
        config.write_text("{}")
    else:
        initialize(*args)
    if damage == "identity":
        (data / "identity/accounts.json").unlink()
    elif damage == "config":
        config.unlink()
    elif damage == "foreign":
        other = layout(tmp_path / "second")
        initialize(*other)
        handoff = other[2]
    previous = handoff.read_bytes() if handoff.exists() else None
    with pytest.raises((ValueError, GatewayError)):
        initialize(data, config, handoff, port)
    assert (handoff.read_bytes() if handoff.exists() else None) == previous


def test_rejects_alias_or_public_roots_before_issuance(tmp_path):
    data, config, handoff, port = layout(tmp_path)
    with pytest.raises(ValueError):
        initialize(data, config, config.parent / "owner.json", port)
    handoff.parent.chmod(0o755)
    with pytest.raises(ValueError):
        initialize(data, config, handoff, port)
    assert not list(data.iterdir())
