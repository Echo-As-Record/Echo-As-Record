"""Renderer contract: synthetic inputs only; never starts or queries Docker."""

import json
import os
import runpy
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

RENDER = Path(__file__).resolve().parents[1] / "deploy/account-runtime/render.py"
IMAGE = "sha256:" + "7" * 64


def inventory() -> dict[str, Any]:
    result: dict[str, Any] = {
        "version": 1,
        "resources": {
            "networks": {},
            "volumes": {},
            "assets": {"weights-v2": {"name": "runtime-weights-v2"}},
        },
        "profiles": {
            "custom-profile": {
                "image": IMAGE,
                "entrypoint": ["python", {"image_path": "/bundle/process.py"}],
                "argv": [
                    "--settings",
                    {"secret": "module.json"},
                    "--state",
                    {"mount": "state"},
                    "--models",
                    {"mount": "weights"},
                ],
                "uid": 10001,
                "gid": 10002,
                "cpu_millis": 625,
                "memory_mib": 256,
                "workdir": "/bundle",
                "environment": ["BROKER_URL", "LEGACY_TOKEN"],
                "secrets": ["module.json"],
                "mounts": {"state": {"target": "/data", "read_only": False}},
                "assets": {"weights": {"resource": "weights-v2", "target": "/weights"}},
            },
        },
        "accounts": {},
    }
    for account in ("cedar", "cedar-ridge"):
        prefix = "EAR_ACCOUNT_" + account.upper().replace("-", "_") + "__"
        net = f"{account}-net"
        volume = f"{account}-state"
        result["resources"]["networks"][net] = {"name": f"runtime-{net}", "account": account}
        result["resources"]["volumes"][volume] = {"name": f"runtime-{volume}", "account": account}
        result["accounts"][account] = {
            "network": net,
            "volumes": {"state": volume},
            "modules": {
                "some-tool": {
                    "profile": "custom-profile",
                    "environment": {
                        "BROKER_URL": prefix + "ENDPOINT",
                        "LEGACY_TOKEN": prefix + "TOKEN",
                    },
                    "secrets": {"module.json": prefix + "SETTINGS"},
                },
            },
        }
    return result


def run(
    tmp_path: Path, config: dict[str, Any] | str, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    source = tmp_path / "inventory.json"
    source.write_text(config if isinstance(config, str) else json.dumps(config), encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(RENDER), str(source), *args],
        check=False,
        capture_output=True,
        text=True,
        env=os.environ | (env or {}),
    )


def read(tmp_path: Path, config: dict[str, Any]) -> dict[str, Any]:
    result = run(tmp_path, config)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    return json.loads(result.stdout)


