"""真实 Tenon、独立 PostgreSQL 与回环 HTTP 联调。只接受本机宿主二进制，不接受实例地址。"""

import argparse
import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid7

import httpx2

from src.ear_core.config import load_config
from src.ear_core.database import open_database
from src.ear_core.modules.installation import (
    register_processor,
    requirements,
    stage_processor,
)
from tests.integration.server import module, postgres, processor_access
from tests.support import new_test_database
from tests.test_auth import ACCOUNT, CREDENTIALS, LOGIN, REGISTER, bearer
from tests.test_raw_api import capture
from tools.tenon_packages import build

ROOT_DIR = Path(__file__).resolve().parents[2]

CORE = "ear.core.main"
PROCESSOR = "lab.sample.main"
API = "/api/dev0-1"


class Console:
    def __init__(self, process: subprocess.Popen[str]) -> None:
        self.process = process
        self.lines: queue.Queue[str] = queue.Queue()

        def read() -> None:
            assert process.stdout is not None
            for line in process.stdout:
                self.lines.put(line.strip())
            self.lines.put("EOF")

        self.reader = threading.Thread(target=read, daemon=True)
        self.reader.start()

    def command(self, command: str) -> list[str]:
        assert self.process.stdin is not None
        self.process.stdin.write(command + "\n")
        self.process.stdin.flush()
        lines: list[str] = []
        while True:
            line = self.lines.get(timeout=8)
            if line == "ok":
                return lines
            if line == "EOF":
                raise RuntimeError("宿主管理管道提前关闭")
            lines.append(line)

    def wait(self, module: str, state: str) -> str:
        deadline = time.monotonic() + 10
        while True:
            lines = self.command("status")
            for line in lines:
                if line.startswith(f"{module} {state} "):
                    return line
            if time.monotonic() >= deadline:
                raise RuntimeError(f"未达到预期状态: {lines}")
            time.sleep(0.04)


@contextmanager
def running(cli: list[str]) -> Generator[Console]:
    with subprocess.Popen(
        [*cli, "run"], text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as process:
        manager = Console(process)
        try:
            yield manager
        finally:
            if process.poll() is None:
                assert process.stdin is not None
                process.stdin.write("stop\n")
                process.stdin.flush()
                try:
                    process.wait(timeout=25)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                    raise
            manager.reader.join(timeout=2)
            if process.returncode != 0:
                raise RuntimeError("Tenon 未正常退出")


def wait_task(client: httpx2.Client, url: str, state: str) -> dict[str, object]:
    deadline = time.monotonic() + 12
    while True:
        task = client.get(url).raise_for_status().json()["latest"]
        if task and task["status"] == state:
            return task
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"未达到预期处理状态 {state}，当前：{task and task['status']}，分类：{task and task['failure']}"
            )
        time.sleep(0.05)


def upload(client: httpx2.Client, payload: bytes) -> str:
    source = capture(payload) | {
        "type": "sample",
        "format": None,
        "file_name": "synthetic.json",
        "media_type": "application/json",
        "timezone": "UTC",
        "started_at": "2026-12-21T01:00:00Z",
        "ended_at": "2026-12-21T01:00:10Z",
        "capture_note": None,
    }
    path = f"{API}/raw-data/{source['id']}"
    for code in (201, 200):
        response = client.put(
            path,
            data={"metadata": json.dumps(source)},
            files={"file": ("synthetic.json", payload)},
        )
        assert (
            response.status_code == code
            and response.json()["sha256"] == source["sha256"]
        )
    return f"{path}/processing/{PROCESSOR}"


