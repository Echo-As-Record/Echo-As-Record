"""Account model clear through the production API and private gateway profile."""

from __future__ import annotations

import json
import logging
import socket
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from threading import Barrier
from typing import Any

import httpx
import pytest
from ear_api.account_model_settings import (
    ACCOUNT_MODEL,
    AccountModelSettings,
    parse_account_model_change,
)
from ear_api.models import MAX_REVISION
from ear_api.multiuser import MultiuserSettings, create_multiuser_app
from ear_api.upstream import GatewayError, Upstream
from ear_contracts import new_id
from ear_llm_gateway import CallRequest, Gateway
from ear_llm_gateway.account_profile import AccountProfileProvider
from ear_llm_gateway.journal import Journal
from ear_llm_gateway.models import GatewayError as ModelGatewayError
from ear_storage_client import MemoryStorage
from fastapi.testclient import TestClient

from .conftest import ADMIN, STORAGE_USER
from .test_multiuser import KEY_A, KEY_B, ORIGIN, auth
from .test_production_multiuser import (
    GPS_A,
    GPS_B,
    OTHER_STORAGE,
    ProductionStorage,
    production_config,
)

BASE = "https://synthetic.example.invalid/v1"
OLD_KEY = "synthetic-old-credential"
NEW_KEY = "synthetic-new-credential"
SETUP = {"base_url": BASE, "model": "synthetic/model", "api_key": OLD_KEY}


def empty(revision):
    return {
        "revision": revision,
        "configured": False,
        "base_url": None,
        "model": None,
        "has_api_key": False,
        "approved_base_urls": [BASE],
    }


def put(web, payload, key=KEY_A, *, path=ACCOUNT_MODEL):
    return web.put(path, headers={**auth(key), "Origin": ORIGIN}, json=payload)


@pytest.fixture
def model_api(tmp_path, monkeypatch, request):
    def no_network(*_args, **_kwargs):
        pytest.fail("real network must not be used")

    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)

    owner = ProductionStorage(STORAGE_USER, GPS_A, admin=True)
    other = ProductionStorage(OTHER_STORAGE, GPS_B)
    url_a, url_b = "http://storage-a.invalid", "http://storage-b.invalid"
    profiles = {}
    for suffix in ("a", "b"):
        directory = tmp_path / suffix
        directory.mkdir(mode=0o700)
        profiles[f"preview-{suffix}"] = directory / "model.json"
    config = production_config(url_a, url_b)
    config.update(account_model_profile_files=profiles, approved_model_base_urls=[BASE])
    config.update(getattr(request, "param", {}))

    with TestClient(owner.app, base_url=url_a) as a, TestClient(other.app, base_url=url_b) as b:
        storages = {"storage-a.invalid": a, "storage-b.invalid": b}

        def storage_wire(req):
            reply = storages[req.url.host].request(
                req.method, str(req.url), headers=req.headers, content=req.content
            )
            return httpx.Response(reply.status_code, headers=reply.headers, content=reply.content)

        monkeypatch.setattr(
            "ear_api.app.Upstream",
            lambda settings: Upstream(settings, transport=httpx.MockTransport(storage_wire)),
        )
        with TestClient(
            create_multiuser_app(MultiuserSettings.model_validate(config)), base_url=ORIGIN
        ) as web:
            yield web, profiles, owner


@pytest.mark.parametrize(
    "model_api", [{"approved_model_base_urls": [], "allow_public_https": True}], indirect=True
)
def test_public_profiles_are_account_private_offline_and_require_key_for_a_new_base(model_api):
    web, profiles, _ = model_api  # DNS and network sockets fail the test on any access.
    first, second = "https://model-a.example.com/v1", "https://model-b.example.com/v1"
    initial = empty(1) | {"allow_public_https": True, "approved_base_urls": []}
    assert web.get(ACCOUNT_MODEL, headers=auth(KEY_A)).json() == initial
    assert web.get(ACCOUNT_MODEL, headers=auth(KEY_B)).json() == initial
    request = SETUP | {"base_url": first, "expected_revision": 1}
    reply = put(web, request)
    assert reply.status_code == 200 and OLD_KEY not in reply.text
    assert reply.json() == initial | {
        "configured": True,
        "base_url": first,
        "model": SETUP["model"],
        "has_api_key": True,
        "revision": 2,
    }
    assert put(web, request | {"base_url": second, "api_key": NEW_KEY}, KEY_B).status_code == 200
    before = profiles["preview-a"].read_bytes(), profiles["preview-b"].read_bytes()
    change = {"model": "updated", "base_url": second, "expected_revision": 2}
    assert put(web, change).json() == {"code": "account_model_key_required"}
    for bad in (
        "https://127.0.0.1/v1",
        "https://provider.local/v1",
        first + "?token=oops",
        first + "/" + OLD_KEY,
    ):
        reply = put(web, change | {"base_url": bad, "api_key": NEW_KEY})
        assert reply.status_code == 422 and OLD_KEY not in reply.text and NEW_KEY not in reply.text
    assert before == (profiles["preview-a"].read_bytes(), profiles["preview-b"].read_bytes())
    assert put(web, change | {"base_url": first}).status_code == 200  # Same origin and path.
    assert json.loads(profiles["preview-a"].read_bytes())["api_key"] == OLD_KEY
    assert put(web, change | {"api_key": NEW_KEY, "expected_revision": 3}).status_code == 200
    assert json.loads(profiles["preview-a"].read_bytes())["api_key"] == NEW_KEY
    assert profiles["preview-b"].read_bytes() == before[1]


