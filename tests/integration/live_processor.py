"""真实 Tenon + PostgreSQL + dev0-3，验证从获准发现到单次提交的链路。"""

import argparse
import json
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid7

import httpx2

from src.tenon_rpc import Frame
from tests.integration.capabilities import (
    MINE,
    PREFIX,
    SERVICE,
    account,
    mine,
    modules,
)
from tests.integration.source import (
    CORE,
    ROOT_DIR,
    init_runtime,
    install,
    install_core,
    sdk_probe,
)
from tests.integration.tenon import initialize, running
from tests.test_raw_api import capture

ID = "lab.hash.main"


def until[T](read: Callable[[], T | None]) -> T:
    end = time.monotonic() + 18
    while True:
        result = read()
        if result is not None:
            return result
        if time.monotonic() >= end:
            raise TimeoutError("fixture state not reached")
        time.sleep(0.04)


def provider(root: Path) -> None:
    root.mkdir(mode=0o700)
    shutil.copyfile(ROOT_DIR / "tests/fixtures/task_module.py", root / "main.py")
    (root / "package.toml").write_text("""manifest_version = 1
[package]
namespace="lab"
id="hash"
version="1.0.0"
[[modules]]
id="main"
name="合成测量"
version="1.0.0"
protocol="1.0"
pipe=true
command=["./run"]
[modules.provides]
"eupho.processor"=["2.0"]
[[modules.requires]]
service="eupho.task_context"
version="4.1"
""")
    sdk_probe(root, "./main.py")


def put(client: httpx2.Client, content: bytes) -> str:
    metadata = capture(content)
    url = f"{PREFIX}/raw-data/{metadata['id']}"
    for code in (201, 200):
        result = client.put(
            url,
            data={"metadata": json.dumps(metadata)},
            files={"file": ("sample.csv", content, "text/csv")},
        )
        assert result.status_code == code, result.status_code
    return f"{PREFIX}/processing?raw_data_id={metadata['id']}&processor={ID}&limit=1"


def latest(client: httpx2.Client, url: str) -> Frame | None:
    items = client.get(url).raise_for_status().json()["items"]
    return items[0] if items else None


def wait(client: httpx2.Client, url: str, state: str) -> Frame:
    def poll() -> Frame | None:
        task = latest(client, url)
        if task and task["status"] == state:
            return task
        if task and task["status"] not in ("running", "queued"):
            raise AssertionError((state, task["status"], task["failure"]))
        return None

    return until(poll)


def rows(client: httpx2.Client, task: Frame) -> list[Frame]:
    return (
        client.get(PREFIX + "/records", params={"processing_id": task["id"]})
        .raise_for_status()
        .json()["items"]
    )


