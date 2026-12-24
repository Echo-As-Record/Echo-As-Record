"""G3 isolated Tenon tests. CLI always uses a labelled protocol fixture, never a real recognizer."""

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid7

import httpx2
from pydantic import SecretStr

from modules.speech.audio_layout import instant
from modules.speech.speech_contract import FIXTURE, MODEL, RESIDENT
from src.ear_core.config import StorageConfig
from src.ear_core.database import open_database
from src.ear_core.modules.installation import (
    register_processor,
    requirements,
    stage_processor,
)
from src.ear_core.processing.registry import executable_registrations
from src.tenon_rpc import Frame
from tests.integration.app import account
from tests.integration.audio import tone
from tests.integration.server import module, postgres, processor_access
from tests.integration.tenon import API, CORE, running, wait_task
from tests.support import new_test_database
from tests.test_raw_api import capture
from tools.tenon_packages import build

MODULE = "demo.speech.main"
ORIGIN = datetime(2026, 12, 23, 23, 59, 45, 123456, tzinfo=UTC)


def send(
    c: httpx2.Client,
    body: bytes,
    media: str,
    span_us: int | None,
) -> str:
    meta = capture(body) | {
        "type": "audio",
        "media_type": media,
        "source_type": "phone",
        "source_id": str(uuid7()),
        "timezone": None,
        "started_at": instant(ORIGIN),
        "ended_at": None
        if span_us is None
        else instant(ORIGIN + timedelta(microseconds=span_us)),
        "file_name": "sample.m4a" if media == "audio/mp4" else "sample.wav",
        "capture_note": None,
    }
    path = f"{API}/raw-data/{meta['id']}"
    for expected in (201, 200):
        r = c.put(
            path, data={"metadata": json.dumps(meta)}, files={"file": ("sample", body)}
        )
        assert r.status_code == expected and r.json()["sha256"] == meta["sha256"]
    return path + "/processing/" + MODULE


def records(c: httpx2.Client, task: Frame) -> list[Frame]:
    return (
        c.get(API + "/records", params={"processing_id": task["id"]})
        .raise_for_status()
        .json()["items"]
    )


def test_peer(folder: Path, *, resident: bool = False) -> Path:
    peer = folder / "synthetic-only"
    peer.write_text(
        f"""#!{sys.executable} -IS
import json,os,sys,time
from pathlib import Path
base=Path({str(folder)!r})
def event(kind):
    with (base/'events').open('a') as log:print(kind,os.getpid(),file=log)
resident={resident!r}
event('boot')
if (base/'bad-start').exists():sys.exit(2)
print(json.dumps(dict(ready=True,model={FIXTURE!r},protocol={RESIDENT!r} if resident else None)),flush=True)
for line in sys.stdin.buffer:
    msg=json.loads(line)
    if 'finish' in msg:
        assert resident and set(msg)==set(('finish','count','seal'))
        event('release')
        print(json.dumps(dict(released=msg['finish'],seal='bad' if (base/'bad-ack').exists() else msg['seal'])),flush=True)
        continue
    assert set(msg)==(set(('batch','index','frames')) if resident else set(('index','frames')))
    i=msg['index'];n=msg['frames']
    if len(sys.stdin.buffer.read(n*2))!=n*2:raise ValueError
    event('window')
    if (base/'slow').exists():time.sleep(32)
    if (base/'pause').exists() and not (base/'resume').exists():
        (base/'pid').write_text(str(os.getpid()))
        time.sleep(90)
    partial=i==1 and (base/'partial').exists()
    result=dict(index=i,status='partial' if partial else 'complete',segments=[] if partial else [dict(first_frame=1600,after_frame=n-1600,speaker='S01',text='合成协议测试，不是语音识别结果。')])
    if resident:result['batch']='old' if (base/'stale').exists() else msg['batch']
    print(json.dumps(result),flush=True)
""",
        encoding="utf-8",
    )
    peer.chmod(0o700)
    return peer