def test_clear_keeps_cas_history_and_requires_new_key(model_api):
    web, profiles, _ = model_api
    path = profiles["preview-a"]
    assert web.get(ACCOUNT_MODEL, headers=auth(KEY_A)).json() == empty(1)
    assert not path.exists()
    assert put(web, SETUP | {"expected_revision": 1}).json()["revision"] == 2
    assert put(web, SETUP | {"expected_revision": 1}, KEY_B).status_code == 200
    other = profiles["preview-b"].read_bytes()
    clear = {"clear": True, "expected_revision": 2}

    response = put(web, clear)
    assert response.status_code == 200 and response.json() == empty(3)
    assert OLD_KEY not in response.text and response.headers["cache-control"] == "no-store"
    assert json.loads(path.read_bytes()) == {"cleared": True, "revision": 3}
    assert path.stat().st_mode & 0o777 == 0o600
    assert web.get(ACCOUNT_MODEL, headers=auth(KEY_A)).json() == empty(3)
    assert web.get(ACCOUNT_MODEL, headers=auth(KEY_B)).json()["configured"] is True
    assert profiles["preview-b"].read_bytes() == other

    for stale in (clear, SETUP | {"expected_revision": 1}, SETUP | {"expected_revision": 2}):
        response = put(web, stale)
        assert response.status_code == 409 and response.json() == {"code": "account_model_conflict"}
        assert OLD_KEY not in response.text
    configure = {"base_url": BASE, "model": "synthetic/model", "expected_revision": 3}
    response = put(web, configure)
    assert response.status_code == 422 and response.json() == {"code": "account_model_key_required"}
    assert web.get(ACCOUNT_MODEL, headers=auth(KEY_A)).json() == empty(3)

    response = put(web, configure | {"api_key": NEW_KEY})
    assert response.status_code == 200 and response.json() == empty(4) | {
        "configured": True,
        "has_api_key": True,
        "base_url": BASE,
        "model": SETUP["model"],
    }
    assert OLD_KEY not in response.text and NEW_KEY not in response.text
    assert json.loads(path.read_bytes())["api_key"] == NEW_KEY
    assert put(web, clear).status_code == 409
    assert web.get(ACCOUNT_MODEL, headers=auth(KEY_A)).json() == response.json()


def test_clear_accepts_only_exact_body_and_current_account_authority(model_api):
    web, profiles, owner = model_api
    clear = {"clear": True, "expected_revision": 1}
    codes = [
        web.put(ACCOUNT_MODEL, headers={"Origin": ORIGIN}, json=clear).status_code,
        put(web, clear, ADMIN).status_code,
        web.put(ACCOUNT_MODEL, headers=auth(KEY_A), json=clear).status_code,
        put(web, clear, path=ACCOUNT_MODEL + "?account=preview-b").status_code,
    ]
    assert codes == [401, 403, 403, 422]
    for bad in (
        {"clear": True},
        {"expected_revision": 1},
        *(clear | {"clear": v} for v in (False, 1, 1.0, "true", None)),
        *(clear | {"expected_revision": v} for v in (None, False, "1", 1.0, 0, MAX_REVISION + 1)),
        *(clear | {k: v} for k, v in SETUP.items()),
        clear | SETUP,
        clear | {"api_key": None},
        clear | {"account": "preview-b"},
    ):
        response = put(web, bad)
        assert response.status_code == 422 and response.json() == {"code": "invalid_input"}
        assert OLD_KEY not in response.text
    for raw in (
        '{"clear":true,"clear":true,"expected_revision":1}',
        '{"clear":true,"expected_revision":1,"expected_revision":2}',
    ):
        response = web.put(
            ACCOUNT_MODEL,
            headers={**auth(KEY_A), "Origin": ORIGIN, "Content-Type": "application/json"},
            content=raw,
        )
        assert response.status_code == 422 and response.json() == {"code": "invalid_input"}
    owner.revoked.add(STORAGE_USER)
    assert put(web, clear).status_code == 401
    assert not any(path.exists() for path in profiles.values())


