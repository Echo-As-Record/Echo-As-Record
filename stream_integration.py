"""只在本机临时 PostgreSQL、Tenon 和合成字节上验证 G1；不接受用户账号、文件或实例。"""

import argparse
import json
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid7

import httpx2
from pydantic import SecretStr

from app_deploy import register_audio
from app_integration import MODULES, access, account
from config import StorageConfig
from database import Database, open_database
from integration import postgres, synthetic_audio
from processing import AUDIO
from processing_stream import WINDOW
from processing_worker import claim_next, run_once
from tenon_integration import API, CORE, POLICY, PROCESSOR, running, upload, wait_task
from tenon_packages import ROOT, build, build_audio
from tenon_rpc import Frame
from test_processing import conversation
from test_raw_api import capture
from test_support import new_test_database

AUDIO_POLICY = f"{API}/processors/{AUDIO.id}/access"


def audio(
    client: httpx2.Client, body: bytes, *, wav: bool = False, raw_id: str | None = None
) -> str:
    meta = capture(body) | {
        "type": "audio",
        "source_type": "phone",
        "source_id": str(uuid7()),
        "timezone": None,
        "file_name": "sample.wav" if wav else "sample.m4a",
        "media_type": "audio/wav" if wav else "audio/mp4",
        "capture_note": None,
    }
    if raw_id:
        meta["id"] = raw_id
    path = f"{API}/raw-data/{meta['id']}"
    for status in (201, 200):
        r = client.put(
            path, data={"metadata": json.dumps(meta)}, files={"file": ("sample", body)}
        )
        assert r.status_code == status and r.json()["sha256"] == meta["sha256"], (
            r.status_code
        )
    return path + "/processing/" + AUDIO.id


def entry(c: httpx2.Client) -> Frame:
    return next(
        m
        for m in c.get(MODULES).raise_for_status().json()["modules"]
        if m["id"] == AUDIO.id
    )


def records(c: httpx2.Client, task: Frame) -> list[Frame]:
    return (
        c.get(API + "/records", params={"processing_id": task["id"]})
        .raise_for_status()
        .json()["items"]
    )


def instrument(dest: Path, gate: Path) -> None:
    # 只在交付前复制出的测试包中注入故障；正式模块没有闸门或路径参数。
    root = gate.parent / "fixture"
    (root / "tenon/audio").mkdir(parents=True)
    shutil.copyfile(
        ROOT / "tenon/audio/package.toml", root / "tenon/audio/package.toml"
    )
    shutil.copyfile(ROOT / "tenon_rpc.py", root / "tenon_rpc.py")
    original = (ROOT / "tenon_audio.py").read_text(encoding="utf-8")
    marker = 'if __name__ == "__main__":'
    assert original.count(marker) == 1
    code = f"""import os
_real_read = read_window
_gate = Path({str(gate)!r})
async def read_window(w,n):
    data = await _real_read(w,n)
    if (_gate/'crash').exists():
        (_gate/'crashed').touch()
        os._exit(9)
    if (_gate/'slow').exists():
        (_gate/'reading').touch()
        await asyncio.sleep(22)
    if (_gate/'hold').exists():
        (_gate/'blocked').touch()
        async with asyncio.timeout(15):
            while not (_gate/'release').exists(): await asyncio.sleep(.05)
    return data
"""
    (root / "tenon_audio.py").write_text(
        original.replace(marker, code + "\n" + marker), encoding="utf-8"
    )
    with patch("tenon_packages.ROOT", root):
        build_audio(dest)


def wait(path: Path) -> None:
    end = time.monotonic() + 10
    while not path.exists():
        if time.monotonic() > end:
            raise TimeoutError(path.name)
        time.sleep(0.05)


def reset(gate: Path, *names: str) -> None:
    assert (
        gate.resolve() == gate
        and gate.name == "gate"
        and gate.parent.parent.parent == Path("/var/tmp")
    )
    for name in names:
        p = gate / name
        assert (
            p.resolve() == p
            and p.is_file()
            and p.stat().st_size == 0
            and p.parent == gate
        )
        p.unlink()