def terminal(client: httpx2.Client, path: str, budget: float) -> Frame:
    end = time.monotonic() + budget
    while time.monotonic() < end:
        item = client.get(path).raise_for_status().json()["latest"]
        if item["status"] not in ("queued", "running"):
            return item
        time.sleep(0.25)
    raise TimeoutError("speech task deadline")


def exercise(
    binary: Path,
    bin_dir: Path,
    folder: Path,
    dsn: str,
    peer: Path,
    payload: bytes,
    *,
    fixture: bool,
    resident: bool = False,
    cross_lease: bool = False,
) -> list[Frame]:
    rt = folder / "runtime"
    packages = folder / "packages"
    build(packages)
    # 只复制模块源码到独立目录。构建与私有配置检查均不从 Core 目录启动。
    isolated = folder / "author"
    shutil.copytree(
        Path(__file__).resolve().parents[2] / "modules/speech",
        isolated,
        ignore=shutil.ignore_patterns(".venv", "__pycache__", ".ruff_cache"),
    )
    tool = [sys.executable, "-EBs", "build_package.py"]
    source = folder / "source"
    args = [*tool, "build", str(source), str(bin_dir), str(peer)]
    if fixture:
        args.append("--fixture")
    if resident:
        args.append("--resident")
    digest = subprocess.check_output(args, cwd=isolated, text=True, timeout=30).strip()
    stage_processor(source, packages / "speech")
    approved = subprocess.check_output(
        [*tool, "check", str(packages / "speech"), "--staged"],
        cwd=isolated,
        text=True,
        timeout=30,
    ).strip()
    assert digest == approved and len(approved) == 64
    cli = [str(binary), "--root", str(rt)]

    def manage(*args: str) -> None:
        subprocess.run([*cli, *args], check=True, timeout=15, stdout=subprocess.DEVNULL)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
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
            ("speech", "demo.speech"),
        ]:
            manage("install", str(packages / name), "--approve")
            installed.append(pkg)
        register_processor(db, packages / "speech", expected_fingerprint=approved)
        (rt / "config" / f"{CORE}.toml").write_text(
            "config_path=" + json.dumps(str(cfg)) + "\n"
        )
        (processor,) = (
            r.processor
            for r in executable_registrations(db)
            if r.processor.id == MODULE
        )
        assert (
            processor.version,
            processor.service,
            processor.spec.version,
            processor.spec.task_protocol,
        ) == ("0.3.0", "demo.speech", "2.0", "1.0")
        supplement = folder / "requires.toml"
        supplement.write_text(requirements(db))
        manage("set-requires", CORE, str(supplement))
        for provider, consumer, service in [
            (MODULE, CORE, processor.service),
            (CORE, MODULE, "ear.task_context"),
        ]:
            manage("grant", provider, "provide", service)
            manage("grant", consumer, "consume", service)
        for mod in (CORE, MODULE):
            manage("enable", mod)
        url = f"http://127.0.0.1:{port}"
        with (
            httpx2.Client(base_url=url, trust_env=False, timeout=20) as c,
            httpx2.Client(base_url=url, trust_env=False, timeout=10) as beta,
        ):
            with running(cli) as host:
                for mod in (CORE, MODULE):
                    host.wait(mod, "Ready")
                account(c, "alpha")
                account(beta, "beta")
                before = send(c, tone(16000), "audio/wav", 1000000)
                assert not module(c, MODULE)["enabled"]
                processor_access(c, MODULE, True)
                assert c.get(before).json() == {"latest": None}
                assert not module(beta, MODULE)["enabled"]
                media = "audio/wav" if fixture else "audio/mp4"
                if cross_lease:
                    assert fixture and not resident
                    (folder / "slow").touch()
                started = time.monotonic()
                speech = send(c, payload, media, 38000000)
                result = terminal(c, speech, 200)
                if cross_lease:
                    assert time.monotonic() - started > 60
                    remove_marker(folder, "slow")
                assert result["status"] == "succeeded" and result["attempts"] == 1, (
                    result["failure"]
                )
                if cross_lease:
                    print(
                        "两窗识别跨过 60 秒初始租期，续租后单次领取成功。", flush=True
                    )
                rows = records(c, result)
                assert len(rows) == result["result_count"] and {
                    x["data"]["window"] for x in rows
                } == {0, 1}
                assert all(
                    x["evidence"] == "inferred"
                    and x["type"] == "speech"
                    and x["producer"] == MODULE
                    and x["data"]["model"] == (FIXTURE if fixture else MODEL)
                    and x["raw_data_id"] == result["raw_data_id"]
                    for x in rows
                )
                assert not records(beta, result) and beta.get(speech).status_code == 404
                print(
                    "两个窗口、同一批次、独立授权与跨账号隔离通过：",
                    len(rows),
                    "条。",
                    flush=True,
                )
                if fixture:
                    if resident:
                        reuse_fixture(folder, c, beta)
                    retry_fixture(folder, c, payload)
                    silent = tone(16000)[:44] + bytes(32000)
                    blank = wait_task(
                        c,
                        send(c, silent, "audio/wav", 1000000),
                        "succeeded",
                    )
                    assert blank["result_count"] == 0 and records(c, blank) == []
                    long = send(c, tone(61 * 16000), "audio/wav", 61000000)
                    refused = wait_task(c, long, "failed")
                    assert refused["failure"] == "input-too-large" and not records(
                        c, refused
                    )
                    for body, span in (
                        (silent[:-1], 1000000),
                        (silent, 2000000),
                        (silent, None),
                    ):
                        invalid = send(c, body, "audio/wav", span)
                        failed = wait_task(c, invalid, "failed")
                        assert failed["failure"] == "invalid-input" and not records(
                            c, failed
                        )
                    print(
                        "全零 PCM 不产生文字；超出短录音限额时拒绝整批，不截取前缀。",
                        flush=True,
                    )
                    warm_pid = None
                    if resident:
                        active = send(c, tone(32000), "audio/wav", 2000000)
                        wait_task(c, active, "succeeded")
                        warm_pid = boots(folder)[-1]
                    (folder / "pause").touch()
                    stalled = send(c, tone(32000), "audio/wav", 2000000)
                    end = time.monotonic() + 10
                    pid = folder / "pid"
                    while not pid.is_file() or not pid.stat().st_size:
                        if time.monotonic() > end:
                            raise TimeoutError("fixture worker")
                        time.sleep(0.05)
                    child = Path("/proc") / pid.read_text()
                    assert child.exists()
                    if resident:
                        assert child.name == boots(folder)[-1] == warm_pid
                    processor_access(c, MODULE, False)
                    cancelled = wait_task(c, stalled, "cancelled")
                    end = time.monotonic() + 8
                    while child.exists():
                        if time.monotonic() > end:
                            raise TimeoutError("unreaped peer")
                        time.sleep(0.05)
                    assert not records(c, cancelled)
                    print("停用取消识别，子进程已回收，无部分记录。", flush=True)
                    if resident:
                        (folder / "resume").touch()
                        processor_access(c, MODULE, True)
                        final = send(c, tone(32000), "audio/wav", 2000000)
                        wait_task(c, final, "succeeded")
                        assert boots(folder)[-1] != warm_pid
                        assert (Path("/proc") / boots(folder)[-1]).exists()
            if resident and fixture:
                assert not (Path("/proc") / boots(folder)[-1]).exists()
            with running(cli) as host:
                host.wait(MODULE, "Ready")
                assert (
                    wait_task(c, speech, "succeeded") == result
                    and records(c, result) == rows
                )
                print("完整宿主重启，原会话、状态和记录逐项一致。", flush=True)
                return sorted(rows, key=lambda x: x["started_at"])
    finally:
        for pkg in reversed(installed):
            manage("uninstall", pkg, "--cascade")


