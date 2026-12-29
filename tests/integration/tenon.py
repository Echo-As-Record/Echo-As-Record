"""真实 Tenon、独立 PostgreSQL 与回环 HTTP 联调。只接受本机宿主二进制，不接受实例地址。"""

import argparse
import json
import os
import queue
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid7

import httpx2
from tenon_sdk import Frame

from tests.integration.server import processor_access
from tests.integration.source import CORE, ROOT_DIR, init_runtime, install, install_core
from tests.test_auth import ACCOUNT, CREDENTIALS, bearer
from tests.test_raw_api import capture

PROCESSOR = "lab.sample.main"
API = "/api/dev0-3"
SERVICE = "eupho.processor"


def initialize(cli: list[str], port: int, *, legacy: bool = False) -> str:
    """仅在临时根首次启动 Core，通过管理员 HTTP 接口开放合成测试注册。"""
    root = Path(cli[-1])
    data = root / "data" / CORE
    assert not any(data.iterdir())
    config = root / "config" / f"{CORE}.toml"
    server = f"[server]\nport={port}\nlegacy_data_api = {str(legacy).lower()}\n"
    owner = {"username": "fixture_owner", "password": uuid7().hex}
    with config.open("x") as f:
        config.chmod(0o600)
        f.write(
            server
            + "[initial_admin]\n"
            + "".join(f"{k}={json.dumps(v)}\n" for k, v in owner.items())
        )
    subprocess.run([*cli, "enable", CORE], check=True, timeout=15)
    with (
        running(cli) as host,
        httpx2.Client(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=10
        ) as c,
    ):
        host.wait(CORE, "Ready", timeout=30)
        info = c.get("/info").raise_for_status().json()
        instance = (data / "originals/.eupho-instance").read_text()
        assert (
            info["mode"] == "normal"
            and info["instance_id"] == instance
            and UUID(instance).version == 7
        )
        assert c.post(API + "/auth/register", json=ACCOUNT).status_code == 403
        session = (
            c.post(API + "/auth/login", json=owner | {"device_id": str(uuid7())})
            .raise_for_status()
            .json()
        )
        assert session["user"]["is_admin"] is True
        c.headers.update(bearer(session["access_token"]))
        url = API + "/admin/settings"
        settings = c.get(url).raise_for_status().json()
        assert settings == {
            "registration_enabled": False,
            "session_days": 90,
            "max_upload_bytes": 536870912,
        }
        c.put(url, json=settings | {"registration_enabled": True}).raise_for_status()
        c.post(API + "/auth/logout").raise_for_status()
    config.write_text(server)
    subprocess.run([*cli, "disable", CORE], check=True, timeout=15)
    return instance


def account(client: httpx2.Client, name: str) -> Frame:
    client.post(
        f"{API}/auth/register", json=ACCOUNT | {"username": name}
    ).raise_for_status()
    session = (
        client.post(f"{API}/auth/login", json=CREDENTIALS | {"username": name})
        .raise_for_status()
        .json()
    )
    client.headers.update(bearer(session["access_token"]))
    return session


def wait_module(
    client: httpx2.Client,
    name: str,
    *,
    online: bool = True,
    previous: str | None = None,
) -> Frame:
    # Ready 先于业务准入；重启后的首次查询还可能命中旧绑定。
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        entries = client.get(f"{API}/modules").raise_for_status().json()["modules"]
        entry = next((entry for entry in entries if entry["id"] == name), None)
        if online and entry and entry["policy_revision"] != previous:
            assert entry["role"] == "processor"
            return entry
        if not online and entry is None:
            return {}
        time.sleep(0.04)
    raise TimeoutError(f"未等到处理器目录更新：{name}, online={online}")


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

    def wait(self, module: str, state: str, *, timeout: float = 10) -> str:
        deadline = time.monotonic() + timeout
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


def wait_task(client: httpx2.Client, url: str, state: str) -> Frame:
    deadline = time.monotonic() + 12
    while True:
        items = client.get(url).raise_for_status().json()["items"]
        task = items[0] if items else None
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
    return f"{API}/processing?raw_data_id={source['id']}&limit=1&processor={PROCESSOR}"