def exercise(cli: list[str], port: int, instance: str) -> None:
    url = f"http://127.0.0.1:{port}"
    with httpx2.Client(base_url=url, trust_env=False, timeout=6) as client:
        with running(cli) as host:
            host.wait(CORE, "Ready")
            host.wait(PROCESSOR, "Ready")
            info = client.get("/info").raise_for_status().json()
            assert info["instance_id"] == instance and info["mode"] == "normal"
            client.post(REGISTER, json=ACCOUNT).raise_for_status()
            session = client.post(LOGIN, json=CREDENTIALS).raise_for_status().json()
            client.headers.update(bearer(session["access_token"]))
            assert not module(client, PROCESSOR)["enabled"]
            payload = b"[2,3,5]"
            disabled = upload(client, payload)
            assert client.get(disabled).json() == {"latest": None}
            processor_access(client, PROCESSOR, True)
            queued = upload(client, payload)
            wait_task(client, queued, "queued")
            host.command(f"grant {PROCESSOR} provide lab.measure")
            completed = wait_task(client, queued, "succeeded")
            assert completed["result_count"] == 2 and completed["attempts"] == 1
            query = {"processing_id": str(completed["id"])}
            rows = (
                client.get(f"{API}/records", params=query)
                .raise_for_status()
                .json()["items"]
            )
            assert len(rows) == 2 and {r["content"] for r in rows} == {
                "sum=10",
                "count=3",
            }
            assert all(
                r["producer"] == PROCESSOR
                and r["user_id"] == session["user"]["id"]
                and r["raw_data_id"] == completed["raw_data_id"]
                for r in rows
            )
            with httpx2.Client(base_url=url, trust_env=False, timeout=6) as other:
                other.post(
                    REGISTER, json=ACCOUNT | {"username": "second"}
                ).raise_for_status()
                token = (
                    other.post(LOGIN, json=CREDENTIALS | {"username": "second"})
                    .raise_for_status()
                    .json()["access_token"]
                )
                other.headers.update(bearer(token))
                assert not module(other, PROCESSOR)["enabled"]
                assert other.get(queued).status_code == 404
                assert (
                    other.get(f"{API}/records", params=query)
                    .raise_for_status()
                    .json()["items"]
                    == []
                )
                assert (
                    other.get(f"{API}/processing/{completed['id']}").status_code == 404
                )
            print(
                "无 SDK 处理器与 Core Ready → 未授权时排队 → 动态授权 → 反向读取输入 → 两条记录入库。",
                flush=True,
            )
            zero = wait_task(client, upload(client, b"[]"), "succeeded")
            assert zero["result_count"] == 0
            for bad in (b"not-json", b"[\xff]"):
                invalid = wait_task(client, upload(client, bad), "failed")
                assert (
                    invalid["failure"] == "invalid-input"
                    and invalid["result_count"] is None
                )
            # 合法 UTF-8 恰好 128 KiB 可处理；多一个空格依然是合法 JSON，但字节超限。
            boundary = payload.ljust(128 * 1024)
            assert (
                wait_task(client, upload(client, boundary), "succeeded")["result_count"]
                == 2
            )
            for oversized in (boundary + b" ", b"x" * (128 * 1024 + 1)):
                too_large = wait_task(client, upload(client, oversized), "failed")
                assert (
                    too_large["failure"] == "input-too-large"
                    and too_large["result_count"] is None
                )
            host.command(f"revoke {CORE} consume lab.measure")
            # 与停进程分开验证：提供者仍 Ready，给绑定变更和任务扫描留下一个完整窗口。
            host.wait(CORE, "Ready")
            host.wait(PROCESSOR, "Ready")
            revoked = upload(client, payload)
            time.sleep(0.75)
            assert wait_task(client, revoked, "queued")["attempts"] == 0
            host.command(f"grant {CORE} consume lab.measure")
            assert wait_task(client, revoked, "succeeded")["attempts"] == 1
            host.command(f"revoke {CORE} consume lab.measure")
            host.command(f"disable {PROCESSOR}")
            assert "Graceful" in host.wait(PROCESSOR, "Stopped")
            assert client.get("/info").json() == info
            pending = upload(client, payload)
            wait_task(client, pending, "queued")
            processor_access(client, PROCESSOR, False)
            assert wait_task(client, pending, "cancelled")["attempts"] == 0
            host.command(f"enable {PROCESSOR}")
            host.wait(PROCESSOR, "Ready")
            host.command(f"grant {CORE} consume lab.measure")
            assert client.get(disabled).json() == {"latest": None}
            processor_access(client, PROCESSOR, True)
            after = wait_task(client, upload(client, payload), "succeeded")
            assert after["result_count"] == 2 and after["id"] != completed["id"]
            print(
                "空结果与错误区分；停用处理器不影响 HTTP，撤权期间取消的任务没有复活。",
                flush=True,
            )
        with running(cli) as host:
            host.wait(CORE, "Ready")
            host.wait(PROCESSOR, "Ready")
            assert client.get("/info").json() == info
            assert client.get(f"{API}/records", params=query).json()["items"] == rows
            assert wait_task(client, queued, "succeeded") == completed
            assert wait_task(client, pending, "cancelled")["attempts"] == 0
            host.command(f"disable {PROCESSOR}")
            assert "Graceful" in host.wait(PROCESSOR, "Stopped")
            host.command(f"disable {CORE}")
            assert "Graceful" in host.wait(CORE, "Stopped")
            print(
                "重启后实例、会话、记录与批次一致；两模块均正常应答并退出。", flush=True
            )


