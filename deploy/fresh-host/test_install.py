import argparse
import importlib.util
import json
from pathlib import Path

import pytest


def module(name):
    spec = importlib.util.spec_from_file_location(
        "fresh_host_" + name, Path(__file__).with_name(name + ".py")
    )
    assert spec and spec.loader
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


installer = module("install")
release = module("release")


def args(root):
    return argparse.Namespace(
        state=root,
        api_image=None,
        device_exchange=False,
        model_base=["https://models.example/v1"],
        external_origin="https://ear.example",
        docker_socket=Path("/does-not-exist/docker.sock"),
        site=None,
        action="plan",
    )


@pytest.mark.parametrize(
    ("code", "output", "absent"),
    [
        (0, "not-found", True),
        (4, "not-found", True),
        (1, "not-found", False),
        (4, "", False),
        (0, "loaded", False),
        (4, "masked", False),
    ],
)
def test_missing_user_unit_requires_exact_query_result(monkeypatch, code, output, absent):
    def fake(argv, **kwargs):
        assert argv == [
            "/usr/bin/systemctl",
            "--user",
            "show",
            "--property=LoadState",
            "--value",
            "ear-test.service",
        ]
        return installer.subprocess.CompletedProcess(argv, code, output + "\n")

    monkeypatch.setattr(installer.subprocess, "run", fake)
    assert installer.user_unit_absent("ear-test.service") is absent


def test_plan_is_offline_and_does_not_create_state(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "ear-install"
    response = installer.main(args(root))
    assert response["starts_account_workers"] is False and response["publishes_ports"] is False
    assert not root.exists()
    cfg = installer.config(response["site"])
    assert cfg["accounts"] == [] and cfg["managed_accounts_only"]
    assert cfg["server"]["external_https_origin"] == "https://ear.example"


@pytest.mark.parametrize(
    "change",
    [
        {"api_image": "postgres:latest"},
        {"model_base": []},
        {"external_origin": "http://ear.example"},
        {"model_base": ["https://key@models.example/v1"]},
        {"model_base": ["https://example/?secret=key"]},
    ],
)
def test_invalid_site_rejected_before_mutations(tmp_path, monkeypatch, change):
    monkeypatch.setenv("HOME", str(tmp_path))
    a = args(tmp_path / "ear-install")
    vars(a).update(change)
    with pytest.raises(ValueError):
        installer.main(a)
    assert not a.state.exists()


def test_no_adoption_outside_home_or_through_link(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "link").symlink_to(tmp_path.parent)
    for p in (
        tmp_path / "link" / "victim",
        tmp_path / "nested" / "victim",
        tmp_path.parent / "victim",
    ):
        with pytest.raises(ValueError):
            installer.site_inputs(args(p))


def test_site_file_no_host_commands(tmp_path):
    p = tmp_path / "site.json"
    a = args(tmp_path / "test")
    a.site = p
    p.write_text(json.dumps({"command": "echo no"}))
    with pytest.raises(ValueError):
        installer.load_site(a)
    p.write_text(
        json.dumps(
            {"model_base": ["https://models.example/v1"], "external_origin": "https://site.example"}
        )
    )
    assert installer.load_site(a).external_origin == "https://site.example"


def test_accept_empty_replays_without_sdk_checkout(tmp_path, monkeypatch):
    acceptance = module("accept_empty")
    state = tmp_path / "new-site"
    site = tmp_path / "site.json"
    site.write_text(json.dumps({"state": str(state)}))
    calls = []

    def bootstrap(argv, **options):
        calls.append(argv)
        if len(calls) == 1:
            for name in (
                "installed.json",
                "host/assembly.json",
                "host/binding.json",
                "host/offline-execution/lock",
                "host/enrollment.tar",
                "mapped-release/rootfs.manifest.json",
            ):
                path = state / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"synthetic")
        result = {"prepare-runtime": {"private_postgres": {}}}
        return acceptance.subprocess.CompletedProcess(argv, 0, json.dumps(result))

    monkeypatch.setattr(acceptance.subprocess, "run", bootstrap)
    acceptance.probe(site, "unused", earlink_checkout=tmp_path)
    assert len(calls) == 2
    assert calls[0] == [*calls[1], "--earlink-checkout", str(tmp_path)]
    assert "--earlink-checkout" not in calls[1]


def test_modified_release_refused(tmp_path):
    p = tmp_path / "script"
    p.write_bytes(b"new")
    p.chmod(0o444)
    expected = {"script": {"sha256": release.digest(p), "size": 3, "mode": 0o444}}
    release.verify_tree(tmp_path, expected)
    p.chmod(0o644)
    p.write_bytes(b"bad")
    p.chmod(0o444)
    with pytest.raises(ValueError, match="drift"):
        release.verify_tree(tmp_path, expected)
    p.unlink()
    p.symlink_to("/dev/null")
    with pytest.raises(ValueError):
        release.verify_tree(tmp_path, expected)


@pytest.mark.parametrize(
    "env, valid",
    [
        ([], True),
        (["EAR_API_ACCOUNT_PURGE=0"], True),
        (["OTHER_SETTING=x", "EAR_API_ACCOUNT_PURGE=1"], False),
        (["EAR_API_ACCOUNT_PURGE=0", "EAR_API_ACCOUNT_PURGE=1"], False),
    ],
)
def test_account_only_api_rejects_unconsumable_purge_flag(env, valid):
    doc = {
        "Id": "A",
        "Image": "I",
        "Config": {"Labels": {"ear.fresh.generation": "G"}, "Env": env},
        "HostConfig": {
            "NetworkMode": "none",
            "PortBindings": {},
            "ReadonlyRootfs": True,
            "Privileged": False,
            "CapDrop": ["ALL"],
            "CapAdd": [],
            "SecurityOpt": ["no-new-privileges:true"],
        },
        "State": {"Running": True, "Health": {"Status": "healthy"}},
    }

    def verify():
        installer.check_live(lambda *a: json.dumps([doc]), "G-api", "A", "I", "G")

    if valid:
        verify()
    else:
        with pytest.raises(ValueError, match="purge flag"):
            verify()


def test_private_container_verifier_rejects_published_ports():
    doc = {
        "Id": "A",
        "Image": "I",
        "Config": {"Labels": {"ear.fresh.generation": "G"}},
        "HostConfig": {"NetworkMode": "none", "PortBindings": {"8080/tcp": [{}]}},
        "State": {},
    }
    with pytest.raises(ValueError, match="boundary drift"):
        installer.check_live(lambda *a: json.dumps([doc]), "n", "A", "I", "G")
