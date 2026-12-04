"""Synthetic HTTP over real Unix sockets; no managed service or external I/O."""

from __future__ import annotations

import os
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from time import sleep

import httpx
import pytest
import uvicorn
from ear_api.multiuser import MultiuserSettings
from ear_api.storage_socket import StorageSocketRoot, _SocketTransport
from ear_api.upstream import Upstream
from ear_contracts import new_id
from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.types import ASGIApp

from .test_dynamic_accounts import FRONT_C, STORE_C, STORE_D, URLS, C, D, Environment
from .test_dynamic_accounts import env as env
from .test_managed_accounts_http import fail, write_headers
from .test_multiuser import ORIGIN, auth, configuration
from .test_production_multiuser import ProductionStorage, production_config


@contextmanager
def _terminal(app: ASGIApp, path: Path) -> Iterator[None]:
    with socket.socket(socket.AF_UNIX) as listener:
        # Linux's sockaddr has a short limit, even when pytest's temp root is deep.
        directory = os.open(path.parent, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            listener.bind(f"/proc/self/fd/{directory}/{path.name}")
        finally:
            os.close(directory)
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="critical", access_log=False, lifespan="off")
        )
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                assert thread.is_alive(), "synthetic terminal failed to start"
                sleep(0.01)
            else:
                pytest.fail("synthetic terminal startup expired")
            yield
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive(), "synthetic terminal failed to stop"
            path.unlink(missing_ok=True)


def test_mount_is_opt_in_and_rejects_untrusted_topology(env: Environment, tmp_path: Path):
    root = tmp_path / "no-mount"
    root.mkdir(mode=0o700)
    for config in (configuration(), production_config(*URLS[:2])):
        with pytest.raises(ValidationError, match="Storage sockets require a production"):
            MultiuserSettings.model_validate(config | {"managed_storage_socket_directory": root})
    for invalid in (root, tmp_path / "missing", Path("relative"), env.registry):
        with pytest.raises(ValidationError, match="unsafe production settings topology"):
            MultiuserSettings.model_validate(
                env.config | {"managed_storage_socket_directory": invalid}
            )


def test_lane_requires_canonical_loopback_and_rejects_foreign_origin_before_open():
    root = object.__new__(StorageSocketRoot)  # This test must not reach the filesystem.
    for subject, origin in (
        ("../delta", URLS[2]),
        ("Charlie", URLS[2]),
        (C, "http://127.1:18292"),
        (C, "http://localhost:18292"),
        (C, "https://127.0.0.1:18292"),
        (C, "http://127.0.0.1:65536"),
        (C, "http://127.0.0.1:89"),
        (C, URLS[2] + "/"),
    ):
        with pytest.raises(ValueError, match="invalid managed Storage lane"):
            root.lane(subject, origin)
    with (
        root.lane(C, URLS[2])() as transport,
        pytest.raises(httpx.ConnectError, match="unconfigured Storage origin"),
    ):
        transport.handle_request(httpx.Request("GET", URLS[3] + "/v1/identity"))


def test_transport_connects_to_checked_inode_even_if_path_is_replaced(tmp_path: Path):
    path = tmp_path / "charlie.sock"
    first = ProductionStorage(STORE_C, "i" * 43)
    second = ProductionStorage(STORE_C, "j" * 43)
    with _terminal(first.app, path):
        fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
        path.unlink()
        with (
            _terminal(second.app, path),
            httpx.Client(
                base_url=URLS[2],
                transport=_SocketTransport(lambda: fd, httpx.URL(URLS[2])),
                headers=auth(STORE_C),
            ) as client,
        ):
            assert client.get("/v1/identity").status_code == 200
        with pytest.raises(OSError):
            os.fstat(fd)  # Pin is owned by the transport and closed with the client.
    assert first.requests == [("GET", "v1/identity", STORE_C)]
    assert second.requests == []


def test_managed_route_uses_only_its_socket_for_identity_and_sdk(
    env: Environment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "socket-mount"
    root.mkdir(mode=0o700)
    env.config["managed_storage_socket_directory"] = root
    opened = []

    # Use the real factory and HTTP transport. Only the separately verified
    # mount/owner policy is substituted in CI, which need not permit userns.
    def test_init(self, path):
        assert path == root

    def test_open(self, name):
        opened.append(name)
        return os.open(root / name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)

    monkeypatch.setattr(StorageSocketRoot, "__init__", test_init)
    monkeypatch.setattr(StorageSocketRoot, "_open", test_open)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")

    charlie, delta = (env.enroll(subject, ready=True) for subject in (C, D))
    env.publish(C, env.descriptor(C))
    env.publish(D, env.descriptor(D))
    shared = new_id()
    a = ProductionStorage(STORE_C, "i" * 43)
    b = ProductionStorage(STORE_D, "j" * 43)
    a.seed([shared], C)
    b.seed([shared], D)
    route = f"/v1/records/activity/{shared}"

    # A production HTTP fallback would use the configured host TCP URL. Do not
    # allow a TCP connection at all, even if a local service happened to use it.
    def deny_tcp(*_args, **_kwargs):
        pytest.fail("managed socket transport attempted TCP fallback")

    monkeypatch.setattr(socket, "create_connection", deny_tcp)
    with (
        TestClient(env.app(), base_url=ORIGIN) as browser,
        _terminal(b.app, root / f"{D}.sock"),
    ):
        fail(browser.get(route, headers=auth(FRONT_C)), 401, "unauthenticated")
        assert opened == []
        assert browser.get(route, headers=auth(charlie)).status_code == 503
        assert b.requests == []
        with _terminal(a.app, root / f"{C}.sock"):
            for credential, own, other in ((charlie, C, D), (delta, D, C)):
                reply = browser.get(
                    route,
                    headers=auth(credential) | {"X-Storage-Socket": f"{other}.sock"},
                )
                assert reply.status_code == 200
                assert reply.json()["payload"]["title_md"] == f"{own}-0"
                invalid = browser.post(
                    "/v1/settings/account-runtime",
                    headers=write_headers(credential),
                    json={"storage_socket": f"{other}.sock"},
                )
                assert invalid.status_code == 422
        assert browser.get(route, headers=auth(charlie)).status_code == 503
        redirect = FastAPI()
        redirect.add_api_route("/v1/identity", lambda: RedirectResponse(URLS[3] + "/v1/identity"))
        before = list(b.requests)
        with _terminal(redirect, root / f"{C}.sock"):
            assert browser.get(route, headers=auth(charlie)).status_code == 503
        assert b.requests == before
        assert browser.get(route, headers=auth(delta)).status_code == 200
    for storage, token in ((a, STORE_C), (b, STORE_D)):
        assert {seen for _, _, seen in storage.requests} == {token}
        assert {path for _, path, _ in storage.requests} >= {"v1/identity", "v1/read"}
    assert set(opened) == {f"{C}.sock", f"{D}.sock"}


def test_socket_factory_cannot_be_overridden_by_http_transport(env: Environment):
    settings = MultiuserSettings.model_validate(env.config).accounts[0]
    with pytest.raises(ValueError, match="dedicated Storage transport"):
        Upstream(
            settings,
            transport=httpx.MockTransport(lambda req: httpx.Response(200)),
            transport_factory=httpx.HTTPTransport,
        )
