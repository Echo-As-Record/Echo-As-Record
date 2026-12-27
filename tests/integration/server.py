"""在无网络临时 PostgreSQL 上运行全套测试，再跨两个真实服务进程核对合成 WAV。"""

import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import time
import wave
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid7

import httpx2

from src.eupho_core.common import API_PREFIX
from src.eupho_core.modules.models import Object
from tests.support import new_test_database

ROOT_DIR = Path(__file__).resolve().parents[2]


def module(client: httpx2.Client, module_id: str) -> Object:
    entries = client.get(f"{API_PREFIX}/modules").raise_for_status().json()["modules"]
    return next(entry for entry in entries if entry["id"] == module_id)


def processor_access(client: httpx2.Client, processor: str, enabled: bool) -> Object:
    if enabled:
        entry = module(client, processor)
        assert entry["role"] == "processor"
        return (
            client.put(
                f"{API_PREFIX}/users/me/module-grants/{processor}",
                json={
                    "base_policy_revision": entry["policy_revision"],
                    "confirm_inputs": True,
                },
            )
            .raise_for_status()
            .json()
        )
    url = f"{API_PREFIX}/users/me/module-grants"
    grants = client.get(url).raise_for_status().json()["grants"]
    grant = next(g for g in grants if g["id"] == processor and g["role"] == "processor")
    client.delete(
        f"{url}/{processor}", params={"base_policy_revision": grant["policy_revision"]}
    ).raise_for_status()
    return {}


def docker(*args: str) -> str:
    return subprocess.check_output(["docker", *args], text=True, timeout=90).strip()


def wait_postgres(container: str) -> None:
    # 镜像初始化期间也会短暂启动一个临时 postgres。要等入口进程本身切到正式服务。
    probe = [
        "docker",
        "exec",
        container,
        "pg_isready",
        "-q",
        "-h",
        "/socket",
        "-U",
        "postgres",
    ]
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        processes = docker("top", container, "-eo", "pid,comm").splitlines()
        if (
            len(processes) > 1
            and processes[1].split()[-1] == "postgres"
            and subprocess.run(probe, check=False, timeout=5).returncode == 0
        ):
            return
        time.sleep(0.25)
    raise TimeoutError("临时 PostgreSQL 未就绪")


@contextmanager
def postgres(directory: Path) -> Generator[str]:
    # 父目录由 TemporaryDirectory 以 0700 创建；只共享下面的套接字目录，容器不发布端口。
    directory.mkdir()
    directory.chmod(0o777)
    container = docker(
        "run",
        "--rm",
        "-d",
        "--network",
        "none",
        "--label",
        "eupho.test=integration",
        "--mount",
        f"type=bind,src={directory},dst=/socket",
        "-e",
        "POSTGRES_HOST_AUTH_METHOD=trust",
        "postgres:17-alpine",
        "-c",
        "cluster_name=eupho_integration",
        "-c",
        "listen_addresses=",
        "-c",
        "unix_socket_directories=/var/run/postgresql,/socket",
    )
    try:
        wait_postgres(container)
        yield container
    finally:
        docker("stop", container)


@contextmanager
def service(config: Path, port: int, instance_id: str) -> Generator[httpx2.Client]:
    process = subprocess.Popen(
        [sys.executable, str(ROOT_DIR / "main.py"), "--config", str(config)]
    )
    try:
        with httpx2.Client(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=15
        ) as client:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError("服务进程启动失败")
                try:
                    info = client.get("/info").raise_for_status().json()
                except httpx2.ConnectError:
                    time.sleep(0.1)
                    continue
                if info["instance_id"] != instance_id or info["mode"] != "normal":
                    raise RuntimeError("实例或模式不匹配，拒绝继续")
                yield client
                return
            raise TimeoutError("HTTP 服务未就绪")
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise


def synthetic_audio() -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        audio.writeframes((b"\x00\x04" * 20 + b"\x00\xfc" * 20) * 400)
    return output.getvalue()