def exercise_failure(cli: list[str], port: int, instance: str, gate: Path) -> None:
    # 第二轮独立启动，仅使用故障注入版。第一条在读到原件后退出，第二条等待撤权。
    with (
        httpx2.Client(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=6
        ) as client,
        running(cli) as host,
    ):
        host.wait(CORE, "Ready")
        host.wait(PROCESSOR, "Ready")
        assert client.get("/info").raise_for_status().json()["instance_id"] == instance
        client.post(REGISTER, json=ACCOUNT).raise_for_status()
        client.headers.update(
            bearer(
                client.post(LOGIN, json=CREDENTIALS)
                .raise_for_status()
                .json()["access_token"]
            )
        )
        policy = processor_access(client, PROCESSOR, True)
        payload = b"[2,3,5]"
        url = upload(client, payload)
        failed = wait_task(client, url, "failed")
        assert (gate / "crashed").is_file()
        assert failed["failure"] == "processor-unavailable", failed["failure"]
        assert failed["attempts"] == 1
        host.wait(PROCESSOR, "Ready")
        assert wait_task(client, url, "failed") == failed
        retry = {
            "request_id": str(uuid7()),
            "policy_revision": policy["policy_revision"],
            "retry_processing_id": failed["id"],
        }
        client.post(url, json=retry).raise_for_status()
        deadline = time.monotonic() + 8
        while not (gate / "reading").is_file():
            if time.monotonic() > deadline:
                raise RuntimeError("处理器没有进入受控等待")
            time.sleep(0.03)
        processor_access(client, PROCESSOR, False)
        (gate / "release").touch()
        cancelled = wait_task(client, url, "cancelled")
        assert cancelled["id"] == failed["id"] and cancelled["attempts"] == 2
        processor_access(client, PROCESSOR, True)
        # 在新任务启动前证明旧计算确实产生了迟到结果，不能只在释放前断言。
        deadline = time.monotonic() + 8
        while not (gate / "extracted").is_file():
            if time.monotonic() > deadline:
                raise RuntimeError("撤权后未产生预期的迟到结果")
            time.sleep(0.03)
        fresh = wait_task(client, upload(client, payload), "succeeded")
        assert fresh["result_count"] == 2
        assert wait_task(client, url, "cancelled") == cancelled
        assert (
            client.get(f"{API}/records", params={"processing_id": str(failed["id"])})
            .raise_for_status()
            .json()["items"]
            == []
        )
        print(
            "注入故障：处理器中途退出，恢复后未重放；显式重试时撤权，迟到结果未落库。",
            flush=True,
        )


def core_only(cli: list[str], port: int, instance: str) -> None:
    # 真实运行根此时只有 Core；没有隐式安装、补充依赖或业务服务许可。
    with (
        running(cli) as host,
        httpx2.Client(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=6
        ) as client,
    ):
        host.wait(CORE, "Ready")
        assert client.get("/info").raise_for_status().json()["instance_id"] == instance
        client.post(REGISTER, json=ACCOUNT | {"username": "empty"}).raise_for_status()
        session = (
            client.post(LOGIN, json=CREDENTIALS | {"username": "empty"})
            .raise_for_status()
            .json()
        )
        client.headers.update(bearer(session["access_token"]))
        assert client.get(API + "/modules").raise_for_status().json() == {"modules": []}
        path = upload(client, b"[1,2]").split("/processing/")[0]
        assert client.get(path + "/file").raise_for_status().content == b"[1,2]"
        (record,) = client.get(API + "/records").raise_for_status().json()["items"]
        assert record["type"] == "base" and record["processing_id"] is None
        print("只安装 Core：空目录、注册登录、原件回读和唯一基础记录通过。", flush=True)


