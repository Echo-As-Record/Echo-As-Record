"""Installer→binding→unit→seal controls, with real files/flock and synthetic Docker/systemd."""

import hashlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).parent.resolve()
sys.path[:0] = [str(HERE), str(HERE.parent / "account-runtime")]
try:
    import install
    import lifecycle_profile as life
    import offline_execution_lock as lock
    import runtime_files
finally:
    del sys.path[:2]


def test_profile_selector_layout_is_minimal_and_default_is_unchanged(tmp_path):
    root = tmp_path / "fresh"
    (root / "mapped-release/rootfs").mkdir(parents=True)
    for d in install.DIRS:
        (root / "private/mapped" / d).mkdir(parents=True)
    (root / "private/storage-sockets").mkdir()
    info = dict(Id="api", Image="image", Path="/python", Args=[])
    for generation in (None, "1" * 64):
        asm, binding = runtime_files.derive(
            root, install.DIRS, install.API_CONFIG, "hash", info, {}, {}, generation=generation
        )
        assert len(binding["api_binds"]) == 7
        assert ("lifecycle_profile" in binding) is bool(generation)
        layouts = {x["extra_argv"][0]: x for x in asm["launches"] if x["operation"] == "layout"}
        assert set(layouts) == (
            {"prepare", "verify", "publish", "purge"}
            if generation
            else {"prepare", "verify", "publish"}
        )
        for op, x in layouts.items():
            rows = {r["target"].split("/")[-1]: r for r in x["binds"]}
            assert ("api-run" in rows) is (generation is None)
            assert {n for n, r in rows.items() if not r["read_only"]} == (
                {"policy", "registry", "resources"}
                if op == "purge"
                else {"directory", "registry", "resources"}
            )
            assert x["extra_argv"] == x["arguments"] == [op, install.API_CONFIG]


def test_profile_rejects_unknown_and_preserves_previous_site_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    args = SimpleNamespace(
        state=tmp_path / "fresh",
        api_image=None,
        external_origin=None,
        device_exchange=False,
        model_base=[],
        docker_socket="/fixture",
    )
    old = install.site_inputs(args)
    assert "lifecycle_profile" not in old
    args.lifecycle_profile = life.PROFILE
    assert install.site_inputs(args) == old | {"lifecycle_profile": life.PROFILE}
    args.lifecycle_profile = "account-purge-v2"
    with pytest.raises(ValueError):
        install.site_inputs(args)