def test_clear_on_empty_profile_never_reuses_initial_revision(model_api):
    web, profiles, _ = model_api
    assert put(web, {"clear": True, "expected_revision": 1}).json() == empty(2)
    assert put(web, SETUP | {"expected_revision": 1}).status_code == 409
    assert put(web, {"clear": True, "expected_revision": 2}).json() == empty(3)
    assert json.loads(profiles["preview-a"].read_bytes()) == {"cleared": True, "revision": 3}


def test_gateway_does_not_admit_new_calls_from_tombstone(model_api, tmp_path, monkeypatch):
    web, profiles, _ = model_api
    assert put(web, SETUP | {"expected_revision": 1}).status_code == 200
    for name in ("httpx", "httpcore"):
        logger = logging.getLogger(name)
        monkeypatch.setattr(logger, "level", logger.level)

    call = CallRequest(
        call_id=new_id(),
        module="extraction",
        purpose="synthetic_clear_check",
        root_feedback_id="system",
        depth=0,
        data={},
        output_schema={"type": "object", "properties": {}, "additionalProperties": False},
    )

    def no_provider(_request):
        pytest.fail("tombstone must not contact the provider")

    provider = AccountProfileProvider(
        profile_file=profiles["preview-a"],
        approved_base_urls=(BASE,),
        transport=httpx.MockTransport(no_provider),
    )
    assert provider.prepare_call(call, timeout=1).model == SETUP["model"]
    assert put(web, {"clear": True, "expected_revision": 2}).json() == empty(3)
    store = MemoryStorage()
    with closing(Journal(str(tmp_path / "calls.sqlite3"))) as journal:
        gateway = Gateway(
            callers=lambda _token: nullcontext(store.client("extraction")),
            writer=store.client("llm_gateway"),
            provider=provider,
            journal=journal,
            aliases={"default": "default"},
        )
        with pytest.raises(ModelGatewayError, match=r"^account_model_unavailable$") as error:
            gateway.complete("a" * 43, call)
        assert error.value.status == 503
        assert journal.get(call.call_id, call.module) is None
        assert gateway.writer.get_system_record(call.call_id) is None


def test_clear_and_key_replacement_share_one_cas_lock(tmp_path):
    path = tmp_path / "model.json"
    path.parent.chmod(0o700)
    settings = AccountModelSettings(path, (BASE,))
    settings.update(parse_account_model_change(SETUP | {"expected_revision": 1}))
    ready = Barrier(2)

    def update(body: dict[str, Any]) -> tuple[int, dict | str]:
        store = AccountModelSettings(path, (BASE,))
        ready.wait(timeout=5)
        try:
            return 200, store.update(parse_account_model_change(body | {"expected_revision": 2}))
        except GatewayError as exc:
            return exc.status, exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(update, ({"clear": True}, SETUP | {"api_key": NEW_KEY})))
    (winner,) = [value for status, value in results if status == 200]
    assert (409, "account_model_conflict") in results and settings.read() == winner
    assert settings.read()["revision"] == 3 and OLD_KEY not in path.read_text()


def test_clear_failure_before_replace_preserves_previous_file(model_api, monkeypatch):
    web, profiles, _ = model_api
    path = profiles["preview-a"]
    configured = put(web, SETUP | {"expected_revision": 1}).json()
    saved = path.read_bytes()

    def fail(*_args, **_kwargs):
        raise OSError("synthetic failure before rename")

    with monkeypatch.context() as patch:
        patch.setattr("ear_api.private_settings.os.replace", fail)
        response = put(web, {"clear": True, "expected_revision": 2})
    assert response.status_code == 503 and response.json() == {"code": "account_model_unavailable"}
    assert path.read_bytes() == saved and list(path.parent.iterdir()) == [path]
    assert web.get(ACCOUNT_MODEL, headers=auth(KEY_A)).json() == configured


@pytest.mark.parametrize("active", [True, False])
def test_clear_cannot_wrap_at_revision_limit(model_api, active):
    web, profiles, _ = model_api
    path = profiles["preview-a"]
    payload = SETUP if active else {"cleared": True}
    path.touch(mode=0o600)
    path.write_text(json.dumps(payload | {"revision": MAX_REVISION}))
    saved = path.read_bytes()
    response = put(web, {"clear": True, "expected_revision": MAX_REVISION})
    assert response.status_code == 409
    assert response.json() == {"code": "account_model_revision_exhausted"}
    assert path.read_bytes() == saved
    assert web.get(ACCOUNT_MODEL, headers=auth(KEY_A)).json()["revision"] == MAX_REVISION
