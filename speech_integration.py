"""G3 isolated Tenon tests. CLI always uses a labelled protocol fixture, never a real recognizer."""

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid7

import httpx2
from pydantic import SecretStr

from app_deploy import register_segments, register_speech
from app_integration import access, account
from config import StorageConfig
from database import open_database
from integration import postgres
from processing import SEGMENTS, SPEECH
from segments_integration import module, send, tone
from speech_contract import FIXTURE, MODEL, RESIDENT
from stream_integration import records
from tenon_integration import API, CORE, running, wait_task
from tenon_packages import build, build_segments, build_speech
from tenon_rpc import Frame
from test_support import new_test_database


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
) -> list[Frame]:
    rt = folder / "runtime"
    packages = folder / "packages"
    build(packages)
    build_segments(packages / "segments", bin_dir)
    build_speech(packages / "speech", bin_dir, peer, fixture=fixture, resident=resident)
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
            ("segments", "demo.segments"),
            ("speech", "demo.speech"),
        ]:
            manage("install", str(packages / name), "--approve")
            installed.append(pkg)
        register_segments(db, packages / "segments")
        register_speech(db, packages / "speech")
        (rt / "config" / f"{CORE}.toml").write_text(
            "config_path=" + json.dumps(str(cfg)) + "\n"
        )
        for processor in (SEGMENTS, SPEECH):
            reverse = processor.stream_service
            assert reverse
            for provider, consumer, service in [
                (processor.id, CORE, processor.service),
                (CORE, processor.id, reverse),
            ]:
                manage("grant", provider, "provide", service)
                manage("grant", consumer, "consume", service)
        for mod in (CORE, SEGMENTS.id, SPEECH.id):
            manage("enable", mod)
        url = f"http://127.0.0.1:{port}"
        with (
            httpx2.Client(base_url=url, trust_env=False, timeout=20) as c,
            httpx2.Client(base_url=url, trust_env=False, timeout=10) as beta,
        ):
            with running(cli) as host:
                for mod in (CORE, SEGMENTS.id, SPEECH.id):
                    host.wait(mod, "Ready")
                account(c, "alpha")
                account(beta, "beta")
                access(c, module(c, SEGMENTS.id), True, [])
                before = send(c, tone(16000), "audio/wav", 1000000)
                assert (
                    wait_task(c, before + SEGMENTS.id, "succeeded")["result_count"] == 1
                )
                assert not module(c, SPEECH.id)["enabled"]
                access(c, module(c, SPEECH.id), True, [])
                assert c.get(before + SPEECH.id).json() == {"latest": None}
                assert not module(beta, SPEECH.id)["enabled"]
                media = "audio/wav" if fixture else "audio/mp4"
                source = send(c, payload, media, 38000000)
                speech = source + SPEECH.id
                assert (
                    wait_task(c, source + SEGMENTS.id, "succeeded")["result_count"] == 1
                )
                result = terminal(c, speech, 200)
                assert result["status"] == "succeeded" and result["attempts"] == 1, (
                    result["failure"]
                )
                rows = records(c, result)
                assert len(rows) == result["result_count"] and {
                    x["data"]["window"] for x in rows
                } == {0, 1}
                assert all(
                    x["evidence"] == "inferred"
                    and x["type"] == "speech"
                    and x["producer"] == SPEECH.id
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
                        send(c, silent, "audio/wav", 1000000) + SPEECH.id,
                        "succeeded",
                    )
                    assert blank["result_count"] == 0 and records(c, blank) == []
                    long = send(c, tone(61 * 16000), "audio/wav", 61000000)
                    refused = wait_task(c, long + SPEECH.id, "failed")
                    assert refused["failure"] == "input-too-large" and not records(
                        c, refused
                    )
                    assert (
                        wait_task(c, long + SEGMENTS.id, "succeeded")["result_count"]
                        == 1
                    )
                    print(
                        "全零 PCM 不产生文字；超出短录音限额时拒绝整批，不截取前缀。",
                        flush=True,
                    )
                    warm_pid = None
                    if resident:
                        active = send(c, tone(32000), "audio/wav", 2000000)
                        wait_task(c, active + SPEECH.id, "succeeded")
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
                    access(c, module(c, SPEECH.id), False, [])
                    cancelled = wait_task(c, stalled + SPEECH.id, "cancelled")
                    end = time.monotonic() + 8
                    while child.exists():
                        if time.monotonic() > end:
                            raise TimeoutError("unreaped peer")
                        time.sleep(0.05)
                    assert (
                        not records(c, cancelled)
                        and wait_task(c, stalled + SEGMENTS.id, "succeeded")[
                            "result_count"
                        ]
                        == 1
                    )
                    print("停用只取消识别，子进程回收，G2 正常完成。", flush=True)
                    if resident:
                        (folder / "resume").touch()
                        access(c, module(c, SPEECH.id), True, [])
                        final = send(c, tone(32000), "audio/wav", 2000000)
                        wait_task(c, final + SPEECH.id, "succeeded")
                        assert boots(folder)[-1] != warm_pid
                        assert (Path("/proc") / boots(folder)[-1]).exists()
            if resident and fixture:
                assert not (Path("/proc") / boots(folder)[-1]).exists()
            with running(cli) as host:
                host.wait(SPEECH.id, "Ready")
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
        path = send(client, tone(32000), "audio/wav", 2000000) + SPEECH.id
        item = wait_task(client, path, "succeeded")
        assert item["result_count"] == 1 and item["attempts"] == 1
        assert not records(beta if client is c else c, item)
        return boots(folder)[-1]

    (first,) = boots(folder)
    assert submit(c) == first and len(boots(folder)) == 1
    access(c, module(c, SPEECH.id), False, [])
    access(c, module(c, SPEECH.id), True, [])
    second = submit(c)
    assert second != first and not (Path("/proc") / first).exists()
    access(beta, module(beta, SPEECH.id), True, [])
    third = submit(beta)
    assert third != second and not (Path("/proc") / second).exists()
    assert submit(beta) == third and len(boots(folder)) == 3
    assert submit(c) != third and not (Path("/proc") / third).exists()
    assert len(boots(folder)) == 4
    print(
        "常驻替身：6 批 4 次启动；同授权内复用，停启与换账号先回收旧进程。", flush=True
    )


def retry_fixture(folder: Path, c: httpx2.Client, payload: bytes) -> None:
    marker = folder / "partial"
    marker.touch()
    path = send(c, payload, "audio/wav", 38000000) + SPEECH.id
    failed = wait_task(c, path, "failed")
    assert failed["result_count"] is None and not records(c, failed)
    assert (
        marker.resolve() == folder / "partial"
        and folder.parent == Path("/var/tmp")
        and folder.name.startswith("ear-g3-")
        and marker.stat().st_size == 0
    )
    marker.unlink()
    req = {
        "request_id": str(uuid7()),
        "policy_revision": c.get(f"{API}/processors/{SPEECH.id}/access")
        .raise_for_status()
        .json()["policy_revision"],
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
    assert updated["producer"] == SPEECH.id and updated["processing_id"] == done["id"]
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
                )
