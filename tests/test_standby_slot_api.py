"""Fast slot routing with real Unix HTTP sockets and an isolated synthetic Storage peer.

Only the production read-only mount ownership check is substituted (no mount privilege).
The directory, registry, SQLite intake, HTTP proof, bearer auth, policies and CAS are real.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import socketserver
import tempfile
import threading
import time
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import httpx
import pytest
from ear_api import multiuser
from fastapi.testclient import TestClient

from modules.core.api.tests.test_dynamic_accounts import URLS, Environment
from modules.core.api.tests.test_dynamic_accounts import env as env
from modules.core.api.tests.test_managed_accounts_http import write_headers
from modules.core.api.tests.test_multiuser import ORIGIN, auth

RUNTIME = "/v1/settings/account-runtime"
CONTROLS = "/v1/settings/module-controls/recording_upload"


class SlotFixture:
    def __init__(self, stack, env, monkeypatch):
        self.env = env
        self.stack = stack
        self.socket_root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ear-uds-")))
        self.seen = []
        self.reply_identity = {"codec": 1, "module": "api"}
        self.ready = True
        self.callback = lambda: None
        self.proofs = {}
        self.connections = []
        fixture = self

        class Sockets:
            def __init__(self, path):
                assert path == fixture.socket_root

            def lane(self, subject, origin):
                assert subject in fixture.proofs and origin == fixture.proofs[subject][1]
                fixture.connections.append(subject)
                return lambda: httpx.HTTPTransport(
                    uds=str(fixture.socket_root / subject), retries=0
                )

        monkeypatch.setattr(multiuser, "StorageSocketRoot", Sockets)
        env.config.update(
            accounts=[],
            managed_accounts_only=True,
            server={"public_origin": ORIGIN},
            managed_storage_socket_directory=self.socket_root,
        )

    def account(self, name):
        return self.env.directory.create(self.env.admin, subject=name).credential.get_secret_value()

    def prepare(self):
        fixture = self
        store = self.env.directory
        physical = store.reserve_slot()
        dto = self.env.descriptor(physical)
        index = len(self.proofs)
        front, key = chr(80 + index) * 43, chr(107 + index) * 43
        url = URLS[index]
        dto["account"].update(storage_url=url)
        dto["account"]["bindings"][0].update(token=front, storage_token=key)
        self.env.publish(physical, dto)
        proof = hashlib.sha256(self.env.target(physical).read_bytes()).hexdigest()
        self.proofs[physical] = (proof, url, key)

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                fixture.seen.append((physical, self.path))
                if self.path == "/health/ready":
                    assert self.headers.get("Authorization") is None
                    code, body = (200, {"status": "ready"}) if fixture.ready else (503, {})
                elif self.path == "/v1/identity":
                    assert self.headers.get("Authorization") == "Bearer " + key
                    fixture.callback()
                    code, body = 200, fixture.reply_identity
                else:
                    code, body = 404, {}
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format, *args):
                pass

        server = self.stack.enter_context(
            socketserver.UnixStreamServer(str(self.socket_root / physical), Handler)
        )
        t = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        t.start()
        self.stack.callback(t.join)
        self.stack.callback(server.shutdown)
        assert store.finish_initialization(physical, ready=True)
        assert store.offer_slot(physical, proof, ttl_seconds=30)
        return physical

    def web(self):
        return self.stack.enter_context(TestClient(self.env.app(), base_url=ORIGIN))


@pytest.fixture
def slots(env: Environment, monkeypatch):
    with ExitStack() as stack:
        yield SlotFixture(stack, env, monkeypatch)


def test_hot_slot_real_uds_and_logical_account_boundary(slots):
    ada, bob = slots.account("ada"), slots.account("bob")
    first = slots.prepare()
    web = slots.web()
    assert web.get(RUNTIME, headers=auth(ada)).json() == {"state": "uninitialized"}
    for attempt in ({"subject": "bob"}, {"physical": first}, {"proof": slots.proofs[first][0]}):
        assert web.post(RUNTIME, headers=write_headers(ada), json=attempt).status_code == 422
    assert not slots.connections
    r = web.post(RUNTIME, headers=write_headers(ada), json={})
    assert (r.status_code, r.json()) == (200, {"state": "ready"})
    assert slots.seen == [(first, "/health/ready"), (first, "/v1/identity")]
    assert slots.env.directory.slot_binding("ada") == (first, slots.proofs[first][0])
    assert web.get("/v1/me", headers=auth(ada)).json() == {"subject": "ada", "role": "user"}
    assert web.get("/v1/settings/accounts", headers=auth(ada)).status_code == 403
    assert web.get("/v1/me", headers=auth(slots.proofs[first][2])).status_code == 401
    assert web.get("/v1/session", headers=auth(bob)).status_code == 503
    assert web.get("/v1/session", headers=auth(ada)).status_code == 200
    assert web.post(RUNTIME, headers=write_headers(ada), json={}).status_code == 200
    second = slots.prepare()
    assert web.post(RUNTIME, headers=write_headers(bob), json={}).status_code == 200
    old = web.get(CONTROLS, headers=auth(ada)).json()
    set_enabled = web.put(
        CONTROLS,
        headers=write_headers(ada),
        json={"enabled": True, "expected_revision": old["revision"]},
    )
    assert set_enabled.status_code == 200 and set_enabled.json()["effective_enabled"] is True
    assert web.get(CONTROLS, headers=auth(bob)).json()["effective_enabled"] is False
    policy = slots.env.config["account_module_settings_directory"]
    assert (policy / f"account-{first}.json").is_file() and not (
        policy / "account-ada.json"
    ).exists()
    assert slots.env.directory.slot_binding("bob") == (second, slots.proofs[second][0])
    accounts = web.get("/v1/settings/accounts", headers=auth(slots.env.admin)).json()["accounts"]
    assert not any(a["subject"] in (first, second) for a in accounts)
    # Withdrawing the logical account closes old and already-built routes.
    slots.env.directory.disable(slots.env.admin, subject="ada", expected_revision=1)
    assert web.get("/v1/session", headers=auth(ada)).status_code == 401
    assert web.get("/v1/session", headers=auth(bob)).status_code == 200


@pytest.mark.parametrize(
    "drift", ["identity", "health", "withdraw", "descriptor", "missing-socket", "role-codec"]
)
def test_unverified_slot_cannot_make_new_account_ready(slots, drift):
    token = slots.account("newuser")
    slot = slots.prepare()
    d = slots.env.directory
    if drift == "identity":
        slots.reply_identity = {"codec": 1, "module": "extraction"}
    elif drift == "role-codec":
        slots.reply_identity = {"codec": True, "module": "api"}
    elif drift == "health":
        slots.ready = False
    elif drift == "withdraw":
        slots.callback = lambda: d.withdraw_slot_offer(slot)
    elif drift == "descriptor":
        raw = slots.env.target(slot).read_bytes()
        slots.callback = lambda: slots.env.publish(slot, raw + b"\n")
    else:
        (slots.socket_root / slot).unlink()
    web = slots.web()
    r = web.post(RUNTIME, headers=write_headers(token), json={})
    assert (r.status_code, r.json()) == (503, {"code": "standby_slot_unavailable"})
    assert web.get(RUNTIME, headers=auth(token)).json() == {"state": "uninitialized"}
    assert "newuser" not in d.pending_initializations()
    assert d.slot_binding("newuser") is None
    assert web.get("/v1/session", headers=auth(token)).status_code == 503


def test_retry_after_real_storage_recovery_reuses_same_slot(slots):
    token = slots.account("first")
    physical = slots.prepare()
    web = slots.web()
    slots.ready = False
    retry = web.post(RUNTIME, headers=write_headers(token), json={})
    assert (retry.status_code, retry.json()) == (503, {"code": "standby_slot_unavailable"})
    slots.ready = True
    success = web.post(RUNTIME, headers=write_headers(token), json={})
    assert (success.status_code, success.json()) == (200, {"state": "ready"})
    assert slots.env.directory.physical_subject("first") == physical
    assert web.post(RUNTIME, headers=write_headers(token), json={}).json() == {"state": "ready"}


def test_opted_in_api_without_slot_still_uses_normal_cold_path(slots):
    token = slots.account("ordinary")
    web = slots.web()
    cold = web.post(RUNTIME, headers=write_headers(token), json={})
    assert (cold.status_code, cold.json()) == (202, {"state": "pending"})
    assert slots.env.directory.pending_initializations() == ("ordinary",)


def test_bound_proof_survives_api_restart(slots):
    token = slots.account("alice")
    slot = slots.prepare()
    web = slots.web()
    assert web.post(RUNTIME, headers=write_headers(token), json={}).json() == {"state": "ready"}
    slots.env.publish(slot, slots.env.target(slot).read_bytes() + b"\n")
    assert slots.web().get("/v1/session", headers=auth(token)).status_code == 503


def test_slot_external_module_worker_keeps_logical_grants_and_queue(slots, tmp_path):
    from ear_api.managed_material_http import initialize_inbox

    from modules.core.api.tests.test_managed_extensions import CHANNEL, PERMIT, PROC, control, setup

    user = slots.account("charlie")
    physical = slots.prepare()
    setup(slots.env, tmp_path)
    root = tmp_path / "material"
    (root / "charlie" / "inbox").mkdir(mode=0o700, parents=True)
    root.chmod(0o700)
    (root / "charlie").chmod(0o700)
    initialize_inbox(root, "charlie")
    cfg = root / "bindings.json"
    cfg.write_text(
        json.dumps(
            {
                "version": 1,
                "routes": [
                    {
                        "kind": "synthetic_point",
                        "source": CHANNEL,
                        "target": PROC,
                        "versions": [1],
                        "max_bytes": 128,
                    }
                ],
                "results": {},
            }
        )
    )
    cfg.chmod(0o600)
    slots.env.config["managed_materials_directory"] = root
    web = slots.web()
    assert web.post(RUNTIME, headers=write_headers(user), json={}).status_code == 200
    assert web.get(PERMIT, headers=auth("Q" * 43)).json() == {
        "module_id": PROC,
        "subject": "charlie",
        "enabled": False,
    }
    for module in (CHANNEL, PROC):
        assert control(web, user, module, True).status_code == 200
    assert web.get(PERMIT, headers=auth("Q" * 43)).json()["enabled"] is True
    headers = write_headers(user) | {
        "Content-Type": "application/json",
        "X-Ear-Material-Kind": "synthetic_point",
        "X-Ear-Material-Version": "1",
        "X-Ear-Material-Id": "m1",
        "X-Ear-Material-Captured-At": "2026-01-01T00:00:00Z",
    }
    assert web.post("/api/v1/source-materials", headers=headers, content=b"{}").status_code == 200
    assert not (root / physical).exists()

    def claim(who):
        op = "1" * 32
        expires = int(time.time()) + 30
        proof = hmac.digest(
            b"Q" * 43,
            f"ear-module-task-claim-v2\n{who}\n{PROC}\n{op}\n{expires}".encode(),
            "sha256",
        ).hex()
        return web.post(
            "/v1/module-tasks/claim",
            headers=auth("Z" * 43),
            json={"ticket": {"proof": proof, "expires": expires, "operation": op}},
        )

    assert claim(physical).status_code == 403
    job = claim("charlie").json()["job"]
    assert job["payload_base64"] == "e30="
    assert web.post(
        "/v1/module-tasks/complete",
        headers=auth("Z" * 43),
        json={"id": job["id"], "claim_token": job["claim_token"]},
    ).json() == {"state": "dispatched"}
    slots.env.directory.disable(slots.env.admin, subject="charlie", expected_revision=1)
    assert web.get(PERMIT, headers=auth("Q" * 43)).status_code == 403
