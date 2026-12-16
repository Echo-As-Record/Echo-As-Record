"""Existing clients across changes to the server's application inventory.

Run the managed HTTP and device services in-process. Only the SDK peer list,
attachment transfer and storage transport use synthetic adapters; pairing state
and the durable inbox are reopened from disk at every simulated app restart.
"""

import gzip
import hashlib
import re
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from ear_api import multiuser
from ear_device_exchange import DeviceExchange, sdk
from ear_materials import Inbox, Route
from fastapi.testclient import TestClient

from modules.core.api.tests.test_dynamic_accounts import C, D
from modules.core.api.tests.test_dynamic_accounts import terminals as terminals
from modules.core.api.tests.test_external_https_origin import PUBLIC, enable_external
from modules.core.api.tests.test_managed_only_multiuser import fresh_env as fresh_env
from modules.core.api.tests.test_multiuser import auth
from modules.core.device_exchange.tests.test_exchange import FakeSDK, args, private

DEVICES = "/v1/devices"
PEERS = {"phone": "a" * 64, "desktop": "b" * 64}


def _pair(web, exchange, radio, owner, kind):
    # The original phone request has no body, not even a device_type field.
    kwargs = {} if kind == "phone" else {"json": {"device_type": "desktop"}}
    response = web.post(DEVICES + "/invitations", headers=owner, **kwargs)
    assert response.status_code == 201
    link = urlsplit(response.json()["link"])
    assert link.scheme == "ear-device-pair"
    query = parse_qs(link.query)
    assert query["origin"] == [PUBLIC]
    peer = PEERS[kind]
    # Same display name on purpose. Only the invitation determines the source.
    payload = {"token": query["token"][0], "endpoint_id": peer, "name": "Synthetic"}
    reply = web.post(DEVICES + "/redeem", headers={"Origin": PUBLIC}, json=payload)
    assert reply.status_code == 200 and set(reply.json()) == {"invite", "device_id"}
    device = reply.json()["device_id"]
    prefix = "" if kind == "phone" else "desktop_"
    assert re.fullmatch(prefix + r"[0-9a-f]{32}", device)
    assert web.portal.call(exchange.approve, SimpleNamespace(endpoint_id=peer))
    radio.trust.add(peer)
    return device


def _stage(exchange, peer, payload, data):
    # Derive the v1 attachment ID independently, as an existing sender does.
    info = payload["attachment"]
    key = hashlib.sha256(f"{info['name']}\0{info['sha256']}".encode()).hexdigest()[:32]
    grant = exchange.file_started(peer, SimpleNamespace(id=key, **info))
    path = exchange.state_dir / "incoming" / peer / key / "files" / info["name"]
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    exchange.file_finished(grant)


