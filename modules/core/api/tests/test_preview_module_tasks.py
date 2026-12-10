"""Exercise caller HTTP isolation over real owner-side stores and fake Storage."""

from __future__ import annotations

import json
import re
import sys
from uuid import uuid4

import pytest
from ear_api.cli import main
from ear_api.multiuser import MultiuserSettings, create_multiuser_app
from ear_module_sdk import interactions
from ear_module_sdk.interactions import ModuleInteractions
from fastapi.testclient import TestClient
from pydantic import ValidationError

from .conftest import STORAGE_ADMIN, STORAGE_USER, tcp_server
from .test_multiuser import KEY_A, KEY_B, ORIGIN, AccountStorage, auth, configuration
from .test_user_modules import (
    DAYS,
    DIGEST,
    ID,
    LIST,
    OTHER,
    PREFIX,
    config_for,
    install,
    provision,
    submit,
    update,
)
from .test_user_modules import (
    layout as layout,
)

CLAIM = "/v1/module-tasks/claim"
COMPLETE = "/v1/module-tasks/complete"
CALLER_A, CALLER_B, CALLER_OTHER, WRONG = (c * 43 for c in "CDEZ")
JOB = DIGEST + "/jobs/" + ID


def binding(token=CALLER_A, subject="preview-a", module_id="daily_digest"):
    return {"subject": subject, "module_id": module_id, "token": token}


@pytest.fixture
def enabled_callers(layout):
    catalog, root_a, root_b = layout
    install(
        catalog,
        "daily_digest",
        interaction={"settings": {"prefix": PREFIX}, "job_fields": {"days": DAYS}},
    )
    install(catalog, "unrelated_math", interaction={"job_fields": {}})
    for root in (root_a, root_b):
        provision(root, "daily_digest", {"prefix": "Digest"})
    provision(root_a, "unrelated_math", {})
    a, b = AccountStorage(STORAGE_USER), AccountStorage(STORAGE_ADMIN)
    with tcp_server(a.app) as url_a, tcp_server(b.app) as url_b:
        settings = MultiuserSettings.model_validate(
            {
                **config_for(layout, url_a, url_b),
                "interaction_callers": [
                    binding(),
                    binding(CALLER_B, "preview-b"),
                    binding(CALLER_OTHER, module_id="unrelated_math"),
                ],
            }
        )
        with TestClient(create_multiuser_app(settings), base_url=ORIGIN) as client:
            yield client, a, b


def claim(client, token=CALLER_A):
    return client.post(CLAIM, headers=auth(token), json={})


def completion(lease, result, request_id=ID):
    return {"request_id": request_id, "claim_id": lease, "result": result}


def complete(client, lease, result, token=CALLER_A, request_id=ID):
    return client.post(COMPLETE, headers=auth(token), json=completion(lease, result, request_id))


def safe(reply, *secrets):
    assert reply.headers["cache-control"] == "no-store"
    assert "set-cookie" not in reply.headers
    assert "access-control-allow-origin" not in reply.headers
    assert not any(secret in reply.text or secret in repr(reply.headers) for secret in secrets)


def test_caller_and_browser_credentials_cannot_cross_dispatch(enabled_callers):
    client, a, b = enabled_callers
    client.cookies.set("token", CALLER_A)
    client.cookies.set("session", KEY_A)
    missing = {"code": "unauthenticated"}
    for path, data in ((CLAIM, {}), (COMPLETE, completion("0" * 64, {}))):
        for headers in (
            {},
            auth(KEY_A),
            auth(KEY_B),
            auth(STORAGE_USER),
            auth(STORAGE_ADMIN),
            auth(WRONG),
            {"X-Forwarded-User": "preview-a", "X-Module-ID": "daily_digest"},
            {"Authorization": f"bearer {CALLER_A}"},
            list(auth(CALLER_A).items()) * 2,
            [*auth(CALLER_A).items(), *auth(KEY_A).items()],
        ):
            reply = client.post(path, headers=headers, json=data)
            assert (reply.status_code, reply.json()) == (401, missing)
            assert reply.headers["www-authenticate"] == "Bearer"
            safe(reply, KEY_A, KEY_B, CALLER_A, CALLER_B)
    for path in (
        "/",
        "/results/",
        "/health/ready",
        "/v1/session",
        "/v1/web-views",
        "/v1/me",
        "/v1/evidence",
        LIST,
        JOB,
    ):
        reply = client.get(path, headers=auth(CALLER_A))
        assert (reply.status_code, reply.json()) == (401, missing)
        safe(reply, CALLER_A)
    reply = submit(client, CALLER_A, 1)
    assert (reply.status_code, reply.json()) == (401, missing)
    assert a.requests == b.requests == []
    assert claim(client).json() is None  # No queue operation has been authorized above.


