"""真实宿主下的独立处理器：只使用临时数据库和合成输入。"""

import argparse
import hashlib
import json
import shlex
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid7

import httpx2
from pydantic import SecretStr

from src.ear_core.config import StorageConfig
from src.ear_core.database import open_database
from src.ear_core.modules.installation import (
    register_processor,
    requirements,
    stage_processor,
)
from src.ear_core.modules.models import Object
from tests.integration.app import account
from tests.integration.server import module, postgres, processor_access
from tests.integration.tenon import API, CORE, running, wait_task
from tests.support import new_test_database
from tests.test_raw_api import capture
from tools.tenon_packages import build

PRIMARY = "lab.digest.main"
SECOND = "lab.parallel.main"


def assemble(root: Path, name: str) -> Path:
    packages = root / "packages"
    source = root / name
    source.mkdir(mode=0o700)
    for file in ("tenon_sdk.py", "TENON-LICENSE"):
        shutil.copy2(packages / "core" / file, source / file)
    # 自己的启动入口，不继承开发环境或复制任何 Ear 程序。
    runner = source / "run"
    runner.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -B -E -S -u ./worker.py\n"
    )
    runner.chmod(0o700)
    shutil.copyfile(
        Path(__file__).resolve().parents[1] / "fixtures/task_module.py",
        source / "worker.py",
    )
    version = "1.1" if name == "digest" else "1.0"
    (source / "package.toml").write_text(f'''manifest_version = 1
[package]
namespace = "lab"
id = "{name}"
version = "1.0.0"
[[modules]]
id = "main"
name = "合成摘要"
version = "1.0.0"
protocol = "1.0"
command = ["./run"]
[modules.provides]
"lab.analyze" = ["1.0"]
[[modules.requires]]
service = "ear.task_context"
version = "{version}"
optional = false
[modules.extensions.ear]
version = 1
role = "processor"
[modules.extensions.ear.processor]
task_protocol = "{version}"
service = "lab.analyze"
version = "1.0"
inputs = [{{type="imu"}}]
outputs = [{{type="digest",evidence="computed"}}]
''')
    target = packages / name
    stage_processor(source, target)
    return target


def put(c: httpx2.Client, data: bytes) -> str:
    meta = capture(data)
    path = f"{API}/raw-data/{meta['id']}"
    for expected in (201, 200):
        response = c.put(
            path,
            data={"metadata": json.dumps(meta)},
            files={"file": ("synthetic.csv", data)},
        )
        assert response.status_code == expected, response.status_code
    return path + "/processing/"


def rows(c: httpx2.Client, task: Object) -> list[Object]:
    return (
        c.get(API + "/records", params={"processing_id": task["id"]})
        .raise_for_status()
        .json()["items"]
    )


def verify(c: httpx2.Client, path: str, producer: str, data: bytes) -> Object:
    task = wait_task(c, path + producer, "succeeded")
    assert task["attempts"] == 1 and task["result_count"] == 1
    (row,) = rows(c, task)
    assert row["producer"] == producer and row["raw_data_id"] == task["raw_data_id"]
    assert row["content"] == f"{producer}:{hashlib.sha256(data).hexdigest()}"
    return task


def wait_marker(path: Path) -> None:
    deadline = time.monotonic() + 12
    while not path.exists():
        if time.monotonic() >= deadline:
            raise RuntimeError(f"处理器未到达检查点 {path.name}")
        time.sleep(0.05)


