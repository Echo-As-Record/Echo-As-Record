"""Portable release wiring and opt-in, dedicated local Compose acceptance."""

import json
import os
import runpy
import secrets
import socket
import stat
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
# Supplying only the base file explicitly excludes the private default override,
# including for the public upgrade/recreate tests and their cleanup commands.
PUBLIC_COMPOSE = ROOT / "compose.yaml"


def test_compose_separates_bootstrap_from_web():
    spec = yaml.safe_load(PUBLIC_COMPOSE.read_text())
    assert set(spec["services"]) == {"bootstrap", "core", "jail"}
    assert spec["volumes"] == {"state": {}, "pool": {}, "link": {}}
    init, core = (spec["services"][key] for key in ("bootstrap", "core"))
    for service in (init, core):
        assert service["user"] == "10001:10001" and service["read_only"] is True
        assert service["cap_drop"] == ["ALL"] and not service.get("cap_add")
        assert service["security_opt"] == ["no-new-privileges:true"]
        assert not service.get("privileged") and not service.get("devices")
        assert service["build"] == {
            "context": ".",
            "dockerfile": "deploy/portable/Dockerfile",
            "target": "core",
        }
    assert init["environment"] == {"EAR_PORT": "${EAR_PORT:-18186}"}
    assert core["environment"] == {
        **init["environment"],
        "EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN": "${EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN:-}",
    }
    assert init["network_mode"] == "none" and init["restart"] == "no"
    assert (
        init["volumes"] == ["state:/state"] and "ear_api.portable_bootstrap" in init["command"][0]
    )
    assert core["depends_on"]["bootstrap"]["condition"] == "service_completed_successfully"
    jail = spec["services"]["jail"]
    assert jail["network_mode"] == "none" and jail["read_only"] and jail["cap_drop"] == ["ALL"]
    assert set(jail["cap_add"]) == {"CHOWN", "SETUID", "SETGID", "SYS_CHROOT"}
    assert jail["security_opt"] == ["no-new-privileges:true"] and not jail.get("privileged")
    assert jail["volumes"] == ["pool:/pool", "link:/link"]
    assert core["depends_on"]["jail"]["condition"] == "service_healthy"
    assert core["ports"] == ["127.0.0.1:${EAR_PORT:-18186}:8086"]
    assert core["volumes"][0] == "link:/link:ro"
    mounts = core["volumes"][1:]
    assert all(m["type"] == "volume" and m["source"] == "state" for m in mounts)
    assert [(m["target"], m["volume"], m.get("read_only", False)) for m in mounts] == [
        ("/state/data", {"subpath": "data", "nocopy": True}, False),
        ("/state/config", {"subpath": "config", "nocopy": True}, True),
    ]
    health = core["healthcheck"]["test"]
    assert health[0] == "CMD" and "/health/live" in health[-1] and "ready" not in health[-1]


def _http_probe(origin: str, owner_file: Path) -> set[str]:
    # No raw responses, generated credentials or account data in failure diagnostics.
    headers = {"Authorization": "Bearer " + json.loads(owner_file.read_bytes())["credential"]}
    with httpx.Client(base_url=origin, timeout=5, trust_env=False) as web:
        if web.get("/health/live").status_code != 200 or web.get("/v1/me").status_code != 401:
            raise ValueError("liveness or authentication boundary failed")
        if web.get("/v1/me", headers=headers).json() != {"subject": "owner", "role": "admin"}:
            raise ValueError("original owner authentication failed")
        route = "/v1/settings/accounts"
        return {a["subject"] for a in web.get(route, headers=headers).json()["accounts"]}