def test_arbitrary_stock_profile_twice_with_private_runtime_bindings(tmp_path):
    config = inventory()
    result = run(
        tmp_path,
        config,
        env={
            "EAR_ACCOUNT_CEDAR__TOKEN": "opaque-legacy-value-must-not-appear",
            "EAR_ACCOUNT_CEDAR__SETTINGS": '{"opaque":"private-value-must-not-appear"}',
            "EAR_ACCOUNT_CEDAR__ENDPOINT": "http://private-endpoint-must-not-appear:1234",
        },
    )
    assert result.returncode == 0, result.stderr
    assert "must-not-appear" not in result.stdout
    assert result.stdout == run(tmp_path, config).stdout
    compose = json.loads(result.stdout)
    assert set(compose) == {"services", "networks", "volumes", "secrets"}
    assert set(compose["services"]) == {"cedar--some-tool", "cedar-ridge--some-tool"}
    stock = {
        "image": IMAGE,
        "pull_policy": "never",
        "entrypoint": ["python", "/bundle/process.py"],
        "command": [
            "--settings",
            "/run/secrets/module.json",
            "--state",
            "/data",
            "--models",
            "/weights",
        ],
        "working_dir": "/bundle",
        "user": "10001:10002",
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "cpus": 0.625,
        "mem_limit": "256m",
        "tmpfs": ["/tmp:rw,size=16m,mode=1777,noexec,nosuid,nodev"],
    }
    for account in ("cedar", "cedar-ridge"):
        name = f"{account}--some-tool"
        prefix = "EAR_ACCOUNT_" + account.upper().replace("-", "_") + "__"
        service = compose["services"][name]
        assert service == stock | {
            "networks": [f"net--{account}-net"],
            "environment": {
                "BROKER_URL": "${" + prefix + "ENDPOINT:?}",
                "LEGACY_TOKEN": "${" + prefix + "TOKEN:?}",
                "TMP": "/tmp",
                "TEMP": "/tmp",
                "TMPDIR": "/tmp",
            },
            "volumes": [
                {
                    "type": "volume",
                    "target": "/data",
                    "source": f"private--{account}-state",
                    "read_only": False,
                    "volume": {"nocopy": True},
                },
                {
                    "type": "volume",
                    "target": "/weights",
                    "source": "asset--weights-v2",
                    "read_only": True,
                    "volume": {"nocopy": True},
                },
            ],
            "secrets": [{"source": f"{name}--secret-1", "target": "module.json"}],
        }
        assert compose["networks"][service["networks"][0]] == {
            "external": True,
            "name": f"runtime-{account}-net",
        }
        assert compose["volumes"][service["volumes"][0]["source"]] == {
            "external": True,
            "name": f"runtime-{account}-state",
        }
        assert compose["secrets"][f"{name}--secret-1"] == {"file": "${" + prefix + "SETTINGS:?}"}
    assert compose["volumes"]["asset--weights-v2"] == {
        "external": True,
        "name": "runtime-weights-v2",
    }


def test_account_only_volume_sharing_and_explicit_origin_split(tmp_path):
    config = inventory()
    config["resources"]["networks"]["cedar-edge"] = {
        "name": "runtime-cedar-edge",
        "account": "cedar",
    }
    config["profiles"]["reader"] = {
        "image": IMAGE,
        "argv": [],
        "uid": 10003,
        "gid": 10003,
        "cpu_millis": 100,
        "memory_mib": 64,
        "mounts": {"state": {"target": "/input", "read_only": True}},
        "environment": ["BROKER_URL"],
    }
    reader = {
        "profile": "reader",
        "network": "cedar-edge",
        "environment": {"BROKER_URL": "EAR_ACCOUNT_CEDAR__EDGE_ENDPOINT"},
    }
    config["accounts"]["cedar"]["modules"]["reader"] = reader
    compose = read(tmp_path, config)
    producer = compose["services"]["cedar--some-tool"]
    replica = compose["services"]["cedar--reader"]
    assert replica["networks"] == ["net--cedar-edge"]
    assert producer["networks"] == ["net--cedar-net"]
    assert replica["volumes"] == [producer["volumes"][0] | {"target": "/input", "read_only": True}]
    assert "entrypoint" not in replica and replica["command"] == [] and "secrets" not in replica
    reader["environment"]["BROKER_URL"] = "EAR_ACCOUNT_CEDAR__ENDPOINT"
    assert "colliding host environment reference" in run(tmp_path, config).stderr
    reader["network"] = "cedar-net"
    assert (
        run(tmp_path, config).returncode == 0
    )  # explicit same-account/same-origin reuse is allowed