def scenario(binary: Path, root: Path, socket_dir: Path, *, faults: bool) -> None:
    packages = root / "packages"
    runtime = root / "runtime"
    cli = [str(binary), "--root", str(runtime)]

    def manage(*args: str) -> None:
        subprocess.run([*cli, *args], check=True, timeout=10, stdout=subprocess.DEVNULL)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    gate = root / "fault-gate"
    build(packages)
    assert {p.name for p in packages.iterdir()} == {"core"}
    source = root / "sample-source"
    source.mkdir(mode=0o700)
    for file in ("package.toml", "main.py"):
        shutil.copy2(ROOT_DIR / "tests/fixtures/sample" / file, source / file)
    if faults:
        gate.mkdir()
        # 先在临时源码注入，正常签发后绝不修改受审成品。
        program = source / "main.py"
        code = program.read_text()
        assert code.count("    samples = json.loads(") == 1
        program.write_text(
            code.replace(
                "    samples = json.loads(",
                f"""    import os, time
    gate=Path({str(gate)!r})
    if not (gate/'crashed').exists():
        (gate/'crashed').touch()
        os._exit(3)
    (gate/'reading').touch()
    end=time.monotonic()+7
    while not (gate/'release').exists():
        if time.monotonic()>end: raise ValueError
        time.sleep(0.02)
    (gate/'extracted').touch()
    samples = json.loads(""",
            )
        )
    assert {f.name for f in source.iterdir()} == {"package.toml", "main.py"}
    manage("inspect", str(source))
    stage_processor(source, packages / "sample")
    assert {f.name for f in (packages / "sample").iterdir()} == {
        "package.toml",
        "main.py",
        "ear-delivery.json",
    }
    config = root / "synthetic.toml"
    dsn = new_test_database(socket_dir)
    config.write_text(
        f'[server]\nport={port}\n[auth]\nregistration_enabled=true\n[storage]\ndsn={json.dumps(dsn)}\ndirectory="files"\n',
        encoding="utf-8",
    )
    instance = (
        subprocess.check_output(
            [
                sys.executable,
                "-B",
                str(ROOT_DIR / "main.py"),
                "--config",
                str(config),
                "--init",
            ],
            text=True,
            timeout=10,
        )
        .strip()
        .split("：")[-1]
    )
    installed: list[str] = []
    try:
        manage("install", str(packages / "core"), "--approve")
        installed.append("ear.core")
        (runtime / "config" / f"{CORE}.toml").write_text(
            f"config_path = {json.dumps(str(config))}\n", encoding="utf-8"
        )
        storage = load_config(config).storage
        assert storage is not None
        db = open_database(storage, root)
        assert str(db.instance_id) == instance
        if not faults:
            manage("enable", CORE)
            core_only(cli, port, instance)
            manage("disable", CORE)
        manage("install", str(packages / "sample"), "--approve")
        installed.append("lab.sample")
        register_processor(db, packages / "sample")
        supplement = root / "requires.toml"
        supplement.write_text(requirements(db), encoding="utf-8")
        manage("set-requires", CORE, str(supplement))
        manage("grant", CORE, "provide", "ear.task_context")
        manage("grant", PROCESSOR, "consume", "ear.task_context")
        manage("grant", CORE, "consume", "lab.measure")
        manage("enable", CORE)
        manage("enable", PROCESSOR)
        if faults:
            manage("grant", PROCESSOR, "provide", "lab.measure")
            exercise_failure(cli, port, instance, gate)
        else:
            exercise(cli, port, instance)
    finally:
        for package in reversed(installed):
            manage("uninstall", package, "--cascade")


def verify(binary: Path, root: Path) -> None:
    socket_dir = root / "socket"
    with postgres(socket_dir):
        for faults in (False, True):
            dest = root / ("fault" if faults else "normal")
            dest.mkdir()
            scenario(binary, dest, socket_dir, faults=faults)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("验收时不能关闭断言")
    parser = argparse.ArgumentParser(
        description="使用可信的本机 Tenon 二进制进行隔离验收"
    )
    parser.add_argument("--tenon", required=True, type=Path)
    binary = parser.parse_args().tenon.resolve(strict=True)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error("需要可执行的 Tenon")
    with TemporaryDirectory(prefix="ear-tenon-", dir="/tmp") as tmp:
        verify(binary, Path(tmp))