@pytest.mark.skipif(
    os.environ.get("EAR_RUN_PORTABLE_COMPOSE") != "1",
    reason="opt in to building images and running a disposable local Docker project",
)
def test_real_compose_recreate_preserves_accounts(tmp_path):
    # Never inherit COMPOSE_FILE, project names, overrides, profiles or env files.
    env = {
        k: v
        for k, v in os.environ.items()
        if k in {"PATH", "HOME", "DOCKER_CONFIG", "BUILDX_CONFIG"}
    }
    project = "earptest" + secrets.token_hex(8)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = str(sock.getsockname()[1])
    env["EAR_PORT"] = port

    def run(*args):
        return subprocess.check_output(args, cwd=ROOT, env=env, text=True).strip()

    # Resolve just a local context; don't point a host-loopback probe at a remote engine.
    host = os.environ.get("DOCKER_HOST") or run(
        "docker",
        "context",
        "inspect",
        "--format",
        '{{(index .Endpoints "docker").Host}}',
        os.environ.get("DOCKER_CONTEXT") or run("docker", "context", "show"),
    )
    if not host.startswith("unix:///"):
        pytest.fail("a dedicated test project on a local Unix Docker endpoint is required")
    cli = ["docker", "--host", host]
    compose = [*cli, "compose", "--env-file", os.devnull, "-p", project, "-f", str(PUBLIC_COMPOSE)]
    spec = json.loads(run(*compose, "config", "--format", "json"))
    # Check the effective model, not just our random -p: an external volume,
    # fixed image name, host bind or extra service would defeat project isolation.
    assert spec["name"] == project
    assert spec["volumes"] == {k: {"name": f"{project}_{k}"} for k in ("state", "link", "pool")}
    assert set(spec["networks"]) == {"default"}
    network = spec["networks"]["default"]
    assert network["name"] == f"{project}_default" and not network.get("external")
    assert set(spec["services"]) == {"bootstrap", "core", "jail"}
    for name, service in spec["services"].items():
        assert not service.get("container_name") and not service.get("privileged")
        assert service.get("image", f"{project}-{name}") == f"{project}-{name}"
        allowed = {"bootstrap": {"state"}, "jail": {"pool", "link"}, "core": {"state", "link"}}
        assert all(
            m["type"] == "volume" and m["source"] in allowed[name] for m in service["volumes"]
        )
    mapping = spec["services"]["core"]["ports"]
    assert [(p["host_ip"], p["published"], p["target"]) for p in mapping] == [
        ("127.0.0.1", port, 8086)
    ]
    for args in (
        ["ps", "-aq", "--filter", f"name={project}"],
        ["ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"],
        ["volume", "ls", "-q", "--filter", f"name={project}"],
        ["network", "ls", "-q", "--filter", f"name={project}"],
        ["image", "ls", "-q", f"{project}-*"],
        ["ps", "-aq", "--filter", f"publish={port}"],
    ):
        assert not run(*cli, *args), "test resource or port collision"

    def start():
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", int(port)))
        try:
            run(*compose, "up", "-d", "--wait", "--wait-timeout", "120")
        except subprocess.CalledProcessError:
            import re

            logs = run(*compose, "logs", "--no-color", "--tail", "10", "core")
            stages = re.findall(r"portable core stopped \([A-Za-z]+ at [a-z_]+\.py:[0-9]+\)", logs)
            if stages:
                pytest.fail(stages[-1])
            raise
        label = '{{index .Labels "com.docker.compose.project"}}'
        assert run(*cli, "volume", "inspect", f"{project}_state", "--format", label) == project
        run(
            *compose,
            "exec",
            "-T",
            "core",
            "sh",
            "-ec",
            'test ! -e /state/handoff && test "$(id -u)" = 10001',
        )
        return run(*compose, "ps", "-q", "core")

    try:
        # Optional upgrade from a trusted, separately exported directory-only revision.
        # Only this test's fresh project may supply volumes. No bind mounts or overrides.
        prior = os.environ.get("EAR_PORTABLE_LEGACY_COMPOSE")
        if prior:
            legacy = [*compose[:-1], str(Path(prior).resolve(strict=True))]
            definition = json.loads(run(*legacy, "config", "--format", "json"))
            assert definition["name"] == project
            assert definition["volumes"] == {"state": {"name": f"{project}_state"}}
            assert definition["networks"] == spec["networks"]
            assert set(definition["services"]) == {"bootstrap", "core"}
            for key, item in definition["services"].items():
                assert item["user"] == "10001:10001" and not item.get("privileged")
                assert item.get("image", f"{project}-{key}") == f"{project}-{key}"
                assert all(
                    m["type"] == "volume" and m["source"] == "state" for m in item["volumes"]
                )
            assert definition["services"]["core"]["ports"] == mapping
            chrome = Path(os.environ["EAR_PORTABLE_CHROME"])
            driver = runpy.run_path(str(ROOT / "deploy/portable/accept_browser.py"))
            step = driver["step"]
            run(*legacy, "up", "-d", "--wait", "--wait-timeout", "120")
            with TemporaryDirectory(dir=tmp_path) as private:
                handoff = Path(private, "owner.json")
                run(*legacy, "cp", "bootstrap:/state/handoff/owner.json", str(handoff))
                owner = json.loads(handoff.read_bytes())["credential"]
                subject = "legacy-" + secrets.token_hex(6)
                with driver["browser"](chrome, int(port)) as browser:
                    member = step(browser, "create", subject=subject, peers=["owner"], token=owner)[
                        "credential"
                    ]
                    step(browser, "directory_only", subject=subject, token=member)
                run(*legacy, "down", "--rmi", "local")
                start()
                assert _http_probe(f"http://127.0.0.1:{port}", handoff) == {"owner", subject}
                with driver["browser"](chrome, int(port)) as browser:
                    step(browser, "uninitialized", subject=subject, token=member)
                    step(browser, "initialize_any")
                    step(browser, "ready", subject=subject)
                print("PASS: original Compose logins and WebUI initialization after upgrade")
                return
        if os.environ.get("EAR_PORTABLE_CORE_ONLY") == "1":
            run(*compose, "build", "--build-arg", "EAR_MODULES=core")
            first = start()
            run(
                *compose,
                "exec",
                "-T",
                "core",
                "python",
                "-IBc",
                "from ear_api.module_manifests import discover_installed_modules;"
                "from importlib.util import find_spec;assert not discover_installed_modules();"
                "assert not any(find_spec(m) for m in ('ear_adapter','ear_device_exchange',"
                "'ear_extraction','ear_sequential_records'))",
            )
            driver = runpy.run_path(str(ROOT / "deploy/portable/accept_browser.py"))
            step = driver["step"]
            chrome = Path(os.environ["EAR_PORTABLE_CHROME"])
            with TemporaryDirectory(dir=tmp_path) as private:
                handoff = Path(private, "owner.json")
                run(*compose, "cp", "bootstrap:/state/handoff/owner.json", str(handoff))
                assert stat.S_IMODE(handoff.stat().st_mode) == 0o600
                subject = "sample-user"
                with driver["browser"](chrome, int(port)) as browser:
                    member = step(
                        browser,
                        "create",
                        subject=subject,
                        peers=["owner"],
                        token=json.loads(handoff.read_bytes())["credential"],
                    )["credential"]
                    step(browser, "uninitialized", subject=subject, token=member)
                    step(browser, "initialize_any")
                    step(browser, "ready", subject=subject)
                run(*compose, "down")
                assert start() != first
                with httpx.Client(trust_env=False, timeout=8) as http:
                    result = http.get(
                        f"http://127.0.0.1:{port}/v1/settings/module-controls",
                        headers={"Authorization": "Bearer " + member},
                    )
                    assert result.status_code == 200 and result.json()["modules"] == []
            return
        first = start()
        with TemporaryDirectory(dir=tmp_path) as private:
            handoff = Path(private, "owner.json")
            run(*compose, "cp", "bootstrap:/state/handoff/owner.json", str(handoff))
            assert stat.S_IMODE(handoff.stat().st_mode) == 0o600
            origin = f"http://127.0.0.1:{port}"
            chrome = os.environ.get("EAR_PORTABLE_CHROME")
            if not chrome:
                pytest.fail("real Chromium is required for account creation and initialization")
            browser = runpy.run_path(
                str(Path(__file__).with_name("portable_browser_acceptance.py"))
            )
            users = browser["exercise"](chrome, port, handoff)
            browser["verify_ingress"](port, users[0], enabled=False)
            before = _http_probe(origin, handoff)
            assert "owner" in before and len(before) == 3
            # The bootstrap config mount is read-only. Exercise a real site write
            # on the running core and confirm that no restart is involved.
            policy = "/v1/settings/model-policy"
            admin = json.loads(handoff.read_bytes())["credential"]
            headers = {"Authorization": "Bearer " + admin, "Origin": origin}
            started = [*cli, "inspect", "--format", "{{.State.StartedAt}}", first]
            stamp = run(*started)
            with httpx.Client(base_url=origin, headers=headers, trust_env=False, timeout=5) as web:
                saved = web.get(policy).raise_for_status().json()
                assert not saved["approved_base_urls"] and not saved["allow_public_https"]
                for bases in (["https://synthetic.invalid/v1"], []):
                    change = {
                        "expected_revision": saved["revision"],
                        "approved_base_urls": bases,
                        "allow_public_https": False,
                    }
                    saved = web.put(policy, json=change).raise_for_status().json()
                    assert saved["approved_base_urls"] == bases and not saved["allow_public_https"]
                    assert web.get(policy).json() == saved
            assert run(*started) == stamp
            assert any(a.startswith("accept-") for a in before)
            run(*compose, "down")  # no -v: recreate services against the same persistent volume
            env["EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN"] = browser["SITE"]
            assert start() != first
            assert _http_probe(origin, handoff) == before
            browser["verify"](port, users)
            browser["verify_ingress"](port, users[0], enabled=True)
            browser["login_ready"](chrome, port, users[0])
    finally:
        # Only this unique preflighted project; never prune the daemon or touch other volumes.
        run(*compose, "down", "--volumes", "--rmi", "local")
