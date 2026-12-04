"""Split layout reconciliation with synthetic services and real stock persistence."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from ear_adapter.recording_intake import RecordingIntake
from ear_api.multiuser import MultiuserSettings
from ear_api.private_settings import PrivateSettingsFile

from modules.core.api.tests.test_dynamic_accounts import STORE_C, C, Environment
from modules.core.api.tests.test_dynamic_accounts import env as env
from modules.core.api.tests.test_multiuser import ORIGIN

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import mapped_lane_layout as helper
    import mapped_layout_client as client
    from test_provision_accounts import config, provision
finally:
    sys.path.pop(0)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux layout provisioner")


@pytest.fixture
def split(env: Environment, tmp_path):
    env.enroll(C)
    host = tmp_path / "host"
    host.mkdir(0o700)
    cfg = config(host)
    assert cfg.inventory is not None
    inv = cfg.inventory.model_copy(
        update={
            "account_directory_file": env.config["account_directory_file"],
            "managed_runtime_directory": env.registry,
            "policy_root": env.config["account_module_settings_directory"],
            "public_origin": ORIGIN,
        }
    )
    cfg = provision.HostConfig(enabled=True, inventory=inv)
    api_config = tmp_path / "api.json"
    provision.write_document(api_config, json.loads(json.dumps(env.config, default=str)))

    def is_unclaimed(subject):
        # Test views share a UID; the target needs a probe in the verified API view.
        return not any(os.path.lexists(p) for p in (env.target(subject), env.resources / subject))

    backend = client.MappedLayoutClient(
        inv,
        env.resources,
        (sys.executable, "-I", "-B", str(HERE / "mapped_lane_layout.py")),
        api_config,
        Mock(return_value=True),
        Mock(side_effect=is_unclaimed),
    )
    lifecycle = Mock(wraps=env.directory)
    lifecycle.finish_initialization.side_effect = AssertionError("host CAS is forbidden")
    services = Mock(return_value=provision.VerifiedLane(STORE_C))
    return cfg, backend, lifecycle, services


def _stock_exchange(env):
    settings = MultiuserSettings.model_validate(env.config)

    def exchange(_client, operation, frame):
        model = helper.PublishRequest if operation == "publish" else helper.LaneRequest
        status = helper.run(settings, operation, model.model_validate_json(frame))
        return provision._encode({"status": status})

    return Mock(side_effect=exchange)


@pytest.mark.parametrize("loss", [None, "prepare", "before-cas", "after-cas"])
def test_stock_split_flow_and_lost_result(env, split, monkeypatch, capsys, loss):
    cfg, adapter, lifecycle, services = split
    root = adapter.inventory.managed_runtime_resources_directory / C
    spool = env.resources / C / "spool"
    exchange = _stock_exchange(env)
    arm = Mock(side_effect=RecordingIntake.arm_new_uploads)
    put = PrivateSettingsFile.write
    lost_descriptor_inode = []

    def lose_write(store, fd, data):
        put(store, fd, data)
        if store.path == env.target(C):
            lost_descriptor_inode.append(store.path.stat().st_ino)
            raise OSError("fixture lost descriptor result")

    def call(adapter, op, frame):
        if loss == "before-cas" and op == "publish" and not lost_descriptor_inode:
            with monkeypatch.context() as patch:
                patch.setattr(PrivateSettingsFile, "write", lose_write)
                return exchange(adapter, op, frame)
        reply = exchange(adapter, op, frame)
        if (loss, op) in {("prepare", "prepare"), ("after-cas", "publish")}:
            # Simulate transport failure holding both credential-bearing input and output.
            raise OSError(frame.decode())
        return reply

    def service(lane, check):
        assert lane.root == root and (root / "plan.json").exists()
        assert (root / "extraction-state").is_dir()
        assert (spool / "intake.sqlite3").exists()
        assert env.directory.runtime_status(C) == ("active", "pending")
        check()
        return provision.VerifiedLane(STORE_C)

    services.side_effect = service
    monkeypatch.setattr(client.MappedLayoutClient, "_exchange", call)
    monkeypatch.setattr(RecordingIntake, "arm_new_uploads", lambda self: arm(self))

    def reconcile():
        return provision.reconcile_once(cfg, lifecycle, services, layout=adapter)

    result = reconcile()
    expected_ops = ["prepare"]
    if loss == "prepare":
        expected_ops.append("verify")
    expected_ops.append("publish")
    assert [call.args[1] for call in exchange.call_args_list] == expected_ops
    if loss == "before-cas":
        assert result == {C: "retry"}
        assert env.directory.runtime_status(C) == ("active", "pending")
        assert reconcile() == {C: "ready"}
        expected_ops += ["verify", "publish"]
        assert env.target(C).stat().st_ino == lost_descriptor_inode[0]
    else:
        assert result == {C: "ready"}
    assert [call.args[1] for call in exchange.call_args_list] == expected_ops
    assert reconcile() == {}
    arm.assert_called_once()
    lifecycle.finish_initialization.assert_not_called()
    lifecycle.runtime_status.assert_called_with(C)
    assert env.directory.runtime_status(C) == ("active", "ready")
    assert not any((root / name).exists() for name in ("spool", "intake.json", "model-profile"))
    assert not (env.resources / C / "plan.json").exists()
    dto = json.loads(env.target(C).read_bytes())
    assert dto["account"]["recording_intake_root"] == str(spool)
    assert dto["model_profile_file"] == str(env.resources / C / "model-profile/profile.json")
    assert capsys.readouterr() == ("", "")


def test_failed_prepare_missing_receipt_never_prepares_again(env, split, monkeypatch):
    cfg, adapter, lifecycle, services = split
    exchange = Mock(side_effect=OSError("lost at an indeterminate point"))
    monkeypatch.setattr(client.MappedLayoutClient, "_exchange", lambda *args: exchange(*args))
    for _ in range(2):
        assert provision.reconcile_once(cfg, lifecycle, services, layout=adapter) == {C: "unknown"}
    assert [call.args[1] for call in exchange.call_args_list] == ["prepare", "verify", "verify"]
    services.assert_not_called()
    lifecycle.finish_initialization.assert_not_called()
    assert not (env.resources / C).exists() and not env.target(C).exists()


@pytest.mark.parametrize("presence", ["descriptor", "resources"])
def test_mapped_absence_required_before_minting_plan(env, split, monkeypatch, presence):
    cfg, adapter, lifecycle, services = split
    target = env.target(C) if presence == "descriptor" else env.resources / C
    target.symlink_to("missing")  # A dangling path is not proof of absence.
    exchange = Mock()
    monkeypatch.setattr(client.MappedLayoutClient, "_exchange", lambda *args: exchange(*args))
    assert provision.reconcile_once(cfg, lifecycle, services, layout=adapter) == {C: "unknown"}
    assert not (adapter.inventory.managed_runtime_resources_directory / C / "plan.json").exists()
    exchange.assert_not_called()
    services.assert_not_called()


def test_no_path_alias_or_unverified_launch(env, split, monkeypatch):
    cfg, adapter, lifecycle, services = split
    exchange = Mock()
    monkeypatch.setattr(client.MappedLayoutClient, "_exchange", lambda *args: exchange(*args))
    for path in (adapter.inventory.managed_runtime_resources_directory, env.registry):
        with pytest.raises(ValueError, match="disjoint"):
            provision.reconcile_once(
                cfg, lifecycle, services, layout=replace(adapter, resource_root=path)
            )
    with pytest.raises(ValueError, match="not verified"):
        provision.reconcile_once(
            cfg, lifecycle, services, layout=replace(adapter, view_is_verified=lambda *_: False)
        )
    exchange.assert_not_called()
    services.assert_not_called()
    assert lifecycle.mock_calls == []
    assert not list(adapter.inventory.managed_runtime_resources_directory.iterdir())


def test_plan_pins_mapped_root_and_rejects_legacy_fallback(env, split, monkeypatch):
    cfg, adapter, lifecycle, services = split
    exchange = _stock_exchange(env)
    monkeypatch.setattr(client.MappedLayoutClient, "_exchange", lambda *args: exchange(*args))
    services.side_effect = OSError("fixture stops before publish")
    assert provision.reconcile_once(cfg, lifecycle, services, layout=adapter) == {C: "retry"}
    resources = env.resources.rename(env.resources.with_name("original"))
    env.resources.mkdir(0o700)  # Same path, different inode.
    assert provision.reconcile_once(cfg, lifecycle, services, layout=adapter) == {C: "unknown"}
    assert provision.reconcile_once(cfg, lifecycle, services) == {C: "unknown"}
    assert (resources / C / "spool/intake.sqlite3").exists()
    assert not list(env.resources.iterdir())
    services.assert_called_once()
    exchange.assert_called_once()


def test_real_private_pipe_passes_only_fixed_args_and_narrow_frames(split, tmp_path, capfd):
    _, adapter, _, _ = split
    password = "p" * 43
    binding = "b" * 43
    plan = provision.Plan(
        subject=C,
        claim="a" * 24,
        fingerprint="b" * 64,
        binding_token=binding,
        pg_password=password,
        nats_token="n" * 43,
        storage_port=18292,
        gateway_port=18294,
        nats_port=18295,
    )
    argv_prefix = (sys.executable, "-I", "-B", str(tmp_path / "fixture.py"))
    Path(argv_prefix[-1]).write_text(
        f"""