@pytest.mark.parametrize(
    "case",
    [
        "ready",
        "ready-managed",
        "busy",
        "timer-drift",
        "image-env",
        "module-env",
        "device-site-receipt",
        "origin-drift",
        "foreign-mount",
        "already-legacy",
    ],
)
def test_complete_paired_activation_and_replay(tmp_path, monkeypatch, case):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(lock, "_HOST", os.geteuid())
    root = tmp_path / "fresh"
    host = root / "host"
    host.mkdir(parents=True, mode=0o700)
    folder = tmp_path / ".config/systemd/user"
    folder.mkdir(parents=True)
    (root / "mapped-release/rootfs").mkdir(parents=True)
    for n in install.DIRS:
        (root / "private/mapped" / n).mkdir(parents=True, mode=0o700)
    (root / "private/storage-sockets").mkdir()
    managed = case == "ready-managed"
    if managed:
        import device_install

        monkeypatch.setattr(device_install, "verify", lambda docker, root, receipt, core: None)
    profile = life.MANAGED if managed else life.PROFILE
    if managed:
        for n in ("device-rpc", "layout-config"):
            (root / "private/mapped" / n).mkdir(mode=0o700)
    pin = lock.initialize_fresh_lock(host)
    generation = "a" * 64
    name = "ear-" + hashlib.sha256(os.fsencode(root)).hexdigest()[:12]
    env = ["EAR_API_ACCOUNT_PURGE=1", "EAR_API_LIFECYCLE_PROFILE=" + profile]
    if managed:
        env.extend(install._MODULE_ENV)
    info = {
        "Id": "api",
        "Image": "image",
        "Config": {"Labels": {"ear.fresh.generation": name}, "Env": env},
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
        "Path": install.PY,
        "Args": [],
    }
    target = {"daemon_name": "fixture"}
    asm, binding = runtime_files.derive(
        root,
        install.DIRS,
        install.API_CONFIG,
        "hash",
        info,
        pin,
        target,
        generation=generation,
        profile=profile,
        device=managed,
    )
    info["Mounts"] = [
        {
            "Type": "bind",
            "Source": r["source"],
            "RW": not r["read_only"],
            "Destination": r["target"],
        }
        for r in binding["api_binds"]
    ]
    if case == "foreign-mount":
        info["Mounts"][0]["Source"] = "/foreign"
    if case == "image-env":
        env.append("EAR_API_DEVICE_REWRITTEN_INGRESS=")
    if case == "module-env":
        env.append("EAR_API_DEVICE_MODULE_DIR=")
    if case == "already-legacy":
        del binding["lifecycle_profile"]
    install.write_new(host / "binding.json", binding)
    receipt = {
        "site": {
            "name": name,
            "lifecycle_profile": profile,
            **({"device_exchange": True} if managed else {}),
        },
        "containers": {"api": ["api", "image"]},
        "docker": {"target": target},
        "lock": pin,
    }
    if case == "device-site-receipt":
        receipt["site"]["device_exchange"] = True
    seal = False
    started = False
    enabled = False
    events = []

    def docker(*args):
        nonlocal seal
        if args[0] == "inspect":
            return json.dumps([info])
        if args[0] == "exec":
            if "lexists" in args[-1]:
                return str(int(seal))
            assert args[-1] in ("0", "1") and (args[-1] == "0" or seal)
            return "f" * 64 if case == "origin-drift" else generation
        assert args[0] == "run" and "--network=none" in args and "--user=10001:10001" in args
        if life._PUBLISH in args:
            assert not seal and started and enabled and lock.acquire_fresh_lock(host, pin) is None
            assert args[-2:] == (generation, "/admission") and not any(
                "/api-run" in a for a in args if a.startswith("type=bind")
            )
            assert ("--env=EAR_API_LIFECYCLE_PROFILE=" + profile) in args
            assert all(("--env=" + env in args) is managed for env in install._MODULE_ENV)
            seal = True
            events.append("publish")
        else:
            assert seal and "get('purge_enabled')" in args[-1]
            events.append("authenticated-http")
        return ""

    def run(args):
        nonlocal started, enabled
        assert args[:2] == ["/usr/bin/systemctl", "--user"]
        a = args[2:]
        if a == ["daemon-reload"]:
            return ""
        if a[0] == "show":
            return {
                "LoadState": "loaded",
                "FragmentPath": str(folder / a[-1]),
                "DropInPaths": "",
                "NeedDaemonReload": "no",
                "ExecMainCode": "1",
                "ExecMainStatus": "75" if case == "busy" else "0",
                "Result": "success",
                "Triggers": "foreign" if case == "timer-drift" else name + "-purge.service",
            }[a[1].split("=")[1]]
        if a[:2] == ["enable", "--now"]:
            assert not seal
            enabled = True
            return ""
        if a == ["start", name + "-purge.service"]:
            assert not seal and enabled
            started = True
            events.append("start-once")
            return ""
        if a[0] == "is-enabled":
            return "enabled" if enabled else "disabled"
        if a[0] == "is-active":
            return "active" if enabled else "inactive"
        pytest.fail("unexpected service action")

    monkeypatch.setattr(install, "run", run)
    monkeypatch.setattr(install, "user_unit_absent", lambda _: True)
    if case not in ("ready", "ready-managed"):
        with pytest.raises(ValueError):
            life.activate_purge(root, receipt, docker, install)
        assert not seal and not (host / "purge-service.json").exists()
        return
    expected = "admitted-device-worker" if managed else "admitted-device-free"
    assert life.activate_purge(root, receipt, docker, install) == expected
    assert events == ["start-once", "publish", "authenticated-http"]
    before = dict(events=len(events), receipt=(host / "purge-service.json").read_bytes())
    assert life.activate_purge(root, receipt, docker, install) == expected
    assert (
        len(events) == before["events"]
        and (host / "purge-service.json").read_bytes() == before["receipt"]
    )
    unit = (folder / (name + "-purge.service")).read_text()
    assert "--account-purge" in unit and "--provision-only --once" in unit and "--serve" not in unit
    assert "fresh_provision_loop.py" not in unit and "Restart=no" in unit
    assert len(asm["launches"]) == 7