@pytest.mark.parametrize("application", ["sequential_records", "activity_notes"])
def test_phone_and_desktop_reconnect_when_application_is_added_then_removed(
    tmp_path, monkeypatch, fresh_env, terminals, application
):
    enable_external(fresh_env)
    owner, other = [auth(fresh_env.enroll(key, ready=True)) | {"Origin": PUBLIC} for key in (C, D)]
    for key in (C, D):
        fresh_env.publish(key, fresh_env.descriptor(key))
    settings = multiuser.MultiuserSettings.model_validate(fresh_env.config)
    radio = FakeSDK()
    monkeypatch.setattr(sdk, "build_sdk", lambda *_: radio)
    root = private(tmp_path / "inbox")
    discover = multiuser.load_managed_catalog

    @contextmanager
    def online(*, installed):
        def catalog(*a, **kw):
            items = dict(discover(*a, **kw))
            if not installed:
                items.pop(application)
            return items

        monkeypatch.setattr(multiuser, "load_managed_catalog", catalog)
        inbox = Inbox(root)

        def route(account, source, material):
            assert account == C
            target = "archive" if material.kind == "recording_context" else "speech"
            return inbox, Route(
                source=source, kind=material.kind, versions=(1,), target=target, max_bytes=4096
            )

        exchange = DeviceExchange(
            tmp_path / "state",
            origin=PUBLIC,
            resolve_route=route,
            admit_account=lambda _: nullcontext(),
            material_root=lambda subject: root if subject == C else None,
        )
        app = multiuser.create_multiuser_app(settings, device_exchange=exchange)
        with TestClient(app, base_url=PUBLIC) as web:
            assert web.portal is not None
            controls = web.get("/v1/settings/module-controls", headers=owner).json()["modules"]
            assert (application in {row["id"] for row in controls}) is installed
            yield web, exchange, web.portal.call

    # Reuse the exact same IDs and bytes on two devices. Interrupt once after
    # attachment ACK but before submit, and once after submit before client ACK.
    audio = b"synthetic container placeholder"
    context = gzip.compress(b'{"type":"baseline","segmentIndex":0,"context":{}}\n', mtime=0)
    segment = args("segment_0001.m4a", audio)
    sidecar = args("context_0001.jsonl.gz", context, context=True)
    receipts = {}
    with online(installed=False) as (web, exchange, call):
        ids = {kind: _pair(web, exchange, radio, owner, kind) for kind in PEERS}
        for peer in PEERS.values():
            assert call(exchange.prepare, peer, segment) == {"upload_required": True}
            call(_stage, exchange, peer, segment, audio)
            receipt = call(exchange.submit, peer, segment)
            assert receipt == {"id": receipt["id"], "state": "accepted", "duplicate": False}
            receipts[peer, "audio"] = receipt
            assert call(exchange.prepare, peer, sidecar) == {"upload_required": True}
            call(_stage, exchange, peer, sidecar, context)
        assert len({r["id"] for r in receipts.values()}) == 2

    with online(installed=True) as (web, exchange, call):
        devices = web.get(DEVICES, headers=owner).json()["devices"]
        assert {d["device_type"]: d["device_id"] for d in devices} == ids
        assert web.get(DEVICES, headers=other).json() == {"devices": []}
        for key in (application, "raw_materials"):
            result = web.put(
                "/v1/settings/module-controls/" + key,
                headers=owner,
                json={"enabled": True, "expected_revision": 1},
            )
            assert result.status_code == 200
        views = web.get("/v1/web-views", headers=owner).json()["modules"]
        assert {v["id"] for v in views} == {application, "raw_materials"}
        for peer in PEERS.values():
            assert call(exchange.prepare, peer, segment) == {
                "upload_required": False,
                "receipt": receipts[peer, "audio"] | {"duplicate": True},
            }
            assert call(exchange.submit, peer, sidecar) == {"error": "not_prepared"}
            assert call(exchange.prepare, peer, sidecar) == {"upload_required": True}
            call(_stage, exchange, peer, sidecar, context)
            archived = call(exchange.submit, peer, sidecar)
            assert archived == {"id": archived["id"], "state": "dispatched", "duplicate": False}
            receipts[peer, "context"] = archived

    with online(installed=False) as (web, exchange, call):
        assert radio.issued == 2  # No new pairing despite the two service restarts.
        views = web.get("/v1/web-views", headers=owner).json()["modules"]
        assert [v["id"] for v in views] == ["raw_materials"]
        for peer in PEERS.values():
            for packet, kind in ((segment, "audio"), (sidecar, "context")):
                expected = receipts[peer, kind] | {"duplicate": True}
                assert call(exchange.submit, peer, packet) == expected
        history = web.get("/v1/raw-materials", headers=owner).json()
        assert web.get("/v1/apps/raw_materials/raw-materials", headers=owner).json() == history
        rows = history["items"]
        assert len(rows) == 4 and {r["id"] for r in rows} == {r["id"] for r in receipts.values()}
        desktop = DEVICES + "/" + ids["desktop"]
        assert web.delete(desktop, headers=other).status_code == 404
        assert web.delete(desktop, headers=owner).json() == {"revoked": True}
        assert call(exchange.prepare, PEERS["desktop"], segment) == {"error": "forbidden"}
        assert call(exchange.submit, PEERS["phone"], segment)["duplicate"] is True

    inbox = Inbox(root)
    delivered = []

    def consume(job, stream):
        delivered.append((job.source, job.id, stream.read()))

    for _ in PEERS:
        assert inbox.deliver_once("speech", consume) == "dispatched"
    assert set(delivered) == {
        (kind + ":" + ids[kind], receipts[peer, "audio"]["id"], audio)
        for kind, peer in PEERS.items()
    }
    assert inbox.deliver_once("speech", consume) == inbox.deliver_once("archive", consume) == "idle"