def boots(folder: Path) -> list[str]:
    return [
        line.split()[1]
        for line in (folder / "events").read_text().splitlines()
        if line.startswith("boot ")
    ]


def reuse_fixture(folder: Path, c: httpx2.Client, beta: httpx2.Client) -> None:
    def submit(client: httpx2.Client) -> str:
        path = send(client, tone(32000), "audio/wav", 2000000)
        item = wait_task(client, path, "succeeded")
        assert item["result_count"] == 1 and item["attempts"] == 1
        assert not records(beta if client is c else c, item)
        return boots(folder)[-1]

    (first,) = boots(folder)
    assert submit(c) == first and len(boots(folder)) == 1
    processor_access(c, MODULE, False)
    processor_access(c, MODULE, True)
    second = submit(c)
    assert second != first and not (Path("/proc") / first).exists()
    processor_access(beta, MODULE, True)
    third = submit(beta)
    assert third != second and not (Path("/proc") / second).exists()
    assert submit(beta) == third and len(boots(folder)) == 3
    assert submit(c) != third and not (Path("/proc") / third).exists()
    assert len(boots(folder)) == 4
    print(
        "常驻替身：6 批 4 次启动；同授权内复用，停启与换账号先回收旧进程。", flush=True
    )


def remove_marker(folder: Path, name: str) -> None:
    marker = folder / name
    assert (
        name in ("partial", "slow")
        and marker.resolve() == folder / name
        and folder.parent == Path("/var/tmp")
        and folder.name.startswith("ear-g3-")
        and marker.stat().st_size == 0
    )
    marker.unlink()