import json, os, sys
assert sys.flags.isolated and sys.flags.dont_write_bytecode
assert os.environ.keys() <= {{"LC_CTYPE"}} and os.getcwd() == "/"
assert not any(os.isatty(fd) for fd in (0, 1, 2))
assert len(sys.argv) == 3 and sys.argv[2] == {str(adapter.api_config)!r}
op = sys.argv[1]
assert op in ("prepare", "verify", "publish")
body = sys.stdin.buffer.read(1025)
expected = {{"version": 1, "subject": {C!r}, "claim": {plan.claim!r}}}
if op == "publish":
    expected.update(storage_port=18292, binding_token={binding!r}, storage_token={STORE_C!r})
assert json.loads(body) == expected
if op == "publish":
    sys.stderr.buffer.write(body)  # Must never reach the host's logs.
    sys.stdout.buffer.write(body)  # Unexpected output is a lost result, not exposed.
else:
    print(json.dumps({{"status": {{"prepare": "prepared", "verify": "verified"}}[op]}},
                     separators=(",", ":")))
"""
    )
    verified_view = Mock(return_value=True)
    adapter = replace(adapter, launcher=argv_prefix, view_is_verified=verified_view)
    adapter.prepare(plan)
    adapter.verify(plan)
    with pytest.raises(
        provision.UnknownOutcome, match=r"^mapped layout result unavailable$"
    ) as err:
        adapter.publish(plan, provision.VerifiedLane(STORE_C))
    assert err.value.__context__ is None
    verified_view.assert_called_with(
        adapter.inventory, adapter.resource_root, argv_prefix, adapter.api_config
    )
    assert verified_view.call_count == 3
    assert capfd.readouterr() == ("", "")


@pytest.mark.parametrize("readback_fails", [False, True])
def test_publish_ack_never_substitutes_for_authoritative_readback(
    env, split, monkeypatch, readback_fails
):
    cfg, adapter, lifecycle, services = split
    exchange = _stock_exchange(env)
    publishes = []

    def call(adapter, op, frame):
        if op != "publish":
            return exchange(adapter, op, frame)
        publishes.append(op)
        if readback_fails:
            exchange(adapter, op, frame)  # CAS really landed but the directory relay is down.
            lifecycle.runtime_status.side_effect = OSError("fixture readback down")
            raise OSError("fixture lost mapped ack")
        return b'{"status":"ready"}\n'  # No authoritative CAS happened.

    monkeypatch.setattr(client.MappedLayoutClient, "_exchange", call)
    assert provision.reconcile_once(cfg, lifecycle, services, layout=adapter) == {C: "unknown"}
    assert publishes == ["publish"]
    lifecycle.finish_initialization.assert_not_called()
    assert env.target(C).exists() == readback_fails
    assert env.directory.runtime_status(C) == ("active", "ready" if readback_fails else "pending")


def test_lost_publish_will_not_retry_with_a_different_storage_identity(env, split, monkeypatch):
    cfg, adapter, lifecycle, services = split
    exchange = _stock_exchange(env)
    ops = []

    def call(adapter, op, frame):
        ops.append(op)
        if op == "publish" and ops.count(op) == 1:
            raise OSError("fixture lost result before CAS")
        return exchange(adapter, op, frame)

    monkeypatch.setattr(client.MappedLayoutClient, "_exchange", call)
    assert provision.reconcile_once(cfg, lifecycle, services, layout=adapter) == {C: "retry"}
    services.return_value = provision.VerifiedLane("z" * 43)
    assert provision.reconcile_once(cfg, lifecycle, services, layout=adapter) == {C: "unknown"}
    assert ops == ["prepare", "publish", "verify"]
    assert env.directory.runtime_status(C) == ("active", "pending")
    assert not env.target(C).exists()


def test_lifecycle_change_in_service_verification_never_publishes(env, split, monkeypatch):
    cfg, adapter, lifecycle, services = split
    exchange = _stock_exchange(env)
    monkeypatch.setattr(client.MappedLayoutClient, "_exchange", lambda *args: exchange(*args))

    def service(_lane, check):
        check()
        env.directory.disable(env.admin, subject=C, expected_revision=1)
        return provision.VerifiedLane(STORE_C)

    services.side_effect = service
    assert provision.reconcile_once(cfg, lifecycle, services, layout=adapter) == {C: "stopped"}
    assert [call.args[1] for call in exchange.call_args_list] == ["prepare"]
    lifecycle.finish_initialization.assert_not_called()
    assert not env.target(C).exists()