def test_no_ambient_default_resources(tmp_path):
    config = inventory()
    profile = config["profiles"]["custom-profile"]
    for key in ("workdir", "entrypoint", "mounts", "assets", "environment", "secrets"):
        del profile[key]
    profile["argv"] = []
    for account in config["accounts"].values():
        del account["volumes"]
        account["modules"]["some-tool"] = {"profile": "custom-profile"}
    del config["resources"]["volumes"], config["resources"]["assets"]
    compose = read(tmp_path, config)
    assert set(compose) == {"services", "networks"}
    assert all("volumes" not in service for service in compose["services"].values())


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        ("version", True, "expected an integer"),
        ("profiles.custom-profile.image", "a:latest", "full sha256 image ID"),
        ("profiles.custom-profile.image", "sha256:" + "0" * 63, "full sha256 image ID"),
        ("profiles.custom-profile.uid", 0, "expected an integer"),
        ("profiles.custom-profile.gid", "0", "expected an integer"),
        ("profiles.custom-profile.cpu_millis", 0.5, "expected an integer"),
        ("profiles.custom-profile.memory_mib", False, "expected an integer"),
        ("profiles.custom-profile.privileged", True, "unknown field"),
        ("profiles.custom-profile.ports", ["80:80"], "unknown field"),
        ("profiles.custom-profile.entrypoint", "sh -c test", "argv array"),
        ("profiles.custom-profile.argv", ["$TOKEN"], "interpolation is not allowed"),
        ("profiles.custom-profile.argv", ["--config=/etc/foo"], "use a reference"),
        ("profiles.custom-profile.argv", [{"secret": "missing"}], "unknown profile secret"),
        ("profiles.custom-profile.argv", [{"mount": "missing"}], "unknown profile mount"),
        ("profiles.custom-profile.argv", [{"image_path": "/data/file"}], "overlaps"),
        ("profiles.custom-profile.workdir", "/app/../outside", "dot path components"),
        ("profiles.custom-profile.mounts.state.source", "/tmp/host", "unknown field"),
        ("profiles.custom-profile.mounts.state.target", "../outside", "canonical absolute path"),
        ("profiles.custom-profile.mounts.state.target", "/data//x", "canonical absolute path"),
        (
            "profiles.custom-profile.mounts.state.target",
            "/run/secrets/module.json",
            "reserved system path",
        ),
        ("profiles.custom-profile.mounts.state.target", "/tmp/cache", "reserved system path"),
        ("profiles.custom-profile.mounts.state.target", "/", "canonical absolute path"),
        ("profiles.custom-profile.mounts.state.read_only", 0, "expected a boolean"),
        ("profiles.custom-profile.assets.weights.target", "/data/sub", "overlapping mount"),
        (
            "profiles.custom-profile.assets.weights.resource",
            "cedar-state",
            "unknown or duplicate shared asset",
        ),
        ("profiles.custom-profile.assets.weights.read_only", False, "unknown field"),
        ("profiles.custom-profile.environment", ["TMPDIR"], "temporary-directory"),
        ("profiles.custom-profile.environment", ["BROKER_URL", "BROKER_URL"], "duplicate name"),
        ("profiles.custom-profile.secrets", ["module.json", "module.json"], "duplicate name"),
        ("profiles.custom-profile.secrets", ["../module.json"], "secret file basename"),
        ("resources.networks.cedar-net.name", "host", "reserved Docker network"),
        (
            "resources.networks.cedar-net.name",
            "runtime-cedar-ridge-net",
            "duplicate Docker resource name",
        ),
        ("resources.networks.cedar-net.account", "unknown", "unknown account"),
        (
            "resources.volumes.cedar-state.name",
            "runtime-cedar-ridge-state",
            "duplicate Docker resource name",
        ),
        (
            "resources.assets.weights-v2.name",
            "runtime-cedar-state",
            "duplicate Docker resource name",
        ),
        ("accounts.cedar.network", "cedar-ridge-net", "not declared for this account"),
        ("accounts.cedar.network", "not-listed", "not declared for this account"),
        ("accounts.cedar.volumes.state", "cedar-ridge-state", "not declared for this account"),
        ("accounts.cedar.volumes.state", "weights-v2", "not declared for this account"),
        ("accounts.cedar.volumes.unused", "cedar-state", "same logical slot"),
        ("accounts.cedar.volumes", {}, "missing private volume slot"),
        ("accounts.cedar.modules.some-tool.profile", "not-listed", "unknown profile"),
        (
            "accounts.cedar.modules.some-tool.network",
            "cedar-ridge-net",
            "not declared for this account",
        ),
        (
            "accounts.cedar.modules.some-tool.environment.BROKER_URL",
            "EAR_ACCOUNT_CEDAR_RIDGE__ENDPOINT",
            "reference must have prefix",
        ),
        (
            "accounts.cedar.modules.some-tool.environment.BROKER_URL",
            "EAR_ACCOUNT_CEDAR__",
            "nonempty name",
        ),
        (
            "accounts.cedar.modules.some-tool.environment.BROKER_URL",
            "http://private.test",
            "not a value",
        ),
        (
            "accounts.cedar.modules.some-tool.environment.LEGACY_TOKEN",
            "EAR_ACCOUNT_CEDAR__SETTINGS",
            "colliding host environment reference",
        ),
        (
            "accounts.cedar.modules.some-tool.environment.LEGACY_TOKEN",
            "EAR_ACCOUNT_CEDAR__ENDPOINT",
            "colliding host environment reference",
        ),
        (
            "accounts.cedar.modules.some-tool.environment.EXTRA",
            "EAR_ACCOUNT_CEDAR__EXTRA",
            "exactly match",
        ),
        ("accounts.cedar.modules.some-tool.secrets", {}, "exactly match"),
    ],
)
def test_invalid_configuration_fails_closed(tmp_path, path, value, message):
    config = inventory()
    *parents, name = path.split(".")
    item = config
    for parent in parents:
        item = item[parent]
    item[name] = value
    result = run(tmp_path, config)
    assert result.returncode == 2
    assert not result.stdout
    assert message in result.stderr
    assert "http://private.test" not in result.stderr


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('{"accounts":{"alpha":{},"alpha":{}}}', "duplicate object key"),
        ('{"profiles":{"worker":{"image":"one","image":"two"}}}', "duplicate object key"),
        ('{"version":NaN}', "non-finite"),
        ('{"version":Infinity}', "non-finite"),
        ('{"version":1,}', "invalid JSON"),
    ],
)
def test_strict_json(tmp_path, text, message):
    result = run(tmp_path, text)
    assert result.returncode == 2
    assert not result.stdout
    assert message in result.stderr