def test_identical_request_id_isolated_by_both_subject_and_module(enabled_callers):
    client, a, b = enabled_callers
    assert update(client, KEY_A, "Alpha").status_code == 200
    assert update(client, KEY_B, "Beta").status_code == 200
    queued = {"request_id": ID, "state": "queued"}
    assert submit(client, KEY_A, 2).json() == queued
    assert submit(client, KEY_B, 3).json() == queued
    assert (
        client.post(
            OTHER + "/jobs", headers=auth(KEY_A), json={"request_id": ID, "payload": {}}
        ).json()
        == queued
    )

    # Browser verification is required, even while the callers can claim and complete.
    a.revoked.add(STORAGE_USER)
    b.revoked.add(STORAGE_ADMIN)
    assert client.get(JOB, headers=auth(KEY_A)).status_code == 401
    assert client.get(JOB, headers=auth(KEY_B)).status_code == 401
    before = (list(a.requests), list(b.requests))
    leases = {}
    for token, payload, settings in (
        (CALLER_A, {"days": 2}, {"revision": 2, "values": {"prefix": "Alpha"}}),
        (CALLER_B, {"days": 3}, {"revision": 2, "values": {"prefix": "Beta"}}),
        (CALLER_OTHER, {}, {"revision": 1, "values": {}}),
    ):
        reply = claim(client, token)
        assert reply.status_code == 200
        data = reply.json()
        lease = data.pop("claim_id")
        assert data == {"request_id": ID, "payload": payload, "settings": settings}
        assert re.fullmatch(r"[0-9a-f]{64}", lease)
        safe(reply, KEY_A, KEY_B, STORAGE_USER, STORAGE_ADMIN, CALLER_A, CALLER_B, CALLER_OTHER)
        leases[token] = lease
        assert claim(client, token).json() is None
    assert len(set(leases.values())) == 3

    for token, lease in (
        (CALLER_A, leases[CALLER_B]),
        (CALLER_B, leases[CALLER_A]),
        (CALLER_OTHER, leases[CALLER_A]),
        (CALLER_A, leases[CALLER_OTHER]),
        (CALLER_A, "0" * 64),
    ):
        reply = complete(client, lease, {"unexpected": "never published"}, token)
        assert (reply.status_code, reply.json()) == (409, {"code": "claim_denied"})
        safe(reply, token, *leases.values())
    unknown = complete(client, leases[CALLER_A], {}, request_id=str(uuid4()))
    assert (unknown.status_code, unknown.json()) == (409, {"code": "claim_denied"})

    for token, state, value in (
        (CALLER_A, "succeeded", {"value": "for Alpha"}),
        (CALLER_B, "blocked", None),
        (CALLER_OTHER, "succeeded", {}),
    ):
        expected = {"request_id": ID, "state": state}
        if value is not None:
            expected = {**expected, "result": value}
        for _ in range(2):
            reply = complete(client, leases[token], value, token)
            assert (reply.status_code, reply.json()) == (200, expected)
            safe(reply, token, *leases.values())
        assert claim(client, token).json() is None
        changed = complete(client, leases[token], {"different": True}, token)
        assert (changed.status_code, changed.json()) == (409, {"code": "claim_denied"})
    assert before == (a.requests, b.requests)

    a.revoked.clear()
    b.revoked.clear()
    for key, path, expected in (
        (KEY_A, JOB, {"request_id": ID, "state": "succeeded", "result": {"value": "for Alpha"}}),
        (KEY_B, JOB, {"request_id": ID, "state": "blocked"}),
        (KEY_A, OTHER + "/jobs/" + ID, {"request_id": ID, "state": "succeeded", "result": {}}),
    ):
        reply = client.get(path, headers=auth(key))
        assert (reply.status_code, reply.json()) == (200, expected)
        safe(reply, CALLER_A, CALLER_B, CALLER_OTHER, *leases.values())