def exercise(
    binary: Path, folder: Path, dsn: str, *, faults: bool, quick: bool
) -> None:
    rt = folder / "runtime"
    packages = folder / "packages"
    gate = folder / "gate"
    gate.mkdir()
    build(packages)
    if faults:
        instrument(packages / "audio", gate)
    else:
        build_audio(packages / "audio")
    cli = [str(binary), "--root", str(rt)]

    def manage(*args: str):
        subprocess.run([*cli, *args], check=True, timeout=15, stdout=subprocess.DEVNULL)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    cfg = folder / "lab.toml"
    cfg.write_text(
        f'[server]\nport={port}\n[auth]\nregistration_enabled=true\n[storage]\ndsn={json.dumps(dsn)}\ndirectory="files"\n'
    )
    db = open_database(
        StorageConfig(dsn=SecretStr(dsn), directory="files"), folder, initialize=True
    )
    installed: list[str] = []
    try:
        for name, pkg in [
            ("core", "ear.core"),
            ("conversation", "demo.conversation"),
            ("audio", "demo.audio"),
        ]:
            manage("install", str(packages / name), "--approve")
            installed.append(pkg)
        register_audio(db, packages / "audio")
        (rt / "config" / f"{CORE}.toml").write_text(
            f"config_path={json.dumps(str(cfg))}\n"
        )
        for provider, consumer, service in (
            (CORE, PROCESSOR, "ear.processing"),
            (PROCESSOR, CORE, "demo.processor"),
            (CORE, AUDIO.id, "ear.streams"),
            (AUDIO.id, CORE, AUDIO.service),
        ):
            if service != AUDIO.service:
                manage("grant", provider, "provide", service)
            manage("grant", consumer, "consume", service)
        for mod in (CORE, PROCESSOR, AUDIO.id):
            manage("enable", mod)
        url = f"http://127.0.0.1:{port}"
        with (
            httpx2.Client(base_url=url, trust_env=False, timeout=25) as c,
            httpx2.Client(base_url=url, trust_env=False, timeout=12) as beta,
        ):
            with running(cli) as host:
                for mod in (CORE, PROCESSOR, AUDIO.id):
                    host.wait(mod, "Ready")
                assert c.get("/info").json()["instance_id"] == str(db.instance_id)
                account(c, "alpha")
                account(beta, "beta")
                assert (
                    not entry(c)["enabled"]
                    and entry(c)["availability"] == "unavailable"
                )
                old = audio(c, synthetic_audio(), wav=True)
                access(c, entry(c), True, [])
                assert (
                    c.get(AUDIO_POLICY).json()["enabled"]
                    and not beta.get(AUDIO_POLICY).json()["enabled"]
                )
                assert c.get(old).json() == {"latest": None}
                damaged = None
                if not faults:
                    # 没有任何绑定可领取音频；模拟上次进程遗留的过期领取，不依赖下一次轮询领件。
                    orphan = audio(c, b"orphan")
                    stale = claim_next(db, AUDIO.id)
                    assert stale and str(stale.task.raw_data_id) in orphan
                    with db.connect() as conn:
                        conn.execute(
                            "UPDATE processing_tasks SET lease_until=clock_timestamp()-interval '1 second' WHERE claim_id=%s",
                            (stale.claim_id,),
                        )
                    failed = wait_task(c, orphan, "failed")
                    assert (
                        failed["failure"] == "interrupted"
                        and failed["attempts"] == 1
                        and not records(c, failed)
                    )
                    # 仅破坏独立夹具自己的合成文件，长度不变，校验在发起握手前失败。
                    damaged = audio(c, b"abc")
                    item = (
                        c.get(damaged.split("/processing/")[0])
                        .raise_for_status()
                        .json()
                    )
                    sample = db.directory / f"{item['user_id']}-{item['id']}"
                    assert (
                        sample.resolve().parent == folder / "files"
                        and sample.read_bytes() == b"abc"
                    )
                    sample.write_bytes(b"def")
                waiting = audio(c, synthetic_audio(), wav=True)
                queued = wait_task(c, waiting, "queued")
                assert queued["attempts"] == 0 and not run_once(db)
                host.command(f"grant {AUDIO.id} provide {AUDIO.service}")
                task = wait_task(c, waiting, "succeeded")
                assert task["result_count"] == 1 and task["attempts"] == 1
                assert entry(c)["availability"] == "available"
                if not faults:
                    assert damaged
                    broken = wait_task(c, damaged, "failed")
                    assert broken["failure"] == "source-unavailable" and not records(
                        c, broken
                    )
                    print(
                        "无绑定且没有新任务时过期领取已回收；相同长度的损坏原件被拒绝。",
                        flush=True,
                    )
                    check_normal(c, beta, db)
                else:
                    c.put(
                        POLICY, json={"enabled": True, "policy_revision": None}
                    ).raise_for_status()
                    if not quick:
                        check_long(c, gate, db)
                    check_faults(c, gate, host.command, host.wait)
                saved = records(c, task)
            with running(cli) as host:
                for mod in (CORE, PROCESSOR, AUDIO.id):
                    host.wait(mod, "Ready")
                assert (
                    wait_task(c, waiting, "succeeded") == task
                    and records(c, task) == saved
                )
                assert not beta.get(AUDIO_POLICY).json()["enabled"]
                print("宿主重启后，原令牌、任务与已提交记录一致。", flush=True)
    finally:
        for pkg in reversed(installed):
            manage("uninstall", pkg, "--cascade")


