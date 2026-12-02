"""Offline tests of the protected account Gateway config and lane template."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import Mock, call

import pytest
import yaml
from ear_llm_gateway import cli
from ear_llm_gateway.account_profile import AccountProfileProvider

from deploy import api_gateway_runtime as runtime

ROOT = Path(__file__).resolve().parents[1]
WRITER_MOUNT = "/run/secrets/gateway-storage-token"
BASES = ["https://model.example.invalid/v1", "https://other.example.invalid:9443"]
CONFIG = {
    "storage_url": "http://lane-storage.invalid:8000",
    "aliases": {"default": "default"},
    "account_model_profile_file": "/account-model/profile.json",
    "approved_model_base_urls": BASES,
}


@pytest.fixture
def lane(tmp_path, monkeypatch):
    config = tmp_path / "gateway.json"
    config.touch(mode=0o600)
    writer = tmp_path / "writer-token"
    writer.touch(mode=0o600)
    opened = []
    read = runtime.protected_file

    def read_mount(path, *args, **kwargs):
        opened.append(path)
        files = {str(config): config, WRITER_MOUNT: writer}
        return read(str(files[path]), *args, **kwargs)

    monkeypatch.setattr(runtime, "protected_file", read_mount)
    monkeypatch.setattr(sys, "argv", [str(ROOT / "deploy/api_gateway_runtime.py")])
    monkeypatch.setenv("EAR_GATEWAY_CONFIG", str(config))
    monkeypatch.setenv("EAR_GATEWAY_STORAGE_TOKEN", "x" * 43)  # Must not override the file.
    fallback = Mock(side_effect=AssertionError)
    monkeypatch.setattr(runtime, "configure_provider", fallback)
    return config, writer, opened, fallback


@pytest.mark.parametrize("account", ["a", "b"])
def test_account_config_reaches_real_cli_with_only_its_lane_resources(
    lane, account, tmp_path, monkeypatch, capsys
):
    config, writer, opened, fallback = lane
    origin = f"http://storage-{account}.invalid:8000"
    profile = tmp_path / f"lane-{account}" / "profile.json"
    profile.parent.mkdir(mode=0o700)
    config.write_text(
        json.dumps({**CONFIG, "storage_url": origin, "account_model_profile_file": str(profile)})
    )
    writer_token = account * 43
    writer.write_text(writer_token + "\n")
    storage = Mock(return_value=Mock(module="llm_gateway"))
    journal = Mock(wraps=cli.Journal)
    compose = Mock(wraps=cli.Gateway)
    serve = Mock()
    monkeypatch.setattr(cli, "RemoteStorageClient", storage)
    monkeypatch.setattr(cli, "Journal", lambda name: journal(str(tmp_path / Path(name).name)))
    monkeypatch.setattr(cli, "Gateway", compose)
    monkeypatch.setattr(cli.uvicorn, "run", serve)
    assert runtime.main() == 0
    assert not profile.exists()  # An unconfigured account still composes.
    assert opened == [str(config), WRITER_MOUNT]
    assert "--provider-factory" not in sys.argv
    assert sys.argv[sys.argv.index("--account-model-profile-file") + 1] == str(profile)
    flag = "--approved-model-base-url"
    assert [sys.argv[i + 1] for i, arg in enumerate(sys.argv) if arg == flag] == BASES
    assert sys.argv[sys.argv.index("--journal") + 1] == "/state/gateway.sqlite3"
    assert writer_token not in sys.argv
    args = compose.call_args.kwargs
    assert isinstance(args["provider"], AccountProfileProvider)
    assert args["aliases"] == {"default": "default"}
    args["callers"]("c" * 43)
    assert storage.call_args_list == [
        call(writer_token, origin, module="llm_gateway"),
        call("c" * 43, origin),
    ]
    journal.assert_called_once_with(str(tmp_path / "gateway.sqlite3"))
    serve.assert_called_once()
    fallback.assert_not_called()
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "changes, missing",
    [
        ({}, "approved_model_base_urls"),
        ({}, "account_model_profile_file"),
        ({"account_model_profile_file": "relative/profile.json"}, None),
        ({"account_model_profile_file": "/account-model/../profile.json"}, None),
        ({"account_model_profile_file": None}, None),
        ({"approved_model_base_urls": []}, None),
        ({"approved_model_base_urls": BASES[0]}, None),
        ({"approved_model_base_urls": [BASES[0], BASES[0]]}, None),
        ({"approved_model_base_urls": ["http://private.example.invalid"]}, None),
        ({"approved_model_base_urls": ["https://model.example.invalid/v1/"]}, None),
        ({"approved_model_base_urls": ["https://private.example.invalid/?do-not-log"]}, None),
        ({"storage_url": ""}, None),
        ({"aliases": {"default": "global-model"}}, None),
        ({"openai_compatible": False}, None),
        ({"octopus": None}, None),
        ({"provider_factory": "legacy:create"}, None),
        ({"api_key": "do-not-log"}, None),
    ],
)
def test_invalid_account_mode_fails_closed_before_credentials(lane, changes, missing, capsys):
    config, _, opened, fallback = lane
    doc = {**CONFIG, **changes}
    if missing:
        del doc[missing]
    config.write_text(json.dumps(doc))
    assert runtime.main() == 1
    fallback.assert_not_called()
    assert opened == [str(config)]
    assert capsys.readouterr().err == '{"code":"gateway_container_unavailable"}\n'


def test_account_mode_never_uses_environment_writer_token(lane, capsys):
    config, writer, opened, _ = lane
    config.write_text(json.dumps(CONFIG))
    writer.write_text("malformed")
    assert runtime.main() == 1
    assert opened == [str(config), WRITER_MOUNT]
    assert os.environ["EAR_GATEWAY_STORAGE_TOKEN"] == "x" * 43
    assert capsys.readouterr().err == '{"code":"gateway_container_unavailable"}\n'


def test_compose_template_has_only_one_account_profile_mount_and_project_private_state():
    config = yaml.safe_load((ROOT / "deploy/compose.gateway-account-model.yaml").read_text())
    assert set(config["services"]) == {"account-gateway"}
    gateway = config["services"]["account-gateway"]
    assert not {"ports", "environment", "command", "entrypoint"} & gateway.keys()
    journal, profile = gateway["volumes"]
    assert journal == "gateway-journal:/state"
    assert profile.pop("source").startswith("${EAR_ACCOUNT_PROFILE_DIR:?")
    assert profile == {
        "type": "bind",
        "target": "/account-model",
        "read_only": True,
        "bind": {"create_host_path": False},
    }
    assert config["volumes"] == {"gateway-journal": {}}
    assert gateway["networks"] == ["account-lane", "account-egress"]
    assert config["networks"]["account-lane"]["external"] is True
    assert config["networks"]["account-egress"] == {}
    assert gateway["secrets"] == [
        {"source": "gateway-config", "target": "gateway-config.json"},
        {"source": "gateway-storage-token", "target": "gateway-storage-token"},
    ]
