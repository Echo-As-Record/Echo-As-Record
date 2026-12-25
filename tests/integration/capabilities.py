"""真实 Tenon 上的无扩展表服务发现，不读取或发布任何实例数据。"""

import argparse
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx2

from src.ear_core.config import load_config
from src.ear_core.database import open_database
from src.ear_core.processing.capabilities import parse_description
from src.ear_core.processing.consent_migration import migrate_processor_grants
from src.ear_core.records.storage import read_format
from src.tenon_rpc import Frame
from tests.integration.server import postgres
from tests.integration.tenon import CORE, ROOT_DIR, running
from tests.support import new_test_database
from tests.test_auth import ACCOUNT, CREDENTIALS, bearer
from tools.tenon_packages import CORE_FILES

PREFIX = "/api/dev0-2"
MODULES = PREFIX + "/modules"
MINE = PREFIX + "/users/me/module-grants"
PROVIDER = "lab.counter.main"
OTHER = "lab.another.main"
SERVICE = "ear.processor"
CONSUMER = """manifest_version = 1
[package]
namespace = "ear"
id = "core"
version = "0.0.1"
[[modules]]
id = "main"
version = "0.0.1"
protocol = "1.0"
command = ["./run"]
[modules.provides]
"ear.task_context" = ["1.1"]
[[modules.requires]]
service = "ear.processor"
version = "1.0"
optional = true
[[modules.requires]]
service = "ear.app"
version = "1.0"
optional = true
[[modules.requires]]
service = "ear.collector"
version = "1.0"
optional = true
"""


def observer(target: Path) -> None:
    # 仅装配探测入口。使用与 Core 相同的适配层，不改写正常交付的清单或启动器。
    target.mkdir(mode=0o700)
    for name in {
        *CORE_FILES,
        "src/ear_core/processing/capabilities.py",
        "src/ear_core/processing/discovery.py",
        "src/ear_core/processing/consents.py",
    }:
        dest = target / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT_DIR / name, dest)
    shutil.copyfile(
        ROOT_DIR / "tests/fixtures/description_consumer.py", target / "observer.py"
    )
    (target / "package.toml").write_text(CONSUMER, encoding="utf-8")
    runner = target / "run"
    runner.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -EBs ./observer.py\n"
    )
    runner.chmod(0o700)


def observation(path: Path, previous: int, count: int) -> tuple[int, Frame]:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if path.exists():
            data = path.read_bytes()
            if len(data) > previous and data.endswith(b"\n"):
                snapshot = json.loads(data.splitlines()[-1])
                if len(snapshot) == count:
                    return len(data), snapshot
        time.sleep(0.03)
    raise TimeoutError("未收到预期的服务快照")


def modules(client: httpx2.Client) -> dict[str, Frame]:
    response = client.get(MODULES).raise_for_status()
    assert response.headers["Cache-Control"] == "private, no-store"
    assert all(
        key not in response.text
        for key in (
            "installation_id",
            "binding",
            "proof_digest",
            "fingerprint",
            "config_path",
        )
    )
    return {m["id"]: m for m in response.json()["modules"]}


def mine(client: httpx2.Client) -> list[Frame]:
    return client.get(MINE).raise_for_status().json()["grants"]


def account(client: httpx2.Client, name: str) -> None:
    client.post(
        PREFIX + "/auth/register", json=ACCOUNT | {"username": name}
    ).raise_for_status()
    token = (
        client.post(PREFIX + "/auth/login", json=CREDENTIALS | {"username": name})
        .raise_for_status()
        .json()["access_token"]
    )
    client.headers.update(bearer(token))


