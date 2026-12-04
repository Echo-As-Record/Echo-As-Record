"""A remote material result must never be acknowledged before its consumer commits."""

import base64
from uuid import uuid4

import pytest
from ear_module_sdk.managed_materials import ManagedMaterialConsumer, ManagedMaterialError


def test_claim_settings_and_ack(monkeypatch):
    identifier = str(uuid4())
    settings = {
        "user": {"revision": 2, "values": {"factor": 3}},
        "admin": {"revision": 1, "values": {}},
    }
    job = {
        "id": identifier,
        "claim_token": "Q" * 43,
        "source": "synthetic_capture",
        "material": {
            "version": 1,
            "kind": "synthetic_fix",
            "material_id": "one",
            "captured_at": "2026-01-01T01:00:00Z",
            "media_type": "application/octet-stream",
        },
        "payload_base64": base64.b64encode(b"12").decode(),
        "settings": settings,
    }
    ticket = {"operation": "1" * 32, "expires": 1, "proof": "0" * 64}
    calls = []

    def post(action, body):
        calls.append(action)
        if action == "claim":
            assert body == {"ticket": ticket}
            return {"job": job}
        assert body == {"id": identifier, "claim_token": job["claim_token"]}
        return {"state": "dispatched"}

    def handle(delivery, stream, snapshot):
        assert delivery.id == identifier and delivery.target == "synthetic_decoder"
        assert int(stream.read()) * snapshot["user"]["values"]["factor"] == 36
        calls.append("durable")

    with ManagedMaterialConsumer("http://127.0.0.1:1234", "S" * 43, "synthetic_decoder") as worker:
        monkeypatch.setattr(worker, "_post", post)
        assert worker.run_configured_once(handle, ticket=ticket) == "done"
        assert calls == ["claim", "durable", "complete"]
        calls.clear()

        def uncertain(*_):
            raise RuntimeError("unknown outcome")

        with pytest.raises(RuntimeError, match="unknown outcome"):
            worker.run_once(uncertain, ticket=ticket)
        assert calls == ["claim"]
        job["payload_base64"] = "broken!"
        with pytest.raises(ManagedMaterialError, match="invalid material claim"):
            worker.run_configured_once(handle, ticket=ticket)
        assert calls == ["claim", "claim"]


@pytest.mark.parametrize(
    "origin",
    [
        "http://example.test",
        "https://a:b@example.test",
        "https://example.test/extra",
        "https://example.test/?subject=b",
    ],
)
def test_worker_rejects_ambiguous_configuration(origin):
    with pytest.raises(ValueError):
        ManagedMaterialConsumer(origin, "S" * 43, "synthetic_decoder")
