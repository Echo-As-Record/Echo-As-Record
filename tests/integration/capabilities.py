"""真实 Tenon 上的无扩展表服务发现，不读取或发布任何实例数据。"""

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from src.ear_core.processing.capabilities import parse_description
from src.tenon_rpc import Frame
from tests.integration.tenon import CORE, ROOT_DIR, running
from tools.tenon_packages import CORE_FILES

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
"""


def observer(target: Path) -> None:
    # 仅装配探测入口。使用与 Core 相同的适配层，不改写正常交付的清单或启动器。
    target.mkdir(mode=0o700)
    for name in {
        *CORE_FILES,
        "src/ear_core/processing/capabilities.py",
        "src/ear_core/processing/discovery.py",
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


def exercise(root: Path, binary: Path) -> None:
    rt = root / "rt"
    cli = [str(binary), "--root", str(rt)]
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
        manage("grant", CORE, "provide", "ear.task_context")
        manage("grant", PROVIDER, "consume", "ear.task_context")
        manage("grant", CORE, "consume", SERVICE)
        manage("grant", CORE, "consume", "ear.app")
        manage("grant", OTHER, "consume", "ear.task_context")
        manage("enable", CORE)
        manage("enable", PROVIDER)
        with running(cli) as host:
            host.wait(CORE, "Ready")
            host.wait(PROVIDER, "Ready")
            offset, _ = observation(log, 0, 0)
            host.command(f"grant {PROVIDER} provide {SERVICE}")
            offset, first = observation(log, offset, 1)
            (item,) = first.values()
            assert item["module"] == PROVIDER and item["name"] == "合成计数"
            assert (item["version"], item["service_version"]) == ("1.2.3+test", "1.0")
            description = parse_description(item["description"])
            assert description.spec.allows("reading", "lab.reading.v1", "computed")
            host.command(f"revoke {PROVIDER} provide {SERVICE}")
            offset, _ = observation(log, offset, 0)
            host.command(f"grant {PROVIDER} provide {SERVICE}")
            offset, second = observation(log, offset, 1)
            assert first.keys().isdisjoint(second) and list(second.values()) == [item]
            host.command(f"disable {PROVIDER}")
            host.wait(PROVIDER, "Stopped")
            offset, _ = observation(log, offset, 0)
            host.command(f"enable {PROVIDER}")
            host.wait(PROVIDER, "Ready")
            offset, third = observation(log, offset, 1)
            assert second.keys().isdisjoint(third) and list(third.values()) == [item]
            host.command(f"enable {OTHER}")
            host.wait(OTHER, "Ready")
            host.command(f"grant {OTHER} provide {SERVICE}")
            offset, both = observation(log, offset, 2)
            assert {v["module"] for v in both.values()} == {PROVIDER, OTHER}
            assert third.items() <= both.items()
            host.command(f"grant {OTHER} provide ear.app")
            offset, only_original = observation(log, offset, 1)
            assert only_original == third
            host.command(f"revoke {OTHER} provide ear.app")
            offset, restored = observation(log, offset, 2)
            assert restored == both
            host.command(f"disable {OTHER}")
            _, left = observation(log, offset, 1)
            assert left == third
            print(
                "无扩展表：授权与换绑通过；多角色冲突只移除冲突提供者，未影响另一合法绑定。"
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
        exercise(Path(tmp), args.tenon.resolve(strict=True))
