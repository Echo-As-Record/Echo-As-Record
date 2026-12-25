"""真实宿主下的独立处理器：只使用临时数据库和合成输入。"""

import argparse
import hashlib
import json
import shutil
import socket
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid7

import httpx2
from tenon_sdk import Frame

from tests.integration.server import postgres, processor_access
from tests.integration.tenon import (
    API,
    CORE,
    SERVICE,
    account,
    initialize,
    install,
    running,
    wait_module,
    wait_task,
)
from tests.support import new_test_database
from tests.test_raw_api import capture
from tools.tenon_packages import build, runner

PRIMARY = "lab.digest.main"
SECOND = "lab.parallel.main"


def assemble(root: Path, name: str) -> Path:
    source = root / "packages" / name
    source.mkdir(mode=0o700)
    # 只使用独立的 Python SDK 和标准库，不导入平台实现。
    runner(source, "-S ./worker.py")
    shutil.copyfile(
        Path(__file__).resolve().parents[1] / "fixtures/task_module.py",
        source / "worker.py",
    )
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
"ear.processor" = ["2.0"]
[[modules.requires]]
service = "ear.task_context"
version = "3.0"
optional = false
''')
    return source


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
    return f"{API}/processing?raw_data_id={meta['id']}&limit=1&processor="


def rows(c: httpx2.Client, task: Frame) -> list[Frame]:
    return (
        c.get(API + "/records", params={"processing_id": task["id"]})
        .raise_for_status()
        .json()["items"]
    )


def verify(c: httpx2.Client, path: str, producer: str, data: bytes) -> Frame:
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
        "240 条逐条交付，中途不可见；错误字段、无效候选、缺回执、混用旧协议均整批拒绝。",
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
    instance = initialize(config)
    installed: list[str] = []
    try:
        install(cli, packages / "core")
        installed.append("ear.core")
        (runtime / "config" / f"{CORE}.toml").write_text(
            f"config_path={json.dumps(str(config))}\n"
        )
        for name in ("digest", "parallel"):
            package = assemble(root, name)
            install(cli, package)
            installed.append(f"lab.{name}")
        manage("grant", CORE, "provide", "ear.task_context")
        manage("grant", CORE, "consume", SERVICE)
        manage("enable", CORE)
        for key in (PRIMARY, SECOND):
            manage("grant", key, "consume", "ear.task_context")
            if key == SECOND:
                manage("grant", key, "provide", SERVICE)
            manage("enable", key)
        url = f"http://127.0.0.1:{port}"
        with (
            httpx2.Client(base_url=url, trust_env=False, timeout=12) as c,
            httpx2.Client(base_url=url, trust_env=False, timeout=12) as other,
        ):
            with running(cli) as host:
                for key in (CORE, PRIMARY, SECOND):
                    host.wait(key, "Ready")
                info = c.get("/info").raise_for_status().json()
                assert info["instance_id"] == instance and info["api_versions"] == [
                    "dev0-2"
                ]
                account(c, "alpha")
                account(other, "beta")
                # 同一标准服务只有 SECOND 获准；不能借它给 PRIMARY 授权或接管任务。
                assert wait_module(c, SECOND)["granted_inputs"] == []
                wait_module(c, PRIMARY, online=False)
                before = put(c, b"before")
                host.command(f"grant {PRIMARY} provide {SERVICE}")
                assert wait_module(c, PRIMARY)["granted_inputs"] == []
                unapproved = put(c, b"unapproved")
                processor_access(c, PRIMARY, True)
                for url in (before, unapproved):
                    for key in (PRIMARY, SECOND):
                        assert c.get(url + key).raise_for_status().json() == {
                            "items": [],
                            "next_cursor": None,
                        }
                large = b"abc" * 400_000
                path = put(c, large)
                assert c.get(path + SECOND).raise_for_status().json() == {
                    "items": [],
                    "next_cursor": None,
                }
                first = verify(c, path, PRIMARY, large)
                assert other.get(path + PRIMARY).status_code == 404 and not rows(
                    other, first
                )
                assert other.get(put(other, b"other") + PRIMARY).json() == {
                    "items": [],
                    "next_cursor": None,
                }
                print(
                    "未获准、未授权不派单；同名提供者不接管。单流多块读取与账号隔离通过。",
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
                ):
                    failed = wait_task(c, put(c, data) + PRIMARY, "failed")
                    assert failed["failure"] == "invalid-result" and not rows(c, failed)
                for data, reason in (
                    (b"reject", "invalid-input"),
                    (b"stage-reject", "unsupported-layout"),
                ):
                    denied = wait_task(c, put(c, data) + PRIMARY, "rejected")
                    assert denied["result_count"] is denied["failure"] is None
                    assert denied["rejection"]["reason"] == reason and not rows(
                        c, denied
                    )
                print(
                    "双处理器独立提交；字节回执、伪造来源与未声明输出均整批拒绝。",
                    flush=True,
                )
                folder = runtime / "data" / PRIMARY
                published = check_staged(c, other, folder)
                held = put(c, b"hold")
                wait_marker(folder / "held")
                assert not rows(c, wait_task(c, held + PRIMARY, "running"))
                processor_access(other, PRIMARY, True)
                waiting = put(other, b"other-queued")
                assert wait_task(other, waiting + PRIMARY, "queued")["attempts"] == 0
                path_settings = f"{API}/users/me/module-settings/{PRIMARY}"
                initial = c.get(path_settings).raise_for_status().json()
                assert initial["settings"] == {"uppercase": False}
                saved = (
                    c.put(
                        path_settings,
                        json={
                            "base_settings_revision": initial["settings_revision"],
                            "settings": {"uppercase": True},
                        },
                    )
                    .raise_for_status()
                    .json()
                )
                assert other.get(path_settings).raise_for_status().json()[
                    "settings"
                ] == {"uppercase": False}
                processor_access(c, PRIMARY, False)
                assert not rows(c, wait_task(c, held + PRIMARY, "running"))
                (folder / "held-go").touch()
                finished = verify(c, held, PRIMARY, b"hold")
                # 同一提供者下另一个账号已排队的任务不受本次撤权影响。
                foreign = verify(other, waiting, PRIMARY, b"other-queued")
                assert not rows(c, foreign)
                processor_access(c, PRIMARY, True)
                next_task = wait_task(c, put(c, b"re-enabled") + PRIMARY, "succeeded")
                assert (
                    rows(c, next_task)[0]["content"]
                    == f"{PRIMARY}:{hashlib.sha256(b're-enabled').hexdigest().upper()}"
                )
                c.put(
                    path_settings,
                    json={
                        "base_settings_revision": saved["settings_revision"],
                        "settings": {"uppercase": False},
                    },
                ).raise_for_status()
                print(
                    "任务设置：原执行沿用旧值，撤权保留设置，重启用后下一任务取得新值，另一账号不受影响。",
                    flush=True,
                )

                # 只失去一个提供者的绑定，另一个提供者仍可处理本人批准的新原件。
                live = wait_module(c, PRIMARY)
                dropped = put(c, b"stage-disconnect") + PRIMARY
                wait_marker(folder / "detached")
                wait_task(c, dropped, "running")
                queued = put(c, b"queued") + PRIMARY
                assert wait_task(c, queued, "queued")["attempts"] == 0
                host.command(f"revoke {PRIMARY} provide {SERVICE}")
                wait_module(c, PRIMARY, online=False)
                lost = wait_task(c, dropped, "failed")
                assert lost["failure"] == "interrupted" and not rows(c, lost)
                retired = wait_task(c, queued, "cancelled")
                assert retired["attempts"] == 0 and not rows(c, retired)
                processor_access(c, SECOND, True)
                offline = put(c, b"offline")
                verify(c, offline, SECOND, b"offline")
                processor_access(c, SECOND, False)
                host.command(f"grant {PRIMARY} provide {SERVICE}")
                assert wait_module(c, PRIMARY, previous=live["policy_revision"])[
                    "granted_inputs"
                ]
                assert c.get(offline + PRIMARY).raise_for_status().json() == {
                    "items": [],
                    "next_cursor": None,
                }
                assert wait_task(c, dropped, "failed") == lost
                assert wait_task(c, queued, "cancelled") == retired
                print(
                    "撤权不追溯执行中任务；单个提供者失联，运行中断、排队取消，其他提供者独立可用。",
                    flush=True,
                )
                interrupted = put(c, b"stage-stop") + PRIMARY
                wait_marker(folder / "paused")
                running_task = wait_task(c, interrupted, "running")
                assert not rows(c, running_task)
            # 宿主完全重启应立即终止旧尝试，不推进数据库租约或伪造失效。
            with running(cli) as host:
                host.wait(CORE, "Ready")
                host.wait(PRIMARY, "Ready")
                assert c.get("/info").raise_for_status().json() == info
                current = wait_module(c, PRIMARY)
                assert current["granted_inputs"]
                assert c.get(offline + PRIMARY).raise_for_status().json() == {
                    "items": [],
                    "next_cursor": None,
                }
                assert wait_task(c, dropped, "failed") == lost
                assert wait_task(c, queued, "cancelled") == retired
                assert wait_task(c, published, "succeeded")["result_count"] == 240
                abandoned = wait_task(c, interrupted, "failed")
                assert (
                    abandoned["attempts"] == 1
                    and abandoned["failure"] == "interrupted"
                    and abandoned["id"] == running_task["id"]
                    and not rows(c, abandoned)
                )
                retry = {
                    "request_id": str(uuid7()),
                    "policy_revision": current["policy_revision"],
                    "retry_processing_id": abandoned["id"],
                    "raw_data_id": abandoned["raw_data_id"],
                    "processor": PRIMARY,
                }
                c.post(API + "/processing", json=retry).raise_for_status()
                retried = wait_task(c, interrupted, "succeeded")
                assert (
                    c.post(API + "/processing", json=retry).raise_for_status().json()
                    == retried
                )
                assert (
                    retried["attempts"] == 2
                    and retried["id"] == abandoned["id"]
                    and len(rows(c, retried)) == 1
                )
                print(
                    "暂存中断不自动续算；同批次显式重试从头读取并重新输出，只发布新尝试。",
                    flush=True,
                )
                assert verify(c, path, PRIMARY, large) == first
                assert wait_task(c, held + PRIMARY, "succeeded") == finished
                verify(c, put(c, b"after restart"), PRIMARY, b"after restart")
                print(
                    "宿主停用中断在途任务，重新启用和宿主重启均不复活旧尝试。",
                    flush=True,
                )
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