@pytest.mark.parametrize(
    "bad", [None, "foreign-directory", "different-generation", "preexisting-link"]
)
def test_publish_actual_genesis_bytes_exclusively(tmp_path, monkeypatch, bad):
    from ear_api import device_never as d

    cfg, users, other = (tmp_path / n for n in ("cfg", "users", "other"))
    for p in (cfg, users, other):
        p.mkdir(mode=0o700)
    monkeypatch.setattr(d, "CONFIG", cfg)
    monkeypatch.setattr(d, "DIRECTORY", users)
    # The Docker read-only mount check belongs to the outer native integration.
    monkeypatch.setattr(d, "_readonly", lambda p: p == cfg)
    monkeypatch.setenv(d.ENV, life.PROFILE)
    monkeypatch.setenv("EAR_API_ACCOUNT_PURGE", "1")
    for key in install._DEVICE_KEYS:
        monkeypatch.delenv(key, raising=False)
    d.initialize(cfg, users)
    generation = json.loads(d.genesis(admitted=False))["generation"]
    original = (cfg / d.GENESIS).read_bytes()
    final = cfg / d.ACTIVE
    assert not final.exists() and not d.enabled()
    alias = cfg
    if bad == "foreign-directory":
        alias = other
    if bad == "different-generation":
        generation = "not-this-generation"
    if bad == "preexisting-link":
        final.symlink_to(cfg / d.GENESIS)
    monkeypatch.setattr(sys, "argv", ["-c", generation, str(alias)])
    publish = compile(life._PUBLISH, "fixed-purge-seal", "exec")
    if bad:
        with pytest.raises((ValueError, OSError)):
            exec(publish, {})
        assert not d.enabled() and (cfg / d.GENESIS).read_bytes() == original
        assert not (other / d.ACTIVE).exists()
        return
    exec(publish, {})
    assert d.enabled() and d.genesis(admitted=True) == original and final.read_bytes() == original
    st = final.stat()
    assert st.st_nlink == 1 and st.st_mode & 0o777 == 0o400
    exec(publish, {})
    assert st.st_ino == final.stat().st_ino


@pytest.mark.parametrize("profile", [None, life.PROFILE])
def test_bootstrap_separates_empty_genesis_authentication_and_admission(
    tmp_path, monkeypatch, profile
):
    root = tmp_path / "fresh"
    root.mkdir()
    site = {"name": "ear-fixture", "api_image": "api"}
    if profile:
        site["lifecycle_profile"] = profile
    calls = []

    def docker(*argv, **kwargs):
        calls.append(argv)
        if argv[:2] == ("image", "inspect"):
            if "{{json .RepoDigests}}" in argv:
                return json.dumps([argv[-1]])
            if "{{json .Config.Env}}" in argv:
                return "[]"
            if "{{.Config.User}}" in argv:
                return "10001:10001"
            return "image"
        if argv[0] == "run" and "uid_map" in argv[-1]:
            return "0 1000 1 1 100000 65536\n" * 2
        if argv[:2] == ("inspect", "--format"):
            return "healthy"
        if argv[0] == "create":
            return argv[argv.index("--name") + 1]
        return ""

    verified = []
    monkeypatch.setattr(install, "check_live", lambda *a: verified.append(a))
    result = install.core(docker, site, root, {})
    setup = next(i for i, a in enumerate(calls) if "/setup.py" in a)
    bootstrap = next(i for i, a in enumerate(calls) if install.BOOT in a)
    api = next(i for i, a in enumerate(calls) if install.SERVE in a)
    assert setup < bootstrap < api and calls[setup][-1] == (profile or "/setup.py")
    assert all(a[-2:] == (profile, None) for a in verified) and set(result) == {"api", "pg"}
    assert "--env=EAR_API_ACCOUNT_PURGE=" + str(int(profile is not None)) in calls[api]
    assert ("--env=EAR_API_LIFECYCLE_PROFILE=" + life.PROFILE in calls[api]) is bool(profile)
    assert calls[api].count("--mount") == 7
    assert not any("/mapped/bootstrap," in a or "target=/bootstrap" in a for a in calls[api])
    check = calls[-1]
    assert check[0] == "run" and "purge_enabled" in check[-1] and "is not False" in check[-1]
    assert not any(life._PUBLISH in args for args in calls)
