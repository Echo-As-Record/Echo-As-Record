"""Opt-in native integration. New private cluster, real account jail, synthetic evidence/model.

The trusted binary bundle is read-only. This never uses an existing instance, external
model, site configuration, device, or real recording. Run with a matching test rootfs.
"""

import importlib
import json
import os
from pathlib import Path

import httpx
import pytest
from ear_api.account_directory import AccountDirectory
from ear_api.portable_bootstrap import initialize
from ear_contracts import new_id
from ear_llm_gateway.account_profile import AccountProfileProvider
from pydantic import SecretStr
from starlette.testclient import TestClient

from . import test_recording_publish as packets
from .test_account_configuration_flow import ALPHA, MODEL
from .test_account_extraction_flow import SyntheticModelHTTP


def test_portable_stored_transcripts_to_notes(tmp_path, monkeypatch):
    binary = os.environ.get("EAR_TEST_ACCOUNT_BUNDLE")
    if binary is None:
        pytest.skip("requires a trusted native test bundle with the matching worker code")
    bundle = Path(binary).resolve(strict=True)
    deploy = Path(__file__).resolve().parents[4] / "deploy"
    monkeypatch.syspath_prepend(str(deploy))
    monkeypatch.syspath_prepend(str(deploy / "account-runtime"))
    pa = importlib.import_module("provision_accounts")
    control = importlib.import_module("portable.control")
    runtime = importlib.import_module("portable.runtime")
    host = importlib.import_module("portable.modules")
    model_policy = importlib.import_module("portable.model_policy")
    open_cluster = importlib.import_module("portable.native.cluster").open_cluster

    # Mock DNS and the HTTP transport. Use public-mode syntax without any network traffic.
    async def fixture_ip(host, port):
        assert (host, port) == ("alpha.example.org", 443)
        return "93.184.215.14"

    monkeypatch.setattr("ear_llm_gateway.openai_compatible.resolve_public_ip", fixture_ip)
    upstream = SyntheticModelHTTP()
    monkeypatch.setattr(
        model_policy,
        "AccountProfileProvider",
        lambda **kw: AccountProfileProvider(**kw, transport=httpx.MockTransport(upstream)),
    )
    data, conf, handoff = (tmp_path / name for name in ("data", "config", "handoff"))
    for path in (data, conf, handoff):
        path.mkdir(mode=0o700)
    initialize(data, conf / "api.json", handoff / "owner.json", 18683)
    account = AccountDirectory(data / "identity/accounts.json")
    owner = SecretStr(json.loads((handoff / "owner.json").read_bytes())["credential"])
    user = account.create(owner, subject="alpha").credential
    other = account.create(owner, subject="beta").credential
    pa.write_document(
        data / "module-runtime.json",
        {
            "version": 2,
            "modules": {
                "recording_upload": {
                    "services": {"storage.recording_publish": 1},
                    "accept_new": True,
                    "options": {"adapter_version": packets.VERSION},
                },
                "activity": {
                    "accept_new": True,
                    "services": {"model.generate": 1, "storage.transcript_extraction": 1},
                    "options": {"recording_profile": packets.PROFILE},
                },
            },
        },
    )
    origin = "http://127.0.0.1:18683"
    with (
        control.activate(bundle, data, conf / "api.json", open_cluster, compose=False) as (
            app,
            watch,
            _make_app,
        ),
        TestClient(app, base_url=origin) as api,
    ):
        backend, directory = watch.args
        for credential in (user, other):
            assert directory.request_initialization(credential) == "pending"
        assert pa.reconcile_once(pa.PortableConfig(backend.inventory), directory, backend) == {
            "alpha": "ready",
            "beta": "ready",
        }
        catalog, installations = watch.keywords["plan"]
        runner = host.ModuleHost(backend, directory, data, catalog, installations)
        worker = next(item for item in installations if item.identifier == "activity")
        a = {"Authorization": "Bearer " + user.get_secret_value(), "Origin": origin}
        b = {"Authorization": "Bearer " + other.get_secret_value(), "Origin": origin}
        # Three distinct activities across a full authorized UTC day. Recording stays OFF.
        from ear_storage_client.remote import RemoteStorageClient

        for clock in ("00:00", "00:10", "12:00", "12:10", "23:48", "23:58"):
            start = f"2026-01-01T{clock}:00Z"
            monkeypatch.setattr(packets, "START", start)
            request_id, ops, ctx = packets.packet(version=packets.VERSION + ".g1.a1.cpu-cpu-cpu")
            lane = backend.live["alpha"][0]
            with (
                runtime.http(backend.sockets / "alpha.sock") as transport,
                RemoteStorageClient(
                    backend.lane_ports["alpha"].tokens["recording_upload"],
                    lane.plan.storage_url,
                    transport=transport,
                ) as publisher,
            ):
                publisher.write(ops, ctx, request_id=request_id).check()
        interval = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z"}
        endpoint = "/v1/settings/module-controls/"
        for mod in ("activity_notes", "sequential_records"):
            assert (
                api.put(
                    endpoint + mod, headers=a, json={"enabled": True, "expected_revision": 1}
                ).status_code
                == 200
            )
        assert (
            api.put(
                endpoint + "activity",
                headers=a,
                json={
                    "enabled": True,
                    "expected_revision": 2,  # inherited application revision
                    "values": {
                        "allow_model_calls": True,
                        "window_start": interval["start"],
                        "window_end": interval["end"],
                    },
                },
            ).status_code
            == 200
        )
        detail = api.get(endpoint + "activity", headers=a).json()
        action = detail["manual_task"]
        assert action["interval"] == interval
        receipt = api.post(
            endpoint + "activity/actions/submit",
            headers=a,
            json={
                "request_id": new_id(),
                "confirm": True,
                "global_revision": action["global_revision"],
                "expected_revision": detail["revision"],
                "interval": interval,
            },
        )
        assert receipt.status_code in (200, 202)
        assert runner.invoke(worker, "beta", backend.live["beta"]) == "disabled"
        assert runner.invoke(worker, "alpha", backend.live["alpha"]) == "unavailable"
        assert not upstream.requests
        profile = {
            "expected_revision": 1,
            "base_url": "https://alpha.example.org/v1",
            "model": ALPHA[1],
            "api_key": ALPHA[2],
        }
        admin = {"Authorization": "Bearer " + owner.get_secret_value(), "Origin": origin}
        policy_path = "/v1/settings/model-policy"

        def switch(enabled):
            policy = api.get(policy_path, headers=admin).json()
            assert policy["allow_public_https"] is not enabled
            change = {
                "expected_revision": policy["revision"],
                "approved_base_urls": [],
                "allow_public_https": enabled,
            }
            assert api.put(policy_path, headers=admin, json=change).status_code == 200

        assert api.put(MODEL, headers=a, json=profile).status_code == 422
        switch(True)
        assert api.put(MODEL, headers=a, json=profile).status_code == 200
        from contextlib import ExitStack
        from time import monotonic, sleep

        # Wait for the independently committed outbox delivery, not a second model attempt.
        lane = backend.live["alpha"][0]
        with ExitStack() as probes:
            ports = backend.ports(worker, lane, runner.sockets, probes)
            assert ports["model.generate"].available(), "configured account gateway unavailable"
            switch(False)
            assert not ports["model.generate"].available()
            assert not api.get(MODEL, headers=a).json()["configured"]
            switch(True)
            assert ports["model.generate"].available()
            assert not upstream.requests
            reader = probes.enter_context(
                RemoteStorageClient(
                    backend.lane_ports["alpha"].tokens["activity"],
                    lane.plan.storage_url,
                    transport=runner.sockets.lane("alpha", lane.plan.storage_url)(),
                )
            )
            deadline = monotonic() + 10
            while reader.manual_feedback_event(receipt.json()["feedback_id"]) is None:
                assert monotonic() < deadline, "manual feedback event proof unavailable"
                sleep(0.1)
        assert runner.invoke(worker, "alpha", backend.live["alpha"]) == "processed"
        status = "/v1/feedback/" + receipt.json()["feedback_id"] + "/status"
        assert "succeeded" in api.get(status, headers=a).text
        assert api.get(status, headers=b).status_code == 404
        assert len(upstream.requests) == 6
        # The tool inherits the app switch. Revoke model consent, not browsing.
        assert (
            api.put(
                endpoint + "activity",
                headers=a,
                json={
                    "enabled": True,
                    "expected_revision": detail["revision"],
                    "values": {**detail["values"], "allow_model_calls": False},
                },
            ).status_code
            == 200
        )
        assert runner.invoke(worker, "alpha", backend.live["alpha"]) == "idle"
        notes = api.get("/v1/apps/activity_notes/records/artifact", headers=a)
        assert notes.status_code == 200 and "synthetic sentence" in notes.text
        assert len(notes.json()["items"]) == 3
        assert len(upstream.requests) == 6