def exercise(root: Path, binary: Path, dsn: str) -> None:
    rt = root / "rt"
    cli = [str(binary), "--root", str(rt)]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    config = root / "test.toml"
    config.write_text(
        f'[server]\nport={port}\n[auth]\nregistration_enabled=true\n[storage]\ndsn={json.dumps(dsn)}\ndirectory="files"\n'
    )
    settings = load_config(config)
    assert settings.storage is not None
    db = open_database(settings.storage, root, initialize=True)
    with db.connect() as conn:
        migrate_processor_grants(conn)
    consumer = root / "consumer"
    observer(consumer)
    source = ROOT_DIR / "tests/fixtures/description"
    assert {p.name for p in source.iterdir()} == {"main.py", "package.toml"}
    # 第二个提供者使用相同模板，同时声明另一个角色。只有两种角色均可见时才冲突。
    other = root / "another"
    shutil.copytree(source, other)
    manifest = other / "package.toml"
    manifest.write_text(
        (source / "package.toml")
        .read_text(encoding="utf-8")
        .replace('id = "counter"', 'id = "another"')
        .replace("[modules.provides]", '[modules.provides]\n"ear.app" = ["1.0"]'),
        encoding="utf-8",
    )
    log = rt / "data" / CORE / "observations"

    def manage(*args: str) -> None:
        subprocess.run([*cli, *args], check=True, timeout=10, stdout=subprocess.DEVNULL)

    installed: list[str] = []
    try:
        for pkg, path in (
            ("ear.core", consumer),
            ("lab.counter", source),
            ("lab.another", other),
        ):
            manage("inspect", str(path))
            manage("install", str(path), "--approve")
            installed.append(pkg)
        (rt / "config" / f"{CORE}.toml").write_text(
            f"config_path={json.dumps(str(config))}\n"
        )
        manage("grant", CORE, "provide", "ear.task_context")
        manage("grant", PROVIDER, "consume", "ear.task_context")
        manage("grant", CORE, "consume", SERVICE)
        manage("grant", CORE, "consume", "ear.app")
        manage("grant", OTHER, "consume", "ear.task_context")
        manage("enable", CORE)
        manage("enable", PROVIDER)
        with (
            running(cli) as host,
            httpx2.Client(base_url=url, trust_env=False, timeout=8) as alice,
            httpx2.Client(base_url=url, trust_env=False, timeout=8) as beta,
        ):
            host.wait(CORE, "Ready")
            host.wait(PROVIDER, "Ready")
            offset, _ = observation(log, 0, 0)
            assert alice.get(MODULES).status_code == 401
            account(alice, "alice")
            account(beta, "beta")
            assert not modules(alice) and not mine(alice)
            assert (
                alice.put(
                    f"{MODULES}/{PROVIDER}/access", content=b"x" * 16385
                ).status_code
                == 413
            )
            host.command(f"grant {PROVIDER} provide {SERVICE}")
            offset, first = observation(log, offset, 1)
            (item,) = first.values()
            assert item["module"] == PROVIDER and item["name"] == "合成计数"
            assert (item["version"], item["service_version"]) == ("1.2.3+test", "1.0")
            description = parse_description(item["description"])
            assert description.spec.allows("reading", "lab.reading.v1", "computed")
            with db.connect() as conn:
                saved = read_format(conn, "lab.reading.v1")
                assert saved == (
                    description.formats[0].definition,
                    description.formats[0].template,
                )
            first_entry = modules(alice)[PROVIDER]
            assert (
                not first_entry["granted_inputs"]
                and first_entry["version"] == item["version"]
            )
            target = f"{MODULES}/{PROVIDER}/access"
            body = {
                "base_policy_revision": first_entry["policy_revision"],
                "confirm_inputs": True,
            }
            assert beta.put(target, json=body).status_code == 409
            approved = alice.put(target, json=body).raise_for_status().json()
            assert approved["granted_inputs"] and not mine(beta)
            (grant,) = mine(alice)
            body["base_policy_revision"] = approved["policy_revision"]
            host.command(f"revoke {PROVIDER} provide {SERVICE}")
            offset, _ = observation(log, offset, 0)
            assert not modules(alice) and mine(alice) == [grant]
            assert alice.put(target, json=body).status_code == 503
            host.command(f"grant {PROVIDER} provide {SERVICE}")
            offset, second = observation(log, offset, 1)
            assert first.keys().isdisjoint(second) and list(second.values()) == [item]
            assert modules(alice)[PROVIDER]["granted_inputs"]
            assert alice.put(target, json=body).status_code == 409
            host.command(f"disable {PROVIDER}")
            host.wait(PROVIDER, "Stopped")
            offset, _ = observation(log, offset, 0)
            assert (
                alice.delete(
                    f"{MINE}/{PROVIDER}",
                    params={"base_policy_revision": grant["policy_revision"]},
                ).status_code
                == 204
            )
            host.command(f"enable {PROVIDER}")
            host.wait(PROVIDER, "Ready")
            offset, third = observation(log, offset, 1)
            assert second.keys().isdisjoint(third) and list(third.values()) == [item]
            assert not modules(alice)[PROVIDER]["granted_inputs"] and not mine(alice)
            host.command(f"enable {OTHER}")
            host.wait(OTHER, "Ready")
            host.command(f"grant {OTHER} provide {SERVICE}")
            offset, both = observation(log, offset, 2)
            assert {v["module"] for v in both.values()} == {PROVIDER, OTHER}
            assert third.items() <= both.items()
            host.command(f"grant {OTHER} provide ear.app")
            offset, only_original = observation(log, offset, 1)
            assert only_original == third
            assert set(modules(alice)) == {PROVIDER}
            host.command(f"revoke {OTHER} provide ear.app")
            offset, restored = observation(log, offset, 2)
            assert restored == both
            assert set(modules(alice)) == {PROVIDER, OTHER}
            host.command(f"disable {OTHER}")
            _, left = observation(log, offset, 1)
            assert left == third
            with db.connect() as conn:
                assert read_format(conn, "lab.reading.v1") == saved
                assert conn.execute(
                    "SELECT count(*) AS n FROM processing_tasks"
                ).fetchone() == {"n": 0}
            print(
                "真实无扩展表绑定 → 描述、格式准入 → HTTP 双账号授权；换绑失效、离线撤权、角色冲突和格式保留通过。"
            )
    finally:
        for pkg in reversed(installed):
            manage("uninstall", pkg, "--cascade")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenon", required=True, type=Path)
    args = parser.parse_args()
    if not __debug__ or os.getuid() == 0:
        parser.error("使用非 root 账号，且不能关闭断言")
    with TemporaryDirectory(prefix="ear-capabilities-") as tmp:
        root = Path(tmp)
        sock = root / "pg"
        with postgres(sock):
            exercise(root, args.tenon.resolve(strict=True), new_test_database(sock))