def test_caller_boundary_rejects_bad_ingress_without_claiming(enabled_callers):
    client, a, b = enabled_callers
    assert submit(client, KEY_A, 2).status_code == 200
    a.requests.clear()
    for path in (CLAIM, COMPLETE):
        for method in ("GET", "HEAD", "PUT", "DELETE", "OPTIONS"):
            reply = client.request(method, path, headers=auth(CALLER_A))
            assert reply.status_code == 405 and reply.headers["allow"] == "POST"
            safe(reply, CALLER_A)
    for path, kwargs, status, code in (
        ("/v1/module-worker/claim", {"json": {}}, 401, "unauthenticated"),
        ("/v1/module-worker/complete", {"json": {}}, 401, "unauthenticated"),
        ("/v1/module-tasks/%63laim", {"json": {}}, 422, "invalid_input"),
        (CLAIM + "?subject=preview-b", {"json": {}}, 422, "invalid_input"),
        (CLAIM + "/daily_digest", {"json": {}}, 401, "unauthenticated"),
        (CLAIM + "/", {"json": {}}, 401, "unauthenticated"),
        (CLAIM, {"json": {"module_id": "unrelated_math"}}, 422, "invalid_input"),
        (CLAIM, {"json": {"subject": "preview-b"}}, 422, "invalid_input"),
        (CLAIM, {"content": "{}"}, 415, "json_required"),
        (CLAIM, {"headers": {"Content-Type": "application/json"}}, 422, "invalid_input"),
        (CLAIM, {"json": []}, 422, "invalid_input"),
        (
            CLAIM,
            {"json": {}, "headers": {"Origin": "https://other.invalid"}},
            403,
            "cross_origin_denied",
        ),
        (
            CLAIM,
            {"json": {}, "headers": {"Sec-Fetch-Site": "cross-site"}},
            403,
            "cross_origin_denied",
        ),
        (CLAIM, {"json": {}, "headers": {"Host": "other.invalid"}}, 403, "host_denied"),
        (CLAIM, {"content": "x" * 65537}, 413, "body_too_large"),
        (CLAIM, {"content": iter([b"x" * 65536, b"x"])}, 413, "body_too_large"),
        (
            CLAIM,
            {"json": {}, "headers": {"Content-Encoding": "gzip"}},
            415,
            "encoding_not_supported",
        ),
        (
            COMPLETE,
            {
                "content": '{"result":{},"result":null}',
                "headers": {"Content-Type": "application/json"},
            },
            422,
            "invalid_input",
        ),
    ):
        extra = kwargs.pop("headers", {})
        assert isinstance(extra, dict)
        headers = {**auth(CALLER_A), **extra}
        reply = client.post(path, headers=headers, **kwargs)
        assert (reply.status_code, reply.json()) == (status, {"code": code})
        safe(reply, CALLER_A)
    reply = client.post(
        CLAIM,
        json={},
        headers={
            **auth(CALLER_A),
            "Origin": ORIGIN,
            "X-Forwarded-User": "preview-b",
            "X-Module-ID": "unrelated_math",
        },
    )
    assert reply.status_code == 200 and reply.json()["payload"] == {"days": 2}
    assert a.requests == b.requests == []


def test_completion_validation_sdk_byte_limit_and_no_secret_echo(enabled_callers, caplog):
    client, _, _ = enabled_callers
    assert submit(client, KEY_A, 1).status_code == 200
    lease = claim(client).json()["claim_id"]
    base = completion(lease, {})
    for data in (
        {"request_id": ID, "claim_id": lease},
        base | {"result": 0},
        base | {"result": []},
        base | {"claim_id": "not-hex"},
        base | {"request_id": ID.upper()},
        base | {"module_id": "unrelated_math"},
        base | {"subject": "preview-b"},
        base | {"result": {"number": 2**53}},
        base | {"result": {"field": [{"nested": "prefix " + CALLER_A}]}},
        base | {"result": {"field": {lease: "private"}}},
    ):
        reply = client.post(COMPLETE, json=data, headers=auth(CALLER_A))
        assert (reply.status_code, reply.json()) == (422, {"code": "invalid_input"})
        safe(reply, CALLER_A, lease)
    for wire in (b"1e999", b"NaN", rb'"\ud800"', b'{"x":1,"x":2}'):
        body = json.dumps(base).encode().replace(b'"result": {}', b'"result": {"x": ' + wire + b"}")
        reply = client.post(
            COMPLETE, content=body, headers={**auth(CALLER_A), "Content-Type": "application/json"}
        )
        assert (reply.status_code, reply.json()) == (422, {"code": "invalid_input"})
        safe(reply, CALLER_A, lease)

    # Including JSON overhead, the shorter version is exactly 16 KiB in UTF-8.
    value = {"text": "🙂" * 4093 + "x"}
    assert len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()) == 16384
    reply = complete(client, lease, {"text": value["text"] + "x"})
    assert (reply.status_code, reply.json()) == (409, {"code": "json_too_large"})
    reply = complete(client, lease, value)
    assert (reply.status_code, reply.json()) == (
        200,
        {"request_id": ID, "state": "succeeded", "result": value},
    )
    safe(reply, CALLER_A, lease)
    assert CALLER_A not in caplog.text and lease not in caplog.text