def check_staged(c: httpx2.Client, other: httpx2.Client, folder: Path) -> str:
    path = put(c, b"stage-large") + PRIMARY
    wait_marker(folder / "staged")
    pending = wait_task(c, path, "running")
    assert (
        pending["result_count"] is None
        and not rows(c, pending)
        and not rows(other, pending)
    )
    (folder / "staged-go").touch()
    done = wait_task(c, path, "succeeded")
    assert (
        done["id"] == pending["id"]
        and done["attempts"] == 1
        and done["result_count"] == 240
    )
    seen: list[str] = []
    filters = {"processing_id": str(done["id"]), "limit": "70"}
    while True:
        page = c.get(API + "/records", params=filters).raise_for_status().json()
        for item in page["items"]:
            assert (
                item["raw_data_id"] == done["raw_data_id"]
                and item["producer"] == PRIMARY
            )
            seen.append(item["content"])
        if page["next_cursor"] is None:
            break
        filters["cursor"] = page["next_cursor"]
    assert len(seen) == 240 and set(seen) == {
        f"{i}:{j}:" + "x" * 9000 for i in range(6) for j in range(40)
    }
    assert not rows(other, done)
    for value in (
        b"stage-invalid",
        b"stage-gap",
        b"stage-conflict",
        b"stage-mixed",
        b"stage-incomplete",
        b"stage-fail",
    ):
        failed = wait_task(c, put(c, value) + PRIMARY, "failed")
        assert failed["failure"] == (
            "processor-failed" if value == b"stage-fail" else "invalid-result"
        ) and not rows(c, failed)
    print(
        "6 块 240 条分批提交，中途不可见；重复块去重，末块失败、冲突、缺块和混用整批拒绝。",
        flush=True,
    )
    return path


