"""Private initialization state and the managed HTTP endpoint, without host provisioning."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from ear_api.account_directory import AccountDirectory, IssuedAccount
from ear_api.boundary import failure
from ear_api.managed_accounts_http import ACCOUNT_RUNTIME, ACCOUNTS, ME, ManagedAccountsHTTP
from ear_api.private_settings import PrivateSettingsFile
from ear_api.upstream import GatewayError
from fastapi.testclient import TestClient
from pydantic import SecretStr
from starlette.datastructures import Headers
from starlette.types import Receive, Scope, Send

from .conftest import ADMIN, settings

_ORIGIN = "http://testserver"


@pytest.fixture
def path(tmp_path: Path) -> Path:
    private = tmp_path / "identities"
    private.mkdir(mode=0o700)
    return private / "accounts.json"


@pytest.fixture
def seeded(path: Path) -> tuple[AccountDirectory, IssuedAccount, IssuedAccount]:
    directory = AccountDirectory(path)
    owner = directory.bootstrap(subject="owner")
    user = directory.create(owner.credential, subject="member")
    return directory, owner, user


def test_legacy_default_needs_no_write_and_private_state_survives_reopen(path, seeded):
    directory, owner, user = seeded
    data = json.loads(path.read_bytes())
    for entry in data["accounts"]:
        del entry["initialization"]
    path.write_text(json.dumps(data))
    legacy = path.read_bytes()
    assert directory.initialization(user.credential) == "uninitialized"
    assert directory.runtime_status("member") == ("active", "uninitialized")
    assert directory.pending_initializations() == ()
    assert not directory.finish_initialization("member", ready=True)
    assert not directory.finish_initialization("missing", ready=True)
    with pytest.raises(GatewayError, match=r"^account_not_found$") as error:
        directory.runtime_status("missing")
    assert error.value.status == 404
    assert path.read_bytes() == legacy

    assert directory.request_initialization(user.credential) == "pending"
    reopened = AccountDirectory(path)
    assert reopened.initialization(owner.credential) == "uninitialized"
    assert reopened.pending_initializations() == ("member",)
    assert reopened.finish_initialization("member", ready=True)
    assert directory.runtime_status("member") == ("active", "ready")
    assert directory.initialization(user.credential) == "ready"
    ready = path.read_bytes()
    assert not directory.finish_initialization("member", ready=False)
    assert directory.request_initialization(user.credential) == "ready"
    assert directory.pending_initializations() == ()
    assert path.read_bytes() == ready

    public = directory.authenticate(user.credential)
    assert public == user.account
    listed = directory.list_accounts(owner.credential)
    assert listed == (owner.account, user.account)
    assert list(public.model_dump()) == ["subject", "role", "state", "revision"]
    for issued in (owner, user):
        clear = issued.credential.get_secret_value()
        digest = hashlib.sha256(clear.encode()).hexdigest()
        assert clear.encode() not in ready
        assert all(value not in repr(listed) for value in (clear, digest, "initialization"))


def test_concurrent_requests_idempotent_and_completion_is_cas(path, seeded, monkeypatch):
    directory, _, user = seeded
    writes: list[bytes] = []
    original_write = PrivateSettingsFile.write

    def write(file: PrivateSettingsFile, directory_fd: int, data: bytes) -> None:
        original_write(file, directory_fd, data)
        writes.append(data)

    monkeypatch.setattr(PrivateSettingsFile, "write", write)
    request_gate = Barrier(4, timeout=5)
    finish_gate = Barrier(2, timeout=5)

    def request(_):
        request_gate.wait()
        return AccountDirectory(path).request_initialization(user.credential)

    def finish(ready: bool) -> tuple[bool, bool]:
        finish_gate.wait()
        return ready, AccountDirectory(path).finish_initialization("member", ready=ready)

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(request, range(4))) == ["pending"] * 4
        assert len(writes) == 1
        assert directory.pending_initializations() == ("member",)
        (winner,) = [ready for ready, saved in pool.map(finish, (True, False)) if saved]
    assert len(writes) == 2
    assert directory.initialization(user.credential) == ("ready" if winner else "blocked")


def test_disabled_or_removed_pending_cannot_be_finished_and_blocked_is_sticky(path, seeded):
    directory, owner, user = seeded
    assert directory.request_initialization(user.credential) == "pending"
    directory.disable(owner.credential, subject="member", expected_revision=1)
    assert directory.runtime_status("member") == ("disabled", "pending")
    disabled = path.read_bytes()
    for action in (directory.initialization, directory.request_initialization):
        with pytest.raises(GatewayError, match=r"^unauthenticated$") as error:
            action(user.credential)
        assert error.value.status == 401
    assert not directory.finish_initialization("member", ready=True)
    assert directory.pending_initializations() == ()
    assert path.read_bytes() == disabled

    fresh = directory.reenable_with_new_credential(
        owner.credential, subject="member", expected_revision=2
    )
    assert directory.initialization(fresh.credential) == "pending"
    assert directory.pending_initializations() == ("member",)
    assert directory.finish_initialization("member", ready=False)
    directory.set_role(owner.credential, subject="member", role="admin", expected_revision=3)
    blocked = path.read_bytes()
    assert directory.request_initialization(fresh.credential) == "blocked"
    assert not directory.finish_initialization("member", ready=True)
    assert directory.pending_initializations() == ()
    assert path.read_bytes() == blocked

    assert directory.request_initialization(owner.credential) == "pending"
    directory.remove(fresh.credential, subject="owner", expected_revision=1)
    removed = path.read_bytes()
    assert directory.runtime_status("owner") == ("removed", "pending")
    assert not directory.finish_initialization("owner", ready=False)
    assert directory.pending_initializations() == ()
    assert path.read_bytes() == removed


@pytest.mark.parametrize("corruption", ["invalid-state", "missing-file", "missing-marker"])
def test_initialization_fails_closed_on_corruption(path, seeded, corruption):
    directory, _, user = seeded
    assert directory.request_initialization(user.credential) == "pending"
    if corruption == "invalid-state":
        data = json.loads(path.read_bytes())
        data["accounts"][1]["initialization"] = user.credential.get_secret_value()
        path.write_text(json.dumps(data))
    elif corruption == "missing-file":
        path.unlink()
    else:
        path.with_name(path.name + ".initialized").unlink()
    before = path.read_bytes() if path.exists() else None

    for action in (
        lambda: directory.initialization(user.credential),
        lambda: directory.request_initialization(user.credential),
        lambda: directory.runtime_status("member"),
        directory.pending_initializations,
        lambda: directory.finish_initialization("member", ready=True),
    ):
        with pytest.raises(GatewayError, match=r"^account_directory_unavailable$") as error:
            action()
        assert error.value.status == 503
        assert error.value.__context__ is None
        assert user.credential.get_secret_value() not in repr(error.value)
    assert (path.read_bytes() if path.exists() else None) == before


def _http(path: Path, *, internal_bearer: str = ADMIN, **options) -> ManagedAccountsHTTP:
    return ManagedAccountsHTTP(
        path,
        settings("http://storage.invalid"),
        (hashlib.sha256(internal_bearer.encode()).digest(),),
        prebound_personal_subjects=frozenset({"personal"}),
        **options,
    )


def _client(
    managed: ManagedAccountsHTTP, *, before_handle: Callable[[], None] | None = None
) -> TestClient:
    # Exercise this endpoint independently of multiuser's routing and ingress policy.
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if not managed.handles(scope["method"], scope["path"]):
            await failure(404, "not_found")(scope, receive, send)
            return
        auth = Headers(scope=scope).get("authorization", "")
        bearer = SecretStr(auth[len("Bearer ") :] if auth.startswith("Bearer ") else "")
        try:
            identity = await managed.authenticate(bearer)
        except GatewayError as exc:
            await failure(exc.status, exc.code)(scope, receive, send)
            return
        if before_handle is not None:
            before_handle()
        await managed.handle(scope, receive, send, identity=identity, bearer=bearer)

    return TestClient(app, base_url=_ORIGIN)


def _headers(account: IssuedAccount) -> dict[str, str]:
    return {"Authorization": "Bearer " + account.credential.get_secret_value(), "Origin": _ORIGIN}


def test_runtime_http_is_opt_in_and_only_get_post_on_exact_path(path):
    off, on = _http(path), _http(path, runtime_enabled=True)
    for method in ("GET", "POST", "PUT", "PATCH", "HEAD", "DELETE", "OPTIONS"):
        assert not off.handles(method, ACCOUNT_RUNTIME)
        assert on.handles(method, ACCOUNT_RUNTIME) == (method in {"GET", "POST"})
        assert not on.handles(method, ACCOUNT_RUNTIME + "/member")
        assert not on.handles(method, ACCOUNT_RUNTIME + "/finish")
    assert off.handles("GET", ME)
    assert off.handles("GET", ACCOUNTS)
    assert off.handles("POST", ACCOUNTS)


@pytest.mark.parametrize("terminal", ["ready", "blocked"])
def test_runtime_http_is_self_only_and_reports_no_public_secrets(path, seeded, terminal):
    directory, owner, user = seeded
    client = _client(_http(path, runtime_enabled=True))
    user_headers = _headers(user)
    assert client.get(ACCOUNT_RUNTIME).status_code == 401
    assert client.get(ACCOUNT_RUNTIME, headers=user_headers).json() == {"state": "uninitialized"}
    for _ in range(2):
        result = client.post(ACCOUNT_RUNTIME, headers=user_headers, json={})
        assert (result.status_code, result.json()) == (202, {"state": "pending"})
        assert result.headers["cache-control"] == "no-store"
        assert "set-cookie" not in result.headers
    assert client.get(ACCOUNT_RUNTIME, headers=user_headers).json() == {"state": "pending"}
    assert directory.pending_initializations() == ("member",)
    assert directory.finish_initialization("member", ready=terminal == "ready")
    result = client.post(ACCOUNT_RUNTIME, headers=user_headers, json={})
    assert (result.status_code, result.json()) == (200, {"state": terminal})
    assert client.get(ACCOUNT_RUNTIME, headers=user_headers).json() == {"state": terminal}
    assert client.get(ACCOUNT_RUNTIME, headers=_headers(owner)).json() == {"state": "uninitialized"}
    assert client.get(ME, headers=user_headers).json() == {"subject": "member", "role": "user"}
    assert client.get(ACCOUNTS, headers=_headers(owner)).json() == {
        "accounts": [owner.account.model_dump(), user.account.model_dump()]
    }


def test_runtime_http_rejects_internal_bearer_even_if_aliased(path, seeded):
    directory, _, user = seeded
    assert directory.authenticate(user.credential) == user.account
    managed = _http(path, runtime_enabled=True, internal_bearer=user.credential.get_secret_value())
    client = _client(managed)
    for reply in (
        client.get(ACCOUNT_RUNTIME, headers=_headers(user)),
        client.post(ACCOUNT_RUNTIME, headers=_headers(user), json={}),
    ):
        assert (reply.status_code, reply.json()) == (401, {"code": "unauthenticated"})
    assert directory.runtime_status("member") == ("active", "uninitialized")


@pytest.mark.parametrize("subject", ["dynamic", "personal"])
def test_runtime_http_validates_exact_empty_input_before_mutation_or_prebound_reply(
    path, seeded, subject
):
    directory, owner, _ = seeded
    user = directory.create(owner.credential, subject=subject)
    client = _client(_http(path, runtime_enabled=True))
    headers = _headers(user) | {"Content-Type": "application/json"}
    before = path.read_bytes()
    for raw in (
        b"",
        b"[]",
        b"null",
        b'{"subject":"owner"}',
        b'{"ready":true}',
        b'{"state":"ready"}',
    ):
        reply = client.post(ACCOUNT_RUNTIME, headers=headers, content=raw)
        assert (reply.status_code, reply.json()) == (422, {"code": "invalid_input"})
    for method in ("GET", "POST"):
        reply = client.request(method, ACCOUNT_RUNTIME + "?subject=owner", headers=headers)
        assert (reply.status_code, reply.json()) == (422, {"code": "invalid_input"})
    assert client.request("GET", ACCOUNT_RUNTIME, headers=headers, content=b"{}").status_code == 422
    assert client.post(ACCOUNT_RUNTIME, headers=_headers(user), content=b"{}").status_code == 415
    assert (
        client.post(ACCOUNT_RUNTIME, headers=headers, content=b" " * 1024 + b"{}").status_code
        == 413
    )
    assert (
        client.post(
            ACCOUNT_RUNTIME, headers=headers | {"Origin": "http://elsewhere.invalid"}, json={}
        ).status_code
        == 403
    )
    assert path.read_bytes() == before
    if subject == "personal":
        assert client.get(ACCOUNT_RUNTIME, headers=headers).json() == {"state": "uninitialized"}
        reply = client.post(ACCOUNT_RUNTIME, headers=headers, content=b"{ }")
        assert (reply.status_code, reply.json()) == (200, {"state": "uninitialized"})
        assert directory.runtime_status(subject) == ("active", "uninitialized")
        assert directory.pending_initializations() == ()
        assert path.read_bytes() == before


@pytest.mark.parametrize("subject", ["dynamic", "personal"])
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_runtime_http_rechecks_active_after_admission(path, seeded, subject, method):
    directory, owner, _ = seeded
    user = directory.create(owner.credential, subject=subject)

    def disable():
        directory.disable(owner.credential, subject=subject, expected_revision=1)

    client = _client(_http(path, runtime_enabled=True), before_handle=disable)
    reply = client.request(
        method,
        ACCOUNT_RUNTIME,
        headers=_headers(user),
        **({"json": {}} if method == "POST" else {}),
    )
    assert (reply.status_code, reply.json()) == (401, {"code": "unauthenticated"})
    assert directory.runtime_status(subject) == ("disabled", "uninitialized")
    assert directory.pending_initializations() == ()


@pytest.mark.parametrize("initialized", ["pending", "ready", "blocked"])
def test_web_reenable_cannot_replace_credentials_at_or_after_initialization(
    path, seeded, initialized
):
    directory, owner, user = seeded
    directory.request_initialization(user.credential)
    if initialized != "pending":
        assert directory.finish_initialization("member", ready=initialized == "ready")
    disabled = directory.disable(owner.credential, subject="member", expected_revision=1)
    previous = path.read_bytes()
    client = _client(_http(path, runtime_enabled=True))
    reply = client.post(
        ACCOUNTS + "/member/reenable",
        headers=_headers(owner),
        json={"expected_revision": disabled.revision},
    )
    assert (reply.status_code, reply.json()) == (409, {"code": "account_recovery_required"})
    assert path.read_bytes() == previous
    assert client.get(ME, headers=_headers(user)).status_code == 401


@pytest.mark.parametrize("state", ["uninitialized", "pending", "ready", "blocked"])
def test_prebound_runtime_reports_directory_fact_without_requesting_initialization(
    path, seeded, state
):
    directory, owner, _ = seeded
    user = directory.create(owner.credential, subject="personal")
    if state != "uninitialized":
        directory.request_initialization(user.credential)
    if state in {"ready", "blocked"}:
        directory.finish_initialization("personal", ready=state == "ready")
    client = _client(_http(path, runtime_enabled=True))
    before = path.read_bytes()
    for method in ("GET", "POST"):
        reply = client.request(
            method,
            ACCOUNT_RUNTIME,
            headers=_headers(user),
            **({"json": {}} if method == "POST" else {}),
        )
        assert reply.status_code == (202 if method == "POST" and state == "pending" else 200)
        assert reply.json() == {"state": state}
        assert path.read_bytes() == before