def retry_fixture(folder: Path, c: httpx2.Client, payload: bytes) -> None:
    marker = folder / "partial"
    marker.touch()
    path = send(c, payload, "audio/wav", 38000000)
    failed = wait_task(c, path, "failed")
    assert failed["result_count"] is None and not records(c, failed)
    remove_marker(folder, "partial")
    req = {
        "request_id": str(uuid7()),
        "policy_revision": module(c, MODULE)["policy_revision"],
        "retry_processing_id": failed["id"],
    }
    c.post(path, json=req).raise_for_status()
    done = wait_task(c, path, "succeeded")
    assert (
        done["id"] == failed["id"]
        and done["attempts"] == 2
        and len(records(c, done)) == 2
    )
    assert c.post(path, json=req).raise_for_status().json() == done
    original = records(c, done)[0]
    url = f"{API}/records/{original['id']}"
    revision = {"base_revision": original["revision"]}
    correction = {"data": original["data"] | {"text": "用户修订的合成样例。"}}
    updated = c.patch(url, params=revision, json=correction).raise_for_status().json()
    assert (
        updated["content"] == correction["data"]["text"]
        and updated["evidence"] == "user_stated"
    )
    assert updated["producer"] == MODULE and updated["processing_id"] == done["id"]
    assert c.patch(url, params=revision, json=correction).status_code == 409
    print(
        "第二窗失败无部分记录；显式重试、去重、用户修订与旧修订冲突通过。", flush=True
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="G3 协议测试：合成数据和明确标记的测试替身，不连接模型"
    )
    parser.add_argument("--tenon", required=True, type=Path)
    parser.add_argument("--decoder-bin", required=True, type=Path)
    parser.add_argument("--quick", action="store_true", help="跳过 64 秒的跨租期实验")
    args = parser.parse_args()
    if not __debug__ or os.getuid() == 0:
        parser.error("需要非 root 账号，不能关闭断言")
    for resident in (False, True):
        print("resident-v1" if resident else "one-shot", flush=True)
        with TemporaryDirectory(prefix="ear-g3-", dir="/var/tmp") as temp:
            root = Path(temp)
            socket_dir = root / "socket"
            with postgres(socket_dir):
                exercise(
                    args.tenon.resolve(strict=True),
                    args.decoder_bin.resolve(strict=True),
                    root,
                    new_test_database(socket_dir),
                    test_peer(root, resident=resident),
                    tone(38 * 16000),
                    fixture=True,
                    resident=resident,
                    cross_lease=not resident and not args.quick,
                )