def scenario(binary: Path, root: Path, dsn: str) -> None:
    packages, runtime = root / "packages", root / "runtime"
    build(packages)
    cli = [str(binary), "--root", str(runtime)]

    def manage(*args: str) -> None:
        subprocess.run([*cli, *args], check=True, timeout=15, stdout=subprocess.DEVNULL)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = root / "ear.toml"
    config.write_text(
        f'[server]\nport={port}\n[auth]\nregistration_enabled=true\n[storage]\ndsn={json.dumps(dsn)}\ndirectory="files"\n'
    )
    db = open_database(
        StorageConfig(dsn=SecretStr(dsn), directory="files"), root, initialize=True
    )
    installed: list[str] = []
    try:
        manage("install", str(packages / "core"), "--approve")
        installed.append("ear.core")
        (runtime / "config" / f"{CORE}.toml").write_text(
            f"config_path={json.dumps(str(config))}\n"
        )
        for name in ("digest", "parallel"):
            package = assemble(root, name)
            register_processor(db, package)
            manage("install", str(package), "--approve")
            installed.append(f"lab.{name}")
        supplement = root / "requires.toml"
        deps = requirements(db)
        assert deps.count("lab.analyze") == 1
        supplement.write_text(deps)
        manage("set-requires", CORE, str(supplement))
        manage("grant", CORE, "provide", "ear.task_context")
        manage("grant", CORE, "consume", "lab.analyze")
        manage("enable", CORE)
        for key in (PRIMARY, SECOND):
            manage("grant", key, "consume", "ear.task_context")
            if key == SECOND:
                manage("grant", key, "provide", "lab.analyze")
            manage("enable", key)
        url = f"http://127.0.0.1:{port}"
        with (
            httpx2.Client(base_url=url, trust_env=False, timeout=12) as c,
            httpx2.Client(base_url=url, trust_env=False, timeout=12) as other,
        ):
            with running(cli) as host:
                for key in (CORE, PRIMARY, SECOND):
                    host.wait(key, "Ready")
                account(c, "alpha")
                account(other, "beta")
                assert not module(c, PRIMARY)["enabled"]
                before = put(c, b"before")
                processor_access(c, PRIMARY, True)
                assert c.get(before + PRIMARY).json() == {"latest": None}
                large = b"abc" * 400_000
                path = put(c, large)
                assert wait_task(c, path + PRIMARY, "queued")["attempts"] == 0
                assert c.get(path + SECOND).json() == {"latest": None}
                host.command(f"grant {PRIMARY} provide lab.analyze")
                first = verify(c, path, PRIMARY, large)
                assert module(c, PRIMARY)["availability"] == "available"
                assert other.get(path + PRIMARY).status_code == 404 and not rows(
                    other, first
                )
                assert other.get(put(other, b"other") + PRIMARY).json() == {
                    "latest": None
                }
                print(
                    "未授权时排队；同名提供者不接管。跨窗口读取与账号隔离通过。",
                    flush=True,
                )
                processor_access(c, SECOND, True)
                pair = put(c, b"new-source")
                for key in (PRIMARY, SECOND):
                    verify(c, pair, key, b"new-source")
                processor_access(c, SECOND, False)
                for data in (
                    b"bad-size",
                    b"bad-digest",
                    b"forged",
                    b"mismatch",
                    b"reject",
                ):
                    failed = wait_task(c, put(c, data) + PRIMARY, "failed")
                    assert failed["failure"] == (
                        "invalid-input" if data == b"reject" else "invalid-result"
                    ), failed["failure"]
                    assert not rows(c, failed)
                print(
                    "双处理器独立提交；字节回执、伪造来源与未声明输出均整批拒绝。",
                    flush=True,
                )
                folder = runtime / "data" / PRIMARY
                published = check_staged(c, other, folder)
                held = put(c, b"hold")
                wait_marker(folder / "held")
                assert not rows(c, wait_task(c, held + PRIMARY, "running"))
                processor_access(c, PRIMARY, False)
                cancelled = wait_task(c, held + PRIMARY, "cancelled")
                assert not rows(c, cancelled)
                processor_access(c, PRIMARY, True)
                verify(c, put(c, b"re-enabled"), PRIMARY, b"re-enabled")
                interrupted = put(c, b"stage-stop") + PRIMARY
                wait_marker(folder / "paused")
                running_task = wait_task(c, interrupted, "running")
                assert not rows(c, running_task)
            # 本次真实停机丢弃候选。只在隔离库推进租约，避免靠墙钟等待 60 秒。
            with db.connect() as conn:
                conn.execute(
                    "UPDATE processing_tasks SET lease_until=clock_timestamp()-interval '1 second' WHERE id=%s AND status='running'",
                    (running_task["id"],),
                )
            with running(cli) as host:
                host.wait(CORE, "Ready")
                host.wait(PRIMARY, "Ready")
                assert wait_task(c, published, "succeeded")["result_count"] == 240
                abandoned = wait_task(c, interrupted, "failed")
                assert (
                    abandoned["attempts"] == 1
                    and abandoned["id"] == running_task["id"]
                    and not rows(c, abandoned)
                )
                c.post(
                    interrupted,
                    json={
                        "request_id": str(uuid7()),
                        "policy_revision": module(c, PRIMARY)["policy_revision"],
                        "retry_processing_id": abandoned["id"],
                    },
                ).raise_for_status()
                retried = wait_task(c, interrupted, "succeeded")
                assert (
                    retried["attempts"] == 2
                    and retried["id"] == abandoned["id"]
                    and len(rows(c, retried)) == 1
                )
                print(
                    "暂存中断不自动续算；同批次显式重试从第 0 块开始，只发布新尝试。",
                    flush=True,
                )
                assert verify(c, path, PRIMARY, large) == first
                assert wait_task(c, held + PRIMARY, "cancelled") == cancelled
                verify(c, put(c, b"after restart"), PRIMARY, b"after restart")
                print("执行中停用取消，重新启用和宿主重启均不复活旧尝试。", flush=True)
    finally:
        for package in reversed(installed):
            manage("uninstall", package, "--cascade")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="临时真实宿主与合成外部处理器，不连接已有服务"
    )
    parser.add_argument("--tenon", type=Path, required=True)
    if not __debug__:
        parser.error("验收需要启用断言")
    binary = parser.parse_args().tenon.resolve(strict=True)
    with TemporaryDirectory(prefix="ear-processor-", dir="/tmp") as tmp:
        folder = Path(tmp)
        with postgres(folder / "socket"):
            scenario(binary, folder, new_test_database(folder / "socket"))