def restart_check(root: Path, dsn: str, container: str) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = root / "config.toml"
    config.write_text(
        f"[server]\nport = {port}\nlegacy_data_api = true\n[auth]\nregistration_enabled = true\n"
        f'[storage]\ndsn = {json.dumps(dsn)}\ndirectory = "files"\n',
        encoding="utf-8",
    )
    output = subprocess.check_output(
        [sys.executable, str(ROOT_DIR / "main.py"), "--config", str(config), "--init"],
        text=True,
    )
    instance = output.strip().split("：")[-1]
    processor = "lab.sample.main"
    prefix = API_PREFIX
    raw = f"{prefix}/raw-data"
    device_id = str(uuid7())
    recording_id = str(uuid7())
    path = f"{raw}/{recording_id}"
    audio = synthetic_audio()
    sha = hashlib.sha256(audio).hexdigest()
    metadata = {
        "id": recording_id,
        "type": "audio",
        "source_type": None,
        "source_id": None,
        "capture_device_id": device_id,
        "started_at": "2026-12-18T09:00:00+08:00",
        "ended_at": "2026-12-18T09:00:01+08:00",
        "timezone": "Asia/Shanghai",
        "file_name": "演练.wav",
        "media_type": "audio/wav",
        "format": None,
        "file_size_bytes": len(audio),
        "sha256": sha,
        "capture_note": "一秒合成方波，不含真实录音",
    }
    data = {"metadata": json.dumps(metadata, ensure_ascii=False)}
    files = {"file": ("sample.wav", audio, "audio/wav")}
    account = {"username": "demo", "password": "synthetic-only"}
    with service(config, port, instance) as client:
        old = "/api/dev0-1"
        assert client.get("/info").json()["api_versions"] == ["dev0-2", "dev0-1"]
        registered = client.post(f"{old}/auth/register", json=account)
        assert registered.status_code == 201
        login = (
            client.post(f"{old}/auth/login", json=account | {"device_id": device_id})
            .raise_for_status()
            .json()
        )
        assert login["user"] == registered.json()
        client.headers["Authorization"] = "Bearer " + login["access_token"]
        result = client.put(f"{old}/raw-data/{recording_id}", data=data, files=files)
        assert result.status_code == 201
        receipt = result.json()
        assert receipt == {
            "id": recording_id,
            "file_size_bytes": len(audio),
            "sha256": sha,
            "uploaded_at": receipt["uploaded_at"],
        }
        records = f"{prefix}/records"
        (base,) = (
            client.get(records, params={"raw_data_id": recording_id})
            .raise_for_status()
            .json()["items"]
        )
        assert base["raw_data_id"] == recording_id and base["type"] == "base"
        record_path = f"{records}/{base['id']}"
        edited = (
            client.patch(
                record_path,
                params={"base_revision": base["revision"]},
                json={"content": "一秒合成波形。"},
            )
            .raise_for_status()
            .json()
        )
        assert (
            edited["evidence"] == "user_stated"
            and edited["revision"] != base["revision"]
        )
        print(f"已保存合成 WAV：{len(audio)} bytes，SHA-256 {sha}", flush=True)

        # 未通过 Tenon 发现合法处理器，独立启动不得离线调度。
        assert client.get(f"{prefix}/modules").raise_for_status().json() == {
            "modules": []
        }
        assert client.get("/api/dev0-1/modules").status_code == 404
        fragment = b"[1,2]"
        source = metadata | {
            "id": str(uuid7()),
            "type": "sample",
            "format": None,
            "file_size_bytes": len(fragment),
            "sha256": hashlib.sha256(fragment).hexdigest(),
            "timezone": "UTC",
            "file_name": "synthetic.json",
            "capture_note": None,
            "media_type": "application/json",
        }
        sample_path = f"{raw}/{source['id']}"
        client.put(
            sample_path,
            data={"metadata": json.dumps(source)},
            files={"file": ("synthetic.json", fragment)},
        ).raise_for_status()
        status = f"{prefix}/processing?raw_data_id={source['id']}&processor={processor}&limit=1"
        queued = client.get(status).raise_for_status().json()["items"]
        assert queued == []

    # 关闭临时入口后，老上传与会话仍属于同一实例，新客户端重试不重复建档。
    config.write_text(
        config.read_text().replace("legacy_data_api = true", "legacy_data_api = false")
    )
    docker("restart", container)
    wait_postgres(container)
    with service(config, port, instance) as client:
        client.headers["Authorization"] = "Bearer " + login["access_token"]
        assert client.get("/info").json()["api_versions"] == ["dev0-2"]
        assert client.get(old + "/users/me").status_code == 404
        assert (
            client.get(f"{prefix}/users/me").raise_for_status().json()
            == registered.json()
        )
        listing = client.get(raw, params={"type": "audio"}).raise_for_status().json()
        detail = client.get(path).raise_for_status().json()
        assert listing == {"items": [detail], "next_cursor": None}
        assert detail == metadata | {
            "user_id": login["user"]["id"],
            "uploaded_at": receipt["uploaded_at"],
            "started_at": "2026-12-18T01:00:00.000000Z",
            "ended_at": "2026-12-18T01:00:01.000000Z",
        }
        downloaded = client.get(path + "/file").raise_for_status()
        assert downloaded.headers["Content-Type"] == "audio/wav"
        assert downloaded.content == audio
        retry = client.put(path, data=data, files=files)
        assert retry.status_code == 200 and retry.json() == receipt
        assert not client.get(f"{prefix}/modules").raise_for_status().json()["modules"]
        assert client.get(status).raise_for_status().json()["items"] == queued
        (original,) = (
            client.get(records, params={"raw_data_id": source["id"]})
            .raise_for_status()
            .json()["items"]
        )
        assert original["type"] == "base" and original["processing_id"] is None
        print("独立 HTTP 重启后：合成样本仅有基础记录，未创建离线任务。")
        assert client.get(record_path).raise_for_status().json() == edited
        assert client.get(
            records, params={"raw_data_id": recording_id}
        ).raise_for_status().json() == {
            "items": [edited],
            "next_cursor": None,
        }
        assert (
            client.delete(
                record_path, params={"base_revision": base["revision"]}
            ).status_code
            == 409
        )
        assert (
            client.delete(
                record_path, params={"base_revision": edited["revision"]}
            ).status_code
            == 204
        )
        assert client.put(path, data=data, files=files).status_code == 200
        assert (
            client.get(records, params={"raw_data_id": recording_id})
            .raise_for_status()
            .json()["items"]
            == []
        )
        assert client.get(path + "/file").raise_for_status().content == audio
        assert client.post(f"{prefix}/auth/logout").status_code == 204
        assert client.get(path + "/file").status_code == 401
        print(
            "重启 PostgreSQL 和 Eupho 后：实例、会话、元数据、原件逐字节、记录编辑和重试回执一致；拒绝旧修订，删除后不复活，退出后拒绝下载。"
        )


def main() -> None:
    if not __debug__:
        raise RuntimeError("运行验收时不可关闭断言")
    with TemporaryDirectory(prefix="eupho-it-", dir="/tmp") as tmp:
        root = Path(tmp)
        directory = root / "socket"
        with postgres(directory):
            subprocess.run(
                [sys.executable, "-m", "unittest", "-v"],
                cwd=ROOT_DIR,
                env={**os.environ, "EUPHO_TEST_SOCKET": str(directory)},
                check=True,
            )
        # 每条存储测试会创建独立库。重启验收只应受本用例的写入影响，
        # 不要把前面几十个库的检查点、恢复和 IO 负载一起计入就绪时限。
        restart_socket = root / "restart-socket"
        with postgres(restart_socket) as container:
            restart_check(root, new_test_database(restart_socket), container)


if __name__ == "__main__":
    main()