def stage_secret_files(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    stage = tmp_path / "secrets"
    stage.mkdir(mode=0o700)
    env = {}
    for account in ("cedar", "cedar-ridge"):
        directory = stage / account
        directory.mkdir(mode=0o700)
        path = directory / "opaque.json"
        path.touch(mode=0o600)
        path.write_text('{"opaque":"do-not-disclose"}', encoding="utf-8")
        env["EAR_ACCOUNT_" + account.upper().replace("-", "_") + "__SETTINGS"] = str(path)
    return stage, env


def test_preflight_verifies_paths_without_emitting_them_or_values(tmp_path):
    stage, env = stage_secret_files(tmp_path)
    result = run(tmp_path, inventory(), "--check-secrets", str(stage), env=env)
    assert result.returncode == 0, result.stderr
    assert ":?}" in result.stdout
    assert "do-not-disclose" not in result.stdout and str(stage) not in result.stdout


@pytest.mark.parametrize(
    "problem",
    [
        "symlink",
        "directory-symlink",
        "wrong-mode",
        "directory-mode",
        "stage-mode",
        "hardlink",
        "other-account",
        "empty",
        "literal",
        "missing",
        "fifo",
    ],
)
def test_preflight_rejects_unsafe_source_without_dumping_values(tmp_path, problem):
    stage, env = stage_secret_files(tmp_path)
    var = "EAR_ACCOUNT_CEDAR__SETTINGS"
    other_var = "EAR_ACCOUNT_CEDAR_RIDGE__SETTINGS"
    path = Path(env[var])
    if problem == "symlink":
        path.unlink()
        path.symlink_to(env[other_var])
    elif problem == "directory-symlink":
        path.unlink()
        path.parent.rmdir()
        path.parent.symlink_to(Path(env[other_var]).parent, target_is_directory=True)
    elif problem == "wrong-mode":
        path.chmod(0o644)
    elif problem == "directory-mode":
        path.parent.chmod(0o755)
    elif problem == "stage-mode":
        stage.chmod(0o755)
    elif problem == "hardlink":
        (path.parent / "alias.json").hardlink_to(path)
    elif problem == "other-account":
        env[var] = env[other_var]
    elif problem == "empty":
        path.write_bytes(b"")
    elif problem == "literal":
        env[var] = '{"contents":"do-not-disclose"}'
    elif problem == "missing":
        env[var] = ""
    else:
        path.unlink()
        os.mkfifo(path, mode=0o600)
    result = run(tmp_path, inventory(), "--check-secrets", str(stage), env=env)
    assert result.returncode == 2
    assert not result.stdout
    assert "do-not-disclose" not in result.stderr and str(stage) not in result.stderr


def test_stock_profiles_bind_the_same_binary_arguments_and_different_state(tmp_path):
    example = json.loads(RENDER.with_name("existing-modules.example.json").read_text())
    plan = read(tmp_path, example)
    modules = example["accounts"]["alpha"]["modules"]
    assert set(modules) == {
        "librechat-file",
        "legacy-ear-once",
        "recording-once",
        "geo-once",
        "recording-attribution",
        "location-attribution",
        "extraction",
        "dependency",
    }
    for module in modules:
        a = plan["services"]["alpha--" + module]
        b = plan["services"]["bravo--" + module]
        assert (a["image"], a.get("entrypoint"), a["command"]) == (
            b["image"],
            b.get("entrypoint"),
            b["command"],
        )
        assert a["networks"] != b["networks"]
        assert {v["target"] for v in a["volumes"]} == {v["target"] for v in b["volumes"]}
        assert {v["source"] for v in a["volumes"]}.isdisjoint(v["source"] for v in b["volumes"])
        assert set(a["environment"]) == set(b["environment"])
        assert all(
            "EAR_ACCOUNT_ALPHA__" in v
            for k, v in a["environment"].items()
            if k not in {"TMP", "TEMP", "TMPDIR"}
        )
        assert all(
            "EAR_ACCOUNT_BRAVO__" in v
            for k, v in b["environment"].items()
            if k not in {"TMP", "TEMP", "TMPDIR"}
        )


@pytest.mark.parametrize(
    "case", ["okay", "peer-label", "live-net", "same-volume", "bind-volume", "private-asset"]
)
def test_check_docker_ownership_and_isolation(case):
    program = runpy.run_path(str(RENDER))
    config = inventory()
    by_kind = config["resources"]
    outputs = {}
    for n, value in enumerate(by_kind["networks"].values(), start=1):
        name = value["name"]
        outputs[("network", name)] = {
            "Name": name,
            "Id": f"{n:064x}",
            "Driver": "bridge",
            "Scope": "local",
            "Internal": True,
            "EnableIPv6": False,
            "Options": {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"},
            "Labels": {"ear.account": value["account"]},
        }
    for value in (*by_kind["volumes"].values(), *by_kind["assets"].values()):
        name = value["name"]
        outputs[("volume", name)] = {
            "Name": name,
            "Driver": "local",
            "Scope": "local",
            "Options": None,
            "Labels": (
                {"ear.account": value["account"]}
                if "account" in value
                else {"ear.asset": "shared-readonly"}
            ),
            "Mountpoint": f"/docker/volumes/{name}/_data",
        }
    a_net = outputs[("network", "runtime-cedar-net")]
    b_volume = outputs[("volume", "runtime-cedar-ridge-state")]
    match case:
        case "peer-label":
            a_net["Labels"] = {"ear.account": "cedar-ridge"}
        case "live-net":
            a_net["Internal"] = False
        case "same-volume":
            b_volume["Mountpoint"] = outputs[("volume", "runtime-cedar-state")]["Mountpoint"]
        case "bind-volume":
            b_volume["Options"] = {"type": "none", "o": "bind", "device": "/data"}
        case "private-asset":
            outputs[("volume", "runtime-weights-v2")]["Labels"]["ear.account"] = "cedar"

    def inspect(kind, name):
        return outputs[(kind, name)]

    if case == "okay":
        program["check_docker_resources"](config, inspect)
    else:
        with pytest.raises(program["ConfigError"], match="Docker"):
            program["check_docker_resources"](config, inspect)