def test_expired_work_is_blocked_on_later_claim_not_requeued(enabled_callers, monkeypatch):
    client, _, _ = enabled_callers
    now = 1_000_000_000
    monkeypatch.setattr(interactions, "time_ns", lambda: now)
    assert submit(client, KEY_A, 1).status_code == 200
    lease = claim(client).json()["claim_id"]
    now += 120_000_000_000
    reply = complete(client, lease, None)
    assert (reply.status_code, reply.json()) == (409, {"code": "claim_denied"})
    safe(reply, lease)
    assert client.get(JOB, headers=auth(KEY_A)).json()["state"] == "processing"
    assert claim(client).json() is None
    assert client.get(JOB, headers=auth(KEY_A)).json() == {"request_id": ID, "state": "blocked"}


def test_store_failures_are_sanitized_and_do_not_fall_back(
    enabled_callers, layout, monkeypatch, caplog, capsys
):
    client, a, b = enabled_callers
    (layout[1] / "daily_digest").rename(layout[1] / "removed")
    reply = claim(client)
    assert (reply.status_code, reply.json()) == (503, {"code": "store_unavailable"})
    safe(reply, CALLER_A)
    assert claim(client, CALLER_B).json() is None

    private = "private failure text " + CALLER_B

    def crash(*_args):
        raise RuntimeError(private)

    monkeypatch.setattr(ModuleInteractions, "claim_remote", crash)
    reply = claim(client, CALLER_B)
    assert (reply.status_code, reply.json()) == (500, {"code": "internal_error"})
    safe(reply, private, CALLER_B)
    captured = capsys.readouterr()
    assert private not in caplog.text + captured.out + captured.err
    assert a.requests == b.requests == []


@pytest.mark.parametrize(
    "caller",
    [
        binding(KEY_A),
        binding(KEY_B),
        binding(STORAGE_USER),
        binding(STORAGE_ADMIN),
        binding("?" * 43),
        binding("x" * 42),
        binding("x" * 44),
        binding(subject="missing"),
        binding(module_id="../daily_digest"),
        binding() | {"storage_token": WRONG},
    ],
)
def test_caller_credential_and_subject_config_validation(layout, caller):
    with pytest.raises(ValidationError) as error:
        MultiuserSettings.model_validate({**config_for(layout), "interaction_callers": [caller]})
    assert caller["token"] not in str(error.value)
    assert WRONG not in str(error.value)


def test_caller_tokens_cannot_be_reused_even_across_subjects(layout):
    with pytest.raises(ValidationError, match="aliased multiuser credentials"):
        MultiuserSettings.model_validate(
            {
                **config_for(layout),
                "interaction_callers": [binding(), binding(CALLER_A, "preview-b")],
            }
        )
    with pytest.raises(ValidationError, match="callers require interaction catalog and roots"):
        MultiuserSettings.model_validate({**configuration(), "interaction_callers": [binding()]})


@pytest.mark.parametrize("reason", ["unknown", "no_jobs", "other_account_only", "uninitialized"])
def test_caller_provisioning_checked_by_serve_and_config_cli(layout, reason, monkeypatch, capsys):
    catalog, a, b = layout
    if reason == "unknown":
        provision(a, "daily_digest", {})
    elif reason == "no_jobs":
        install(catalog, "daily_digest", interaction={"settings": {"prefix": PREFIX}})
        provision(a, "daily_digest", {"prefix": "Digest"})
    else:
        install(catalog, "daily_digest", interaction={"job_fields": {}})
        provision(b, "daily_digest", {})
        if reason == "uninitialized":
            (a / "daily_digest").mkdir(mode=0o700)

    config = {**config_for(layout), "interaction_callers": [binding()]}
    settings = MultiuserSettings.model_validate(config)
    with pytest.raises(ValueError, match="caller requires"):
        create_multiuser_app(settings)
    file = a.parent / "api.json"
    file.write_text(json.dumps(config))
    file.chmod(0o600)
    monkeypatch.setattr(sys, "argv", ["ear-api", "check-multiuser", "--config", str(file)])
    assert main() == 1
    assert capsys.readouterr().out.strip() == '{"code":"api_startup_or_health_failed"}'
    if reason == "uninitialized":
        assert list((a / "daily_digest").iterdir()) == []


@pytest.mark.parametrize("callers", [{}, {"interaction_callers": []}])
def test_caller_routes_are_opt_in_even_with_browser_interactions_enabled(layout, callers):
    settings = MultiuserSettings.model_validate({**config_for(layout), **callers})
    with TestClient(create_multiuser_app(settings), base_url=ORIGIN) as client:
        for path in (CLAIM, COMPLETE):
            for headers in ({}, auth(KEY_A), auth(CALLER_A)):
                reply = client.post(path, headers=headers, json={})
                assert (reply.status_code, reply.json()) == (404, {"code": "not_found"})
                safe(reply, CALLER_A)
