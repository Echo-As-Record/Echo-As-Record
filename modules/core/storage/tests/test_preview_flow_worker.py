"""Preview script smoke tests; integration opts in to disposable local Docker fixtures."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from ear_storage import AuthOperator, StorageService, migrate
from ear_storage.core_deployment import bootstrap_core, core_identity_policies
from ear_storage.http import create_app
from ear_storage.recording_publish import RecordingPublishPolicy
from ear_storage.relay import RelayStore, run_relay
from ear_storage_client import Query
from ear_storage_client.remote import RemoteStorageClient

from .conftest import TestDsn
from .test_account_event_isolation import _broker, _database
from .test_api_gateway_integration import loopback

SCRIPT = Path(__file__).resolve().parents[4] / "deploy/multiuser-preview/flow_worker.py"
SPEC = importlib.util.spec_from_file_location("preview_flow_worker", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
flow = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = flow
SPEC.loader.exec_module(flow)


def _config(path: Path, url: str = "http://127.0.0.1:8000", **config: str) -> Path:
    with path.open("x") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(
            {
                "lane": "a",
                "spool": str(path.parent / "spool"),
                "fixture_start": "2026-11-05T09:00:00Z",
                "storage_url": url,
                **{
                    key + "_token": ch * 43
                    for key, ch in zip(
                        ("recording", "extraction", "gateway", "feedback"), "ABCD", strict=True
                    )
                },
                **config,
            },
            stream,
        )
    return path


def _cli(config: Path, *args: str) -> dict:
    proc = subprocess.run(
        [sys.executable, "-B", str(SCRIPT), "--config", str(config), *args],
        check=False,
        timeout=90,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_wave_must_be_canonical_at_every_byte() -> None:
    raw = flow.synthetic_wav(101)
    assert len(raw) == 44 + 60 * 16_000 * 2
    assert flow.validate_wav(raw) == 101
    for invalid in (raw[:-1], raw + b"\0", raw[:100] + b"\0" + raw[101:], b"other audio"):
        with pytest.raises(flow.Refused, match="non_synthetic_wave_rejected"):
            flow.validate_wav(invalid)


def test_private_config_and_closed_destination(tmp_path: Path) -> None:
    path = _config(tmp_path / "lane.json")
    cfg = flow.Settings.read(path)
    assert cfg.sample("clip-108") == 108
    with pytest.raises(flow.Refused, match="unknown_clip"):
        cfg.sample("clip-109")
    path.chmod(0o644)
    with pytest.raises(flow.Refused, match="unsafe_private_file"):
        flow.Settings.read(path)
    for url in ("http://storage-a:8000", "https://storage-b", "https://outside.invalid"):
        with pytest.raises(flow.Refused, match="invalid_storage_origin"):
            flow._origin(url, "a")


def test_stock_intake_receipts_are_idempotent(tmp_path: Path) -> None:
    config = _config(tmp_path / "lane.json")
    assert _cli(config, "init")["status"] == "init"
    assert _cli(config, "status", "clip-101")["state"] == "not_submitted"
    receipt = _cli(config, "submit", "clip-101")
    assert receipt["state"] == "queued"
    assert _cli(config, "init")["status"] == "init"
    assert _cli(config, "submit", "clip-101") == receipt
    assert _cli(config, "status", "clip-101") == receipt


@pytest.mark.postgres
@pytest.mark.nats
@pytest.mark.skipif(sys.platform != "linux", reason="Linux native recording worker")
def test_own_receipt_reaches_stock_extraction_and_gateway(
    postgres_server: TestDsn, tmp_path: Path
) -> None:
    if os.environ.get("EAR_RUN_NATS_TESTS") != "1":
        pytest.skip("requires EAR_RUN_NATS_TESTS=1 (isolated Docker)")
    if os.environ.get("EAR_NATS_TEST_DSN"):
        pytest.fail("external brokers are not allowed")
    with _database(postgres_server) as dsn, _broker() as broker:
        migrate(dsn)
        bootstrap_core(dsn)
        operator = AuthOperator(dsn)
        policies = core_identity_policies()

        def issue(role: str) -> str:
            policy = policies[role]
            principal = operator.issue_principal(
                policy.module, read_types=policy.reads, subscribe_types=policy.subscriptions
            )
            for consumer in policy.consumers:
                operator.reserve_consumer_identity(consumer, principal.principal_id)
            return principal.token

        publisher = operator.issue_principal("adapter")
        extraction, gateway, api = (
            issue(role) for role in ("extraction", "llm_gateway", "api_user")
        )
        storage = StorageService(
            dsn,
            relay_config=broker,
            recording_publish_policy=RecordingPublishPolicy(publisher.principal_id, flow.PROFILE),
        )
        relay = RelayStore(dsn, broker)
        with loopback(create_app(storage)) as url:
            config = _config(
                tmp_path / "lane.json",
                url,
                recording_token=publisher.token,
                extraction_token=extraction,
                gateway_token=gateway,
                feedback_token=api,
            )
            _cli(config, "init")
            receipt = _cli(config, "submit", "clip-101")
            _cli(config, "once")
            published = _cli(config, "status", "clip-101")
            assert published["state"] == "succeeded"
            assert published["receipt_id"] == receipt["receipt_id"]
            assert published["audio_ref_id"] and published["feedback_id"]
            # Simulate other valid account-local feedback in the same time window.
            # The worker must not admit it just because the interval is allowed.
            unrelated = replace(flow.Settings.read(config), lane="b")
            with RemoteStorageClient(api, url, module="api") as client:
                flow.submit_feedback(unrelated, client, 101)
                assert client.get(unrelated.identity("feedback:101")) is not None
            asyncio.run(run_relay(relay, once=True))
            _cli(config, "once")
            _cli(config, "once")
            assert _cli(config, "submit", "clip-101") == published
            with RemoteStorageClient(api, url, module="api") as client:
                (run,) = client.query(Query("extraction_run")).items
                assert run.payload["status"] == "succeeded", run.payload["error"]
                assert run.payload["root_feedback_id"] == published["feedback_id"]
                (activity,) = client.query(Query("activity")).items
                (artifact,) = client.query(Query("artifact")).items
                assert activity.payload["title_md"] == "Synthetic waveform 101"
                assert artifact.payload["activity_id"] == activity.id
            with RemoteStorageClient(gateway, url, module="llm_gateway") as client:
                calls = client.query(Query("llm_call")).items
                assert {call.payload["purpose"] for call in calls} == {"segmentation", "generation"}
                assert all(call.payload["status"] == "success" for call in calls)