def exercise(cli: list[str], port: int, instance: str) -> None:
    url = f"http://127.0.0.1:{port}"
    with httpx2.Client(base_url=url, trust_env=False, timeout=6) as client:
        with running(cli) as host:
            host.wait(CORE, "Ready")
            host.wait(PROCESSOR, "Ready")
            info = client.get("/info").raise_for_status().json()
            assert info["instance_id"] == instance and info["mode"] == "normal"
            assert info["api_versions"] == ["dev0-3"]
            session = account(client, "alice")
            wait_module(client, PROCESSOR, online=False)
            payload = b"[2,3,5]"
            invisible = upload(client, payload)
            host.command(f"grant {PROCESSOR} provide {SERVICE}")
            assert wait_module(client, PROCESSOR)["granted_inputs"] == []
            disabled = upload(client, payload)
            policy = processor_access(client, PROCESSOR, True)
            assert policy["granted_inputs"]
            for path in (invisible, disabled):
                assert client.get(path).raise_for_status().json() == {
                    "items": [],
                    "next_cursor": None,
                }
            queued = upload(client, payload)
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
                account(other, "second")
                assert wait_module(other, PROCESSOR)["granted_inputs"] == []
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
                "无 SDK 处理器：未获准或未授权不排队；动态授权后反向读取新输入并提交两条记录。",
                flush=True,
            )
            zero = wait_task(client, upload(client, b"[]"), "succeeded")
            assert zero["result_count"] == 0 and "rejection" not in zero
            for bad in (b"not-json", b"[\xff]"):
                invalid = wait_task(client, upload(client, bad), "rejected")
                assert (
                    invalid["failure"] is None
                    and invalid["rejection"]
                    == {
                        "reason": "invalid-input",
                        "message": "仅支持 UTF-8 JSON 整数数组。",
                    }
                    and invalid["result_count"] is None
                )
            # 合法 UTF-8 恰好 128 KiB 可处理；多一个空格依然是合法 JSON，但字节超限。
            boundary = payload.ljust(128 * 1024)
            assert (
                wait_task(client, upload(client, boundary), "succeeded")["result_count"]
                == 2
            )
            for oversized in (boundary + b" ", b"x" * (128 * 1024 + 1)):
                too_large = wait_task(client, upload(client, oversized), "rejected")
                assert (
                    too_large["failure"] is None
                    and too_large["rejection"]
                    == {
                        "reason": "input-too-large",
                        "message": "样本不能超过 128 KiB。",
                    }
                    and too_large["result_count"] is None
                )
            # 仅撤销宿主服务许可，模块仍为 Ready；旧授权不能让离线材料入队。
            host.command(f"revoke {CORE} consume {SERVICE}")
            wait_module(client, PROCESSOR, online=False)
            host.wait(CORE, "Ready")
            host.wait(PROCESSOR, "Ready")
            revoked = upload(client, payload)
            stale = {
                "base_policy_revision": policy["policy_revision"],
                "confirm_inputs": True,
            }
            access_url = f"{API}/users/me/module-grants/{PROCESSOR}"
            assert client.put(access_url, json=stale).status_code == 503
            host.command(f"grant {CORE} consume {SERVICE}")
            restored = wait_module(
                client, PROCESSOR, previous=policy["policy_revision"]
            )
            assert restored["granted_inputs"]
            assert client.put(access_url, json=stale).status_code == 409
            assert client.get(revoked).raise_for_status().json() == {
                "items": [],
                "next_cursor": None,
            }
            assert (
                wait_task(client, upload(client, payload), "succeeded")["attempts"] == 1
            )
            host.command(f"disable {PROCESSOR}")
            assert "Graceful" in host.wait(PROCESSOR, "Stopped")
            wait_module(client, PROCESSOR, online=False)
            assert client.get("/info").json() == info
            stopped = upload(client, payload)
            # 离线时仅凭我的授权列表撤销；重启不能恢复已撤销的账号授权。
            processor_access(client, PROCESSOR, False)
            host.command(f"enable {PROCESSOR}")
            host.wait(PROCESSOR, "Ready")
            assert wait_module(client, PROCESSOR)["granted_inputs"] == []
            processor_access(client, PROCESSOR, True)
            after = wait_task(client, upload(client, payload), "succeeded")
            assert after["result_count"] == 2 and after["id"] != completed["id"]
            print(
                "空结果与打回区分；停用处理器不影响 HTTP，离线可撤权，复联不补算。",
                flush=True,
            )
        with running(cli) as host:
            host.wait(CORE, "Ready")
            host.wait(PROCESSOR, "Ready")
            assert client.get("/info").json() == info
            assert client.get(f"{API}/records", params=query).json()["items"] == rows
            assert wait_task(client, queued, "succeeded") == completed
            assert wait_module(client, PROCESSOR)["granted_inputs"]
            for path in (invisible, disabled, revoked, stopped):
                assert client.get(path).raise_for_status().json() == {
                    "items": [],
                    "next_cursor": None,
                }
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
        account(client, "alice")
        wait_module(client, PROCESSOR)
        policy = processor_access(client, PROCESSOR, True)
        payload = b"[2,3,5]"
        url = upload(client, payload)
        failed = wait_task(client, url, "failed")
        assert (gate / "crashed").is_file()
        assert failed["failure"] == "interrupted", failed["failure"]
        assert failed["attempts"] == 1
        host.wait(PROCESSOR, "Ready")
        current = wait_module(client, PROCESSOR, previous=policy["policy_revision"])
        assert current["granted_inputs"] and wait_task(client, url, "failed") == failed
        retry = {
            "request_id": str(uuid7()),
            "policy_revision": current["policy_revision"],
            "retry_processing_id": failed["id"],
            "raw_data_id": failed["raw_data_id"],
            "processor": PROCESSOR,
        }
        client.post(API + "/processing", json=retry).raise_for_status()
        deadline = time.monotonic() + 8
        while not (gate / "reading").is_file():
            if time.monotonic() > deadline:
                raise RuntimeError("处理器没有进入受控等待")
            time.sleep(0.03)
        pending = upload(client, payload)
        assert wait_task(client, pending, "queued")["attempts"] == 0
        processor_access(client, PROCESSOR, False)
        (gate / "release").touch()
        assert wait_task(client, pending, "cancelled")["attempts"] == 0
        finished = wait_task(client, url, "succeeded")
        assert finished["id"] == failed["id"] and finished["attempts"] == 2
        assert (gate / "extracted").is_file()
        assert (
            len(
                client.get(f"{API}/records", params={"processing_id": failed["id"]})
                .raise_for_status()
                .json()["items"]
            )
            == 2
        )
        assert (
            not client.get(upload(client, payload)).raise_for_status().json()["items"]
        )
        processor_access(client, PROCESSOR, True)
        fresh = wait_task(client, upload(client, payload), "succeeded")
        assert fresh["result_count"] == 2
        assert wait_task(client, url, "succeeded") == finished
        assert wait_task(client, pending, "cancelled")["attempts"] == 0
        print(
            "注入故障：处理器中途退出，恢复后未重放；已领取的重试在撤权后正常发布，排队任务取消。",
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
        account(client, "empty")
        directory = client.get(API + "/modules").raise_for_status().json()
        assert directory["modules"] == []
        assert directory["permission_definitions"]["data.egress"]["requires_scopes"]
        feed = upload(client, b"[1,2]")
        (record,) = client.get(API + "/records").raise_for_status().json()["items"]
        path = f"{API}/raw-data/{record['raw_data_id']}"
        assert client.get(feed).raise_for_status().json()["items"] == []
        assert client.get(path + "/file").raise_for_status().content == b"[1,2]"
        assert record["type"] == "base" and record["processing_id"] is None
        print("只安装 Core：空目录、注册登录、原件回读和唯一基础记录通过。", flush=True)


def scenario(binary: Path, root: Path, *, faults: bool) -> None:
    runtime = root / "runtime"
    cli = init_runtime(binary, runtime)

    def manage(*args: str) -> None:
        subprocess.run([*cli, *args], check=True, timeout=10, stdout=subprocess.DEVNULL)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    gate = root / "fault-gate"
    source = root / "sample"
    source.mkdir(mode=0o700)
    for file in ("package.toml", "main.py"):
        shutil.copy2(ROOT_DIR / "tests/fixtures/sample" / file, source / file)
    if faults:
        gate.mkdir()
        # 仅在临时测试包引入故障，审批指纹核对后不再修改。
        program = source / "main.py"
        code = program.read_text()
        assert code.count("    samples = json.loads(") == 1
        program.write_text(
            code.replace(
                "    samples = json.loads(",
                f"""    import os, time
    from pathlib import Path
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
    installed: list[str] = []
    try:
        install_core(cli, runtime)
        installed.append("eupho.core")
        instance = initialize(cli, port)
        if not faults:
            manage("enable", CORE)
            core_only(cli, port, instance)
            manage("disable", CORE)
        install(cli, source)
        installed.append("lab.sample")
        manage("grant", CORE, "provide", "eupho.task_context")
        manage("grant", PROCESSOR, "consume", "eupho.task_context")
        manage("grant", CORE, "consume", SERVICE)
        manage("enable", CORE)
        manage("enable", PROCESSOR)
        if faults:
            manage("grant", PROCESSOR, "provide", SERVICE)
            exercise_failure(cli, port, instance, gate)
        else:
            exercise(cli, port, instance)
    finally:
        for package in reversed(installed):
            manage("uninstall", package, "--cascade")


def verify(binary: Path, root: Path) -> None:
    for faults in (False, True):
        dest = root / ("fault" if faults else "normal")
        dest.mkdir()
        scenario(binary, dest, faults=faults)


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
    with TemporaryDirectory(prefix="eupho-tenon-", dir="/tmp") as tmp:
        verify(binary, Path(tmp))
