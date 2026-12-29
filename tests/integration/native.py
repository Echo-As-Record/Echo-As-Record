"""只在新建的 Tenon 根验收 Core 拥有的数据库、原件与生命周期。"""

import argparse
import hashlib
import io
import json
import os
import select
import signal
import socket
import subprocess
import time
import wave
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid7

import httpx2

from src.eupho_core.common import API_PREFIX, SERVER_VERSION
from tests.integration.source import CORE, init_runtime, install_core
from tests.integration.tenon import Console, initialize, running


@contextmanager
def service(cli: list[str], port: int, instance_id: str) -> Generator[httpx2.Client]:
    with (
        running(cli) as host,
        httpx2.Client(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=15
        ) as client,
    ):
        host.wait(CORE, "Ready", timeout=30)
        info = client.get("/info").raise_for_status().json()
        assert info["instance_id"] == instance_id and info["mode"] == "normal"
        assert info["server_version"] == SERVER_VERSION
        yield client


def synthetic_audio() -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        audio.writeframes((b"\x00\x04" * 20 + b"\x00\xfc" * 20) * 400)
    return output.getvalue()


def _parent(pid: int) -> int:
    return int(Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[1])


def crash(host: Console, root: Path, *, database: bool) -> None:
    """只向本次新建、已核对父子关系与集群路径的进程发信号。"""
    cluster = root / "data" / CORE / "postgres"
    marker = cluster / "postmaster.pid"
    fields = marker.read_text().splitlines()
    assert Path(fields[1]).samefile(cluster)
    pg = int(fields[0])
    core = _parent(pg)
    with ExitStack() as stack:
        wait = select.poll()
        children = Path(f"/proc/{pg}/task/{pg}/children").read_text().split()
        assert children
        watches: dict[int, int] = {}
        for pid in [core, pg, *map(int, children)]:
            try:
                fd = os.pidfd_open(pid)
            except ProcessLookupError:
                if pid not in (core, pg):
                    continue
                raise
            stack.callback(os.close, fd)
            watches[pid] = fd
            wait.register(fd, select.POLLIN)
        assert _parent(core) == host.process.pid and _parent(pg) == core
        assert os.getpgid(pg) == core and marker.read_text().splitlines()[0] == str(pg)
        signal.pidfd_send_signal(watches[pg if database else core], signal.SIGKILL)
        pending = set(watches.values())
        deadline = time.monotonic() + 15
        while pending and time.monotonic() < deadline:
            for fd, _ in wait.poll(500):
                pending.remove(fd)
                wait.unregister(fd)
        assert not pending, "上代 Core、数据库或数据库工作进程仍存活"
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if marker.is_file():
            current = marker.read_text().splitlines()
            if current and current[0] != str(pg):
                host.wait(CORE, "Ready", timeout=20)
                print(
                    "数据库" if database else "Core",
                    "异常退出：上代均已停止，宿主恢复 Ready。",
                )
                return
        time.sleep(0.1)
    raise TimeoutError("宿主未恢复数据库")


def restart_check(root: Path, binary: Path) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    cli = init_runtime(binary, root)
    install_core(cli, root)
    instance = initialize(cli, port, legacy=True)
    config = root / "config" / f"{CORE}.toml"
    subprocess.run([*cli, "enable", CORE], check=True, timeout=10)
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
    with service(cli, port, instance) as client:
        old = "/api/dev0-1"
        assert client.get("/info").json()["api_versions"] == [
            "dev0-3",
            "dev0-2",
            "dev0-1",
        ]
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

        # 未通过 Tenon 发现合法处理器，不得离线调度。
        directory = client.get(f"{prefix}/modules").raise_for_status().json()
        assert directory["modules"] == []
        assert (
            directory["permission_definitions"]["records.delete"]["risk"]
            == "destructive"
        )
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

    for database in (True, False):
        with running(cli) as host:
            host.wait(CORE, "Ready", timeout=30)
            crash(host, root, database=database)
            with httpx2.Client(
                base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=8
            ) as probe:
                assert (
                    probe.get("/info").raise_for_status().json()["instance_id"]
                    == instance
                )
                probe.headers["Authorization"] = "Bearer " + login["access_token"]
                assert probe.get(path + "/file").raise_for_status().content == audio
    # 关闭临时入口后，老上传与会话仍属于同一实例，新客户端重试不重复建档。
    config.write_text(
        config.read_text().replace("legacy_data_api = true", "legacy_data_api = false")
    )
    assert not (root / "data" / CORE / "postgres/postmaster.pid").exists()
    subprocess.run(
        [*cli, "uninstall", "eupho.core", "--cascade"], check=True, timeout=15
    )
    assert (root / "data" / CORE / "originals/.eupho-instance").read_text() == instance
    assert config.is_file()
    # 在本次短命运行根内移开可重建缓存，不移动任何持久化数据。
    cache = root / "cache" / CORE
    retired = root / "retired-cache"
    assert (
        root.resolve() == root
        and root.parent == Path("/tmp")
        and root.name.startswith("eupho-native-")
    )
    assert cache.resolve() == cache and not retired.exists(follow_symlinks=False)
    if cache.is_dir():
        cache.rename(retired)
    install_core(cli, root)
    subprocess.run([*cli, "enable", CORE], check=True, timeout=15)
    with service(cli, port, instance) as client:
        client.headers["Authorization"] = "Bearer " + login["access_token"]
        assert client.get("/info").json()["api_versions"] == ["dev0-3"]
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
        print("Tenon 与 Core 重启后：合成样本仅有基础记录，未创建离线任务。")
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

    subprocess.run(
        [*cli, "uninstall", "eupho.core", "--cascade"], check=True, timeout=15
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenon", required=True, type=Path)
    binary = parser.parse_args().tenon.resolve(strict=True)
    if not __debug__ or os.geteuid() == 0:
        parser.error("使用非 root 账号，且不能关闭断言")
    with TemporaryDirectory(prefix="eupho-native-", dir="/tmp") as folder:
        restart_check(Path(folder), binary)