def check_normal(c: httpx2.Client, beta: httpx2.Client, db: Database) -> None:
    for n in (0, 1, WINDOW - 1, WINDOW, WINDOW + 1, 14_400_013):
        # 仅复用手机元数据形状；不是实际 M4A，不声称已验证解码。
        payload = (bytes(range(251)) * (n // 251 + 1))[:n]
        url = audio(c, payload)
        if n == 0:
            assert wait_task(c, url, "failed")["failure"] == "invalid-input"
            continue
        task = wait_task(c, url, "succeeded")
        (row,) = records(c, task)
        assert (
            row["type"] == "audio_integrity"
            and row["evidence"] == "computed"
            and row["producer"] == AUDIO.id
        )
        assert (
            row["raw_data_id"] == task["raw_data_id"]
            and row["timezone"] is None
            and str(n) in row["content"]
        )
        assert not records(beta, task) and beta.get(url).status_code == 404
        assert (
            c.get(url.split("/processing/")[0] + "/file").raise_for_status().content
            == payload
        )
        if n == WINDOW + 1:
            same = audio(beta, b"other", raw_id=row["raw_data_id"])
            assert beta.get(same).json() == {"latest": None}
    with db.connect() as conn:
        assert not conn.execute(
            "select 1 from processing_tasks where status in ('queued','running') limit 1"
        ).fetchone()
    print(
        "合成 WAV 和手机声明：空输入、单字节、窗口边界 ±1、14,400,013 字节、同 ID 跨账号、重传通过。",
        flush=True,
    )


def check_long(c: httpx2.Client, gate: Path, db: Database) -> None:
    (gate / "slow").touch()
    start = time.monotonic()
    path = audio(c, b"x" * (2 * WINDOW + 13))
    wait(gate / "reading")
    active = wait_task(c, path, "running")

    def expiry() -> datetime | None:
        with db.connect() as conn:
            row = conn.execute(
                "SELECT lease_until FROM processing_tasks WHERE id=%s", (active["id"],)
            ).fetchone()
            assert row is not None
            return row["lease_until"]

    initial = expiry()
    assert initial is not None
    task: Frame = active
    observed = False
    short = upload(c, conversation("user", "assistant"))
    assert (
        wait_task(c, short, "succeeded")["result_count"] == 2
        and wait_task(c, path, "running")["attempts"] == 1
    )
    print("长任务未结束时，独立对话任务已成功提交两条记录。", flush=True)
    deadline = start + 90
    while time.monotonic() < deadline:
        task = c.get(path).raise_for_status().json()["latest"]
        if task["status"] != "running":
            break
        if time.monotonic() - start > 50 and not observed:
            renewed = expiry()
            if renewed is not None:
                assert renewed > initial
                observed = True
        time.sleep(0.5)
    elapsed = time.monotonic() - start
    assert (
        observed
        and elapsed > 60
        and task["status"] == "succeeded"
        and task["attempts"] == 1
        and len(records(c, task)) == 1
    ), task["status"]
    reset(gate, "slow", "reading")
    print(
        f"真实跨租期任务 {elapsed:.1f} 秒，续租有效，领取一次、提交一次。", flush=True
    )


def check_faults(
    c: httpx2.Client,
    gate: Path,
    command: Callable[[str], list[str]],
    ready: Callable[[str, str], str],
) -> None:
    for kind in ("account", "binding", "crash"):
        crash = kind == "crash"
        flag = "crash" if crash else "hold"
        marker = "crashed" if crash else "blocked"
        (gate / flag).touch()
        path = audio(c, b"z" * (WINDOW + 3))
        wait(gate / marker)
        if kind == "account":
            access(c, entry(c), False, [])
            access(c, entry(c), True, [])
            task = wait_task(c, path, "cancelled")
        else:
            if not crash:
                command(f"revoke {CORE} consume {AUDIO.service}")
            task = wait_task(c, path, "failed")
        reset(gate, flag, marker)
        if not crash:
            (gate / "release").touch()
        if kind == "binding":
            command(f"grant {CORE} consume {AUDIO.service}")
        ready(AUDIO.id, "Ready")
        assert not records(c, task) and task["attempts"] == 1
        if crash:
            key = {
                "request_id": str(uuid7()),
                "policy_revision": c.get(AUDIO_POLICY).json()["policy_revision"],
                "retry_processing_id": task["id"],
            }
            c.post(path, json=key).raise_for_status()
            recovered = wait_task(c, path, "succeeded")
            assert (
                recovered["id"] == task["id"]
                and recovered["attempts"] == 2
                and len(records(c, recovered)) == 1
            )
            assert c.post(path, json=key).raise_for_status().json() == recovered
        else:
            assert wait_task(c, audio(c, b"next"), "succeeded")["attempts"] == 1
            assert not records(c, task)
            reset(gate, "release")
    print(
        "首窗后账号撤权再启用、绑定撤权再授予、进程崩溃均无迟到结果；显式重试与回执重放通过。",
        flush=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="真实宿主与合成数据 G1 回归，不读外部数据"
    )
    parser.add_argument("--tenon", type=Path, required=True)
    parser.add_argument("--quick", action="store_true", help="跳过 66 秒的跨租期实验")
    args = parser.parse_args()
    binary = args.tenon.resolve(strict=True)
    if not __debug__ or not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error("请启用断言并指定可信宿主")
    with TemporaryDirectory(prefix="ear-g1-", dir="/var/tmp") as tmp:
        root = Path(tmp)
        sock = root / "pg"
        with postgres(sock):
            for faults in (False, True):
                folder = root / ("normal" if not faults else "faults")
                folder.mkdir()
                exercise(
                    binary,
                    folder,
                    new_test_database(sock),
                    faults=faults,
                    quick=args.quick,
                )
