"""C32 tests: real account directory; opt-in disposable PostgreSQL and JetStream."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import stat
import subprocess
import sys
import time
from pathlib import Path

import httpx
import psycopg
import pytest
from ear_api.account_directory import AccountDirectory
from ear_api.account_model_settings import AccountModelSettings
from ear_api.config import Settings
from ear_contracts import new_id
from ear_extraction.domain import Rule
from ear_storage_client import Context, Create
from ear_storage_client.remote import RemoteStorageClient
from nats.aio.client import Client
from nats.errors import Error as NatsError
from nats.js.errors import NotFoundError
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from modules.core.storage.tests.conftest import postgres_server  # noqa: F401

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import provision_accounts as provision
    import provision_local as local
finally:
    sys.path.pop(0)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux host provisioning")
BASE = "https://models.example.test/v1"


def config(tmp_path: Path, *, dsn: str = "placeholder", image: str = "sha256:" + "a" * 64):
    paths = [tmp_path / p for p in ("directory", "published", "resources", "policy")]
    for path in paths:
        path.mkdir(mode=0o700)
    directory, published, resources, policy = paths
    return provision.HostConfig(
        enabled=True,
        inventory=provision.HostInventory(
            account_directory_file=directory / "accounts.json",
            managed_runtime_directory=published,
            managed_runtime_resources_directory=resources,
            policy_root=policy,
            public_origin="http://127.0.0.1:8787",
            postgres_admin_dsn=dsn,
            nats_image=image,
            approved_model_base_urls=(BASE,),
            recording=provision.Recording(
                adapter_version="ear-native/0.1.0+fixture",
                launcher_argv=(sys.executable, "-I"),
                ffmpeg_path=sys.executable,
                ffprobe_path=sys.executable,
            ),
        ),
    )


def _accounts(inventory):
    account_dir = AccountDirectory(inventory.account_directory_file)
    admin = account_dir.bootstrap(subject="operator").credential
    for name in ("alpha", "beta"):
        credential = account_dir.create(admin, subject=name).credential
        assert account_dir.request_initialization(credential) == "pending"
    return account_dir, admin


@pytest.mark.parametrize(
    "legacy,expected",
    [
        ({}, "0472b1452ec589299bb1b278e24023e9f779c36cdfe262bc7c280ff7bb1056bf"),
        ({"max_lanes": 1}, "664092df7662c8a199b418a27cac95bb673be9ca8613761b15babbbed8332fb5"),
        ({"max_lanes": 8}, "0472b1452ec589299bb1b278e24023e9f779c36cdfe262bc7c280ff7bb1056bf"),
    ],
)
def test_legacy_inventory_fingerprint_unchanged(legacy, expected):
    inventory = provision.HostInventory.model_validate(
        dict(
            account_directory_file="/fixture/identity/accounts.json",
            managed_runtime_directory="/fixture/published",
            managed_runtime_resources_directory="/fixture/resources",
            policy_root="/fixture/policy",
            public_origin="http://127.0.0.1:8787",
            postgres_admin_dsn="fixture-only",
            nats_image="sha256:" + "a" * 64,
            approved_model_base_urls=["https://models.invalid"],
            recording=dict(
                adapter_version="ear-native/1.0.0+fixture",
                launcher_argv=["/fixture/run"],
                ffmpeg_path="/fixture/ffmpeg",
                ffprobe_path="/fixture/ffprobe",
            ),
            **legacy,
        )
    )
    assert inventory.fingerprint() == expected


def test_disabled_model_policy_roundtrip_and_exact_projection(tmp_path):
    default = config(tmp_path).inventory
    assert default is not None
    assert default.lane_model_policy() == {"approved_base_urls": [BASE]}
    raw = default.model_dump()
    assert "account_models_disabled" not in raw
    off = provision.HostInventory.model_validate(
        raw | {"account_models_disabled": True, "approved_model_base_urls": []}
    )
    assert off.lane_model_policy() == {"account_models_disabled": True, "approved_base_urls": []}
    assert provision.HostInventory.model_validate_json(
        off.model_dump_json()
    ).account_models_disabled
    for bad in (
        {"approved_model_base_urls": []},
        {"account_models_disabled": True},
        {"account_models_disabled": 1, "approved_model_base_urls": []},
    ):
        with pytest.raises(ValueError):
            provision.HostInventory.model_validate(raw | bad)


def test_disabled_without_dependencies_or_access(tmp_path):
    config_path = tmp_path / "config.json"
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    config_path = private / config_path.name
    provision.write_document(config_path, {"version": 1})
    assert provision.reconcile_once(provision.HostConfig(), None, None) == {}
    run = subprocess.run(
        [
            sys.executable,
            str(HERE / "provision_accounts.py"),
            "--config",
            str(config_path),
            "--once",
        ],
        timeout=8,
        capture_output=True,
        check=True,
    )
    assert json.loads(run.stdout) == {"status": "disabled"}
    assert not run.stderr
    config_path.chmod(0o644)
    run = subprocess.run(
        [
            sys.executable,
            str(HERE / "provision_accounts.py"),
            "--config",
            str(config_path),
            "--once",
        ],
        timeout=8,
        capture_output=True,
        check=False,
    )
    assert run.returncode == 1 and not run.stderr
    assert json.loads(run.stdout) == {"status": "unavailable"}


def test_retries_keep_plan_and_private_descriptor(tmp_path):
    cfg = config(tmp_path)
    inv = cfg.inventory
    directory, _ = _accounts(inv)
    seen = {}

    def backend(lane, check):
        check()
        before = seen.get(lane.plan.subject)
        if before is None:
            seen[lane.plan.subject] = lane.plan, secrets.token_urlsafe(32)
            raise RuntimeError("transient verified-safe retry")
        assert before[0] == lane.plan
        return provision.VerifiedLane(before[1])

    root = inv.managed_runtime_directory
    assert provision.reconcile_once(cfg, directory, backend) == {"alpha": "retry", "beta": "retry"}
    assert not list(root.iterdir())
    assert provision.reconcile_once(cfg, directory, backend) == {"alpha": "ready", "beta": "ready"}
    dtos = [provision.read_document(root / f"{s}.json") for s in seen]
    for s, dto in zip(seen, dtos, strict=True):
        path = root / f"{s}.json"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert set(dto) == {"version", "account", "model_profile_file"} and dto["version"] == 1
        account = Settings.model_validate(dto["account"])
        profile = Path(dto["model_profile_file"])
        assert account.recording_owner.subject == s
        assert (
            account.recording_intake_root == inv.managed_runtime_resources_directory / s / "spool"
        )
        assert account.recording_intake_root != profile.parent
        assert AccountModelSettings(profile, (BASE,)).read()["configured"] is False
        assert directory.runtime_status(s) == ("active", "ready")
        assert (
            json.loads(
                (profile.parents[1] / "worker-policy" / "module-center-state.json").read_text()
            )["recording_upload_enabled"]
            is False
        )
    assert dtos[0]["account"]["storage_url"] != dtos[1]["account"]["storage_url"]
    assert seen["alpha"][1] != seen["beta"][1]
    assert provision.reconcile_once(cfg, directory, backend) == {}


def test_cold_open_above_old_physical_limit_preserves_every_lane(tmp_path):
    cfg = config(tmp_path)
    inv = cfg.inventory.model_copy(update={"max_lanes": 1})
    cfg = cfg.model_copy(update={"inventory": inv})
    directory = AccountDirectory(inv.account_directory_file)
    owner = directory.bootstrap(subject="owner").credential
    names = [f"member{i}" for i in range(18)]
    for name in names:
        bearer = directory.create(owner, subject=name).credential
        assert directory.request_initialization(bearer) == "pending"
    plans = []

    def backend(lane, check):
        check()
        plans.append(lane.plan)
        return provision.VerifiedLane(secrets.token_urlsafe(32))

    assert provision.reconcile_once(cfg, directory, backend) == dict.fromkeys(names, "ready")
    assert {p.subject for p in plans} == set(names)
    assert len(
        {port for p in plans for port in (p.nats_port, p.storage_port, p.gateway_port)}
    ) == 3 * len(names)
    assert len({p.binding_token for p in plans}) == len(names)
    assert {p.name for p in inv.managed_runtime_resources_directory.iterdir()} == set(names)


def test_lifecycle_change_during_work_and_finish(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    inv = cfg.inventory
    directory, admin = _accounts(inv)
    real_finish = directory.finish_initialization

    def finish(subject, *, ready):
        actor = directory.read_account(admin, subject=subject)
        directory.disable(admin, subject=subject, expected_revision=actor.revision)
        return real_finish(subject, ready=ready)

    monkeypatch.setattr(directory, "finish_initialization", finish)

    def backend(lane, check):
        if lane.plan.subject == "alpha":
            actor = directory.read_account(admin, subject="alpha")
            directory.remove(admin, subject="alpha", expected_revision=actor.revision)
            check()
        return provision.VerifiedLane(secrets.token_urlsafe(32))

    assert provision.reconcile_once(cfg, directory, backend) == {
        "alpha": "stopped",
        "beta": "stopped",
    }
    assert not list(inv.managed_runtime_directory.iterdir())
    assert directory.runtime_status("alpha")[0] == "removed"
    assert directory.runtime_status("beta")[0] == "disabled"


def test_lost_finish_reply_does_not_remove_ready_binding(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    inv = cfg.inventory
    directory, _ = _accounts(inv)
    finish = directory.finish_initialization

    def lost(subject, *, ready):
        finish(subject, ready=ready)
        raise OSError("lost reply")

    monkeypatch.setattr(directory, "finish_initialization", lost)
    result = provision.reconcile_once(
        cfg, directory, lambda *_: provision.VerifiedLane(secrets.token_urlsafe(32))
    )
    assert result == {"alpha": "ready", "beta": "ready"}
    assert len(list(inv.managed_runtime_directory.iterdir())) == 2


@pytest.mark.postgres
@pytest.mark.nats
def test_real_lane_isolation_repeat_and_uncertain_issue(tmp_path, request, monkeypatch):
    if os.environ.get("EAR_RUN_NATS_TESTS") != "1":
        pytest.skip("requires EAR_RUN_NATS_TESTS=1 (isolated Docker)")
    if os.environ.get("EAR_RUN_POSTGRES_TESTS") != "1" or os.environ.get("EAR_NATS_TEST_DSN"):
        pytest.fail("requires disposable PostgreSQL and NATS")
    pg = request.getfixturevalue("postgres_server")
    options = conninfo_to_dict(pg)
    options.pop("connect_timeout")
    image = local._docker("image", "inspect", "--format", "{{.Id}}", "nats:2.11-alpine")
    assert image.returncode == 0
    cfg = config(tmp_path, dsn=make_conninfo(**options), image=image.stdout.strip())
    inv = cfg.inventory
    directory, admin = _accounts(inv)
    gamma = directory.create(admin, subject="gamma").credential
    directory.request_initialization(gamma)
    real = local.LocalLaneBackend(inv)
    verified = {}

    def backend(lane, check):
        subject = lane.plan.subject
        if subject == "gamma":
            # Fail AFTER the real commit but BEFORE the caller can persist its token.
            orig = local.AuthOperator.issue_principal

            def lost(self, *args, **kwargs):
                orig(self, *args, **kwargs)
                raise OSError("lost issuance response")

            with monkeypatch.context() as patch:
                patch.setattr(local.AuthOperator, "issue_principal", lost)
                return real(lane, check)
        result = real(lane, check)
        assert result == verified.setdefault(subject, result)
        if subject == "alpha" and directory.runtime_status("beta")[1] == "pending":
            raise RuntimeError("recoverable interruption before binding publication")
        return result

    def lane(subject):
        root = inv.managed_runtime_resources_directory / subject
        return provision.Lane(
            provision.Plan.model_validate(provision.read_document(root / "plan.json")), root
        )

    def cleanup():
        for root in inv.managed_runtime_resources_directory.iterdir():
            if (root / "plan.json").is_file():
                owned = lane(root.name)
                local._command(
                    ["/usr/bin/systemctl", "--user", "stop", local.SystemdServices.unit(owned)]
                )
                container = local._inspect(owned.plan.name + "_nats")
                if container is not None:
                    assert container["Config"]["Labels"][local._LABEL] == owned.plan.claim
                    assert local._docker("rm", "--force", container["Id"]).returncode == 0

    try:
        # Let exceptions from the real backend surface as sanitized stage/type,
        # rather than hiding them behind a per-lane reconcile "retry".
        errors = []

        def observe(lane, check):
            try:
                return backend(lane, check)
            except provision.UnknownOutcome:
                raise
            except Exception as exc:
                frame = exc.__traceback__
                while frame.tb_next:
                    frame = frame.tb_next
                errors.append(
                    (
                        lane.plan.subject,
                        type(exc).__name__,
                        Path(frame.tb_frame.f_code.co_filename).name,
                        frame.tb_lineno,
                    )
                )
                raise

        assert provision.reconcile_once(cfg, directory, observe) == {
            "alpha": "retry",
            "beta": "ready",
            "gamma": "unknown",
        }, errors
        a, b, g = map(lane, ("alpha", "beta", "gamma"))
        before = provision.read_document(a.root / "broker.json")
        assert set(verified) == {"alpha", "beta"}
        private = tmp_path / "config"
        private.mkdir(mode=0o700)
        config_path = private / "inventory.json"
        host_document = cfg.model_dump(mode="json")
        host_document["inventory"]["postgres_admin_dsn"] = inv.postgres_admin_dsn.get_secret_value()
        provision.write_document(config_path, host_document)
        run = subprocess.run(
            [
                sys.executable,
                str(HERE / "provision_accounts.py"),
                "--config",
                str(config_path),
                "--once",
            ],
            timeout=25,
            capture_output=True,
            check=False,
        )
        assert run.returncode == 1 and not run.stderr  # Gamma still has an unknown issuance.
        assert json.loads(run.stdout)["lanes"] == {"alpha": "ready", "gamma": "unknown"}
        assert provision.read_document(a.root / "broker.json") == before
        assert provision.reconcile_once(cfg, directory, observe) == {"gamma": "unknown"}
        assert not (inv.managed_runtime_directory / "gamma.json").exists()
        dsn = {
            item.plan.subject: provision.read_document(item.root / "services.json")["dsn"]
            for item in (a, b)
        }
        broken_dsn = make_conninfo(pg, dbname=g.plan.name)
        with psycopg.connect(broken_dsn) as conn:
            assert conn.execute("SELECT count(*) FROM storage.principals").fetchone() == (1,)
        for own, peer in ((a, b), (b, a)):
            credentials = verified[own.plan.subject].storage_token
            with httpx.Client(trust_env=False) as client:
                headers = {"Authorization": "Bearer " + credentials}
                assert (
                    client.get(own.plan.storage_url + "/v1/identity", headers=headers).status_code
                    == 200
                )
                assert (
                    client.get(peer.plan.storage_url + "/v1/identity", headers=headers).status_code
                    == 401
                )
            foreign = make_conninfo(dsn[own.plan.subject], dbname=peer.plan.name)
            with (
                pytest.raises(psycopg.OperationalError, match="permission denied for database"),
                psycopg.connect(foreign),
            ):
                pytest.fail("foreign PostgreSQL login")
            with psycopg.connect(dsn[own.plan.subject]) as conn:
                assert conn.execute("SELECT count(*) FROM storage.principals").fetchone() == (4,)
                assert conn.execute(
                    "SELECT count(*) FROM storage.consumers WHERE ready"
                ).fetchone() == (1,)

            async def reject_foreign(own, peer):
                client = Client()

                async def quiet(_error):
                    pass

                try:
                    with pytest.raises(NatsError, match="Authorization Violation"):
                        await client.connect(
                            servers=list(local.relay_config(peer).servers),
                            token=own.plan.nats_token,
                            connect_timeout=2,
                            allow_reconnect=False,
                            error_cb=quiet,
                        )
                finally:
                    await client.close()

            asyncio.run(reject_foreign(own, peer))
        # A real Storage commit must traverse this lane's running relay, not
        # the peer's otherwise identically named JetStream stream.
        extraction = provision.read_document(a.root / "identities" / "extraction.json")
        with RemoteStorageClient(extraction["token"], a.plan.storage_url) as storage:
            (event,) = (
                storage.write(
                    [
                        Create(
                            "rule",
                            new_id(),
                            Rule(scope="Isolated sample", instruction="Make notes").model_dump(
                                mode="json"
                            ),
                        ),
                    ],
                    Context.system(),
                )
                .check()
                .events
            )

        async def read_stream(lane, *, expected):
            client = Client()
            cfg = local.relay_config(lane)
            try:
                await client.connect(
                    servers=list(cfg.servers),
                    token=cfg.token,
                    connect_timeout=2,
                    allow_reconnect=False,
                )
                js = client.jetstream(timeout=2)
                subject = cfg.prefix + ".data_changed.rule.extraction"
                if not expected:
                    # Every lane now publishes its own default notes rule.
                    # Verify that it did not receive the other lane's newly written rule.
                    seeded = provision.read_document(lane.root / "managed-notes-rule.json")
                    assert seeded is not None
                    message = await js.get_last_msg(cfg.stream, subject)
                    payload = json.loads(message.data)
                    assert payload["data_id"] == seeded["rule_id"]
                    assert payload["event_id"] != event.event_id
                    return
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    try:
                        message = await js.get_last_msg(cfg.stream, subject)
                    except NotFoundError:
                        await asyncio.sleep(0.1)
                    else:
                        if json.loads(message.data)["event_id"] == event.event_id:
                            return
                        await asyncio.sleep(0.1)
                pytest.fail("the lane relay did not publish a real outbox event")
            finally:
                await client.close()

        asyncio.run(read_stream(a, expected=True))
        asyncio.run(read_stream(b, expected=False))
    finally:
        cleanup()