def exercise(root: Path, tenon: Path) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    rt = root / "rt"
    provider(root / "processor")
    cli = init_runtime(tenon, rt)

    def manage(*args: str) -> str:
        return subprocess.check_output([*cli, *args], timeout=15, text=True)

    install_core(cli, rt)
    install(cli, root / "processor")
    instance = initialize(cli, port)
    for a, b, service in [(CORE, ID, "eupho.task_context"), (ID, CORE, SERVICE)]:
        manage("grant", a, "provide", service)
        manage("grant", b, "consume", service)
    for name in [CORE, ID]:
        manage("enable", name)
    url = f"http://127.0.0.1:{port}"
    with (
        httpx2.Client(base_url=url, trust_env=False, timeout=12) as c,
        httpx2.Client(base_url=url, trust_env=False, timeout=12) as beta,
    ):
        with running(cli) as host:
            host.wait(CORE, "Ready")
            host.wait(ID, "Ready")
            info = c.get("/info").raise_for_status().json()
            assert info["instance_id"] == str(instance) and info["api_versions"] == [
                "dev0-3"
            ]
            account(c, "alpha")
            account(beta, "beta")
            entry = until(lambda: modules(c).get(ID))
            prior = put(c, b"pregrant")
            assert latest(c, prior) is None
            approved = (
                c.put(
                    f"{MINE}/{ID}",
                    json={
                        "confirm_inputs": True,
                        "base_policy_revision": entry["policy_revision"],
                    },
                )
                .raise_for_status()
                .json()
            )
            assert latest(c, prior) is None and not mine(beta)
            ok = put(c, b"x" * (1024 * 1024 + 3))
            done = wait(c, ok, "succeeded")
            assert (
                done["result_count"] == 1
                and len(rows(c, done)) == 1
                and not rows(beta, done)
            )
            assert beta.get(ok).status_code == 404
            for sample, expected in ((b"partial", 1), (b"partial-empty", 0)):
                partial = wait(c, put(c, sample), "partial")
                assert partial["partial"] == {
                    "succeeded_units": 2,
                    "failed_units": 1,
                    "gaps_truncated": False,
                }
                assert partial["result_count"] == len(rows(c, partial)) == expected
                assert partial["failure"] is None
                detail_url = f"{PREFIX}/processing/{partial['id']}"
                detail = c.get(detail_url).raise_for_status().json()
                assert detail["partial"]["gaps"] == [
                    {"start_ms": 300, "end_ms": 600, "reason": "window-timeout"}
                ]
                assert beta.get(detail_url).status_code == 404
            for sample in (b"reject", b"stage-reject"):
                path = put(c, sample)
                denied = wait(c, path, "rejected")
                assert denied["rejection"]["message"] and not rows(c, denied)
                assert denied["failure"] is None and denied["result_count"] is None
                assert (
                    c.post(
                        PREFIX + "/processing",
                        json={
                            "request_id": str(uuid7()),
                            "retry_processing_id": denied["id"],
                            "raw_data_id": denied["raw_data_id"],
                            "processor": ID,
                            "policy_revision": approved["policy_revision"],
                        },
                    ).status_code
                    == 409
                )
            for invalid in (
                b"bad-digest",
                b"forged",
                b"stage-invalid",
                b"stage-mixed",
                b"stage-bad-coverage",
            ):
                failed = wait(c, put(c, invalid), "failed")
                assert failed["failure"] == "invalid-result" and not rows(c, failed)
            print(
                "真实 4.1 通道：单流多块成功、部分成功含零条、账号隔离、错误回执、打回和部分结果回滚通过。",
                flush=True,
            )
            data = rt / "data" / ID
            first = put(c, b"stage-stop")
            until(lambda: True if (data / "paused").exists() else None)
            second = put(c, b"queued")
            wait(c, second, "queued")
            host.command(f"revoke {ID} provide {SERVICE}")
            interrupted = wait(c, first, "failed")
            assert interrupted["failure"] == "interrupted" and not rows(c, interrupted)
            wait(c, second, "cancelled")
            assert not modules(c) and mine(c)
            offline = put(c, b"offline")
            host.command(f"grant {ID} provide {SERVICE}")
            new = until(lambda: modules(c).get(ID))
            assert (
                new["granted_inputs"]
                and new["policy_revision"] != approved["policy_revision"]
            )
            assert latest(c, offline) is None and latest(c, first) == interrupted
            retry = {
                "request_id": str(uuid7()),
                "retry_processing_id": interrupted["id"],
                "raw_data_id": interrupted["raw_data_id"],
                "processor": ID,
                "policy_revision": new["policy_revision"],
            }
            c.post(PREFIX + "/processing", json=retry).raise_for_status()
            retried = wait(c, first, "succeeded")
            assert retried["id"] == interrupted["id"] and retried["attempts"] == 2
            assert (
                c.post(PREFIX + "/processing", json=retry).raise_for_status().json()
                == retried
                and len(rows(c, retried)) == 1
            )
            held = put(c, b"hold")
            until(lambda: True if (data / "held").exists() else None)
            (grant,) = mine(c)
            assert (
                c.delete(
                    f"{MINE}/{ID}",
                    params={"base_policy_revision": grant["policy_revision"]},
                ).status_code
                == 204
            )
            assert not rows(c, wait(c, held, "running"))
            (data / "held-go").touch()
            assert len(rows(c, wait(c, held, "succeeded"))) == 1
            assert latest(c, put(c, b"after revoke")) is None
        with running(cli) as host:
            host.wait(CORE, "Ready")
            assert c.get("/info").raise_for_status().json()["instance_id"] == str(
                instance
            )
            assert not until(lambda: modules(c).get(ID))["granted_inputs"]
            assert latest(c, first) == retried and latest(c, offline) is None
            assert c.get(detail_url).raise_for_status().json() == detail
            assert latest(c, prior) is None and not mine(c)
            print(
                "失联终止排队与在途、显式重试去重、离线不补算、撤权和重启历史校验通过。",
                flush=True,
            )
    manage("uninstall", "lab.hash")
    manage("uninstall", "eupho.core")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenon", required=True, type=Path)
    args = parser.parse_args()
    if not __debug__ or os.getuid() == 0:
        parser.error("必须使用非 root 且开启断言")
    with TemporaryDirectory(prefix="eupho-live-processor-") as temp:
        root = Path(temp)
        exercise(root, args.tenon.resolve(strict=True))
