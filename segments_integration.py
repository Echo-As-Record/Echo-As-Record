"""G2 真正的离线编码、解码和多模块联调；所有材料由本程序合成。"""

import argparse
import io
import json
import os
import socket
import subprocess
import sys
import time
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Event
from uuid import uuid7

import httpx2
from pydantic import SecretStr

from app_deploy import register_audio, register_segments
from app_integration import MODULES, access, account
from audio_decoder import InvalidAudio, Segment, Tools, decode
from audio_layout import FORMAT, RATE, duration, instant, layout
from config import StorageConfig
from database import open_database
from integration import postgres
from processing import AUDIO, SEGMENTS
from stream_integration import records
from tenon_integration import API, CORE, running, wait_task
from tenon_packages import build, build_audio, build_segments
from tenon_rpc import Frame
from test_raw_api import capture
from test_support import new_test_database

ORIGIN = datetime(2026, 12, 23, 23, 59, 45, 123456, tzinfo=UTC)


def tone(frames: int, rate: int = RATE, channels: int = 1) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((channels, 2, rate, 0, "NONE", "not compressed"))
        first = b"\x00\x04" * channels * 20 + b"\x00\xfc" * channels * 20
        wav.writeframes((first * (frames // 40 + 1))[: 2 * frames * channels])
    return output.getvalue()


def encode(encoder: Path, body: bytes, *, tracks: int = 1) -> bytes:
    # 独立合成目录，不向编码器暴露数据库、宿主目录或实际采集文件。
    with TemporaryDirectory(dir="/var/tmp", prefix="ear-g2-tone-") as folder:
        out = Path(folder) / "tone.m4a"
        subprocess.run(
            [
                encoder,
                "-v",
                "error",
                "-nostdin",
                "-f",
                "wav",
                "-i",
                "pipe:0",
                *(["-map", "0:a:0"] * tracks),
                "-c:a",
                "aac",
                "-b:a",
                "32k",
                "-f",
                "ipod",
                out,
            ],
            input=body,
            check=True,
            timeout=60,
        )
        return out.read_bytes()


def direct(tools: Tools, folder: Path, body: bytes, media: str, frames: int) -> None:
    with TemporaryFile(dir=folder) as source:
        source.write(body)
        chunks: list[Segment] = []
        n = decode(tools, source, media, len(body), folder, Event(), chunks.append)
        assert n == frames
        assert [(s.first_frame, s.after_frame) for s in chunks] == [
            (0, 480000),
            (480000, 948000),
            (948000, 964000),
        ]
        pcm = b"".join(s.pcm_s16le for s in chunks)
        assert len(pcm) == frames * 2 and any(pcm)
        if media == "audio/wav" and len(body) == len(pcm) + 44:
            assert pcm == body[44:]


def inspect_layout(c: httpx2.Client, task: Frame, frames: int) -> Frame:
    assert task["result_count"] == task["attempts"] == 1
    (row,) = records(c, task)
    assert (
        row["type"] == "audio_layout"
        and row["format"] == FORMAT
        and row["evidence"] == "computed"
    )
    assert row["producer"] == SEGMENTS.id and row["raw_data_id"] == task["raw_data_id"]
    assert row["started_at"] == instant(ORIGIN) and row["ended_at"] == instant(
        ORIGIN + duration(frames)
    )
    assert row["timezone"] is None and row["data"] == layout(ORIGIN, frames)
    return row


def send(
    c: httpx2.Client,
    body: bytes,
    media: str,
    span_us: int | None,
    source: str = "phone",
) -> str:
    meta = capture(body) | {
        "type": "audio",
        "media_type": media,
        "source_type": source,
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
    return path + "/processing/"


def module(c: httpx2.Client, key: str) -> Frame:
    return next(
        r for r in c.get(MODULES).raise_for_status().json()["modules"] if r["id"] == key
    )


def controls(root: Path, tools: Tools) -> Path:
    # 只替换临时测试解码工具；不改待交付模块。可控阻塞发生在真正的子进程里。
    test = root / "controlled"
    test.mkdir()
    for name, real in [("ffmpeg", tools.ffmpeg), ("ffprobe", tools.ffprobe)]:
        tool = test / name
        tool.write_text(f"""#!{sys.executable} -I
import os,sys,time
from pathlib import Path
base=Path({str(root)!r})
if '-protocols' not in sys.argv and (base/'pause').exists() and {name == "ffmpeg"}:
    (base/('pid-'+str(os.getpid()))).touch()
    time.sleep(60)
os.execve({str(real)!r},[{str(real)!r},*sys.argv[1:]],{{}})
""")
        tool.chmod(0o700)
    return test


def exercise(
    binary: Path,
    bin_dir: Path,
    folder: Path,
    dsn: str,
    fixtures: tuple[bytes, bytes, bytes, bytes | None],
    *,
    fault: bool,
) -> Frame | None:
    tools = Tools(bin_dir / "ffmpeg", bin_dir / "ffprobe")
    rt = folder / "runtime"
    packages = folder / "pkgs"
    build(packages)
    build_audio(packages / "audio")
    build_segments(packages / "segments", controls(folder, tools) if fault else bin_dir)
    cli = [str(binary), "--root", str(rt)]

    def manage(*args: str) -> None:
        subprocess.run([*cli, *args], check=True, timeout=15, stdout=subprocess.DEVNULL)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    cfg = folder / "config.toml"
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
            ("audio", "demo.audio"),
            ("segments", "demo.segments"),
        ]:
            manage("install", str(packages / name), "--approve")
            installed.append(pkg)
        register_audio(db, packages / "audio")
        registered = register_segments(db, packages / "segments")
        assert registered == register_segments(db, packages / "segments")
        (rt / "config" / f"{CORE}.toml").write_text(
            "config_path=" + json.dumps(str(cfg)) + "\n"
        )
        for processor in (AUDIO, SEGMENTS):
            reverse = processor.stream_service
            assert reverse
            for provider, consumer, service in (
                (processor.id, CORE, processor.service),
                (CORE, processor.id, reverse),
            ):
                manage("grant", provider, "provide", service)
                manage("grant", consumer, "consume", service)
        for mod in (CORE, AUDIO.id, SEGMENTS.id):
            manage("enable", mod)
        url = f"http://127.0.0.1:{port}"
        with (
            httpx2.Client(base_url=url, trust_env=False, timeout=25) as c,
            httpx2.Client(base_url=url, trust_env=False, timeout=15) as beta,
        ):
            with running(cli) as host:
                for mod in (CORE, AUDIO.id, SEGMENTS.id):
                    host.wait(mod, "Ready")
                assert c.get("/info").json()["instance_id"] == str(db.instance_id)
                account(c, "alpha")
                account(beta, "beta")
                wav, aac, multi, long_audio = fixtures
                access(c, module(c, AUDIO.id), True, [])
                old = send(c, aac, "audio/mp4", 60250000)
                assert wait_task(c, old + AUDIO.id, "succeeded")["result_count"] == 1
                assert not module(c, SEGMENTS.id)["enabled"]
                access(c, module(c, SEGMENTS.id), True, [])
                assert c.get(old + SEGMENTS.id).json() == {"latest": None}
                assert not module(beta, SEGMENTS.id)["enabled"]
                if fault:
                    (folder / "pause").touch()
                    paused = send(c, wav, "audio/wav", 60250000)
                    end = time.monotonic() + 12
                    while not (markers := list(folder.glob("pid-*"))):
                        if time.monotonic() > end:
                            raise TimeoutError("no decode child")
                        time.sleep(0.05)
                    child = Path("/proc") / markers[0].name.removeprefix("pid-")
                    assert (
                        child.exists()
                        and wait_task(c, paused + AUDIO.id, "succeeded")["result_count"]
                        == 1
                    )
                    access(c, module(c, SEGMENTS.id), False, [])
                    cancelled = wait_task(c, paused + SEGMENTS.id, "cancelled")
                    end = time.monotonic() + 8
                    while child.exists():
                        if time.monotonic() > end:
                            raise TimeoutError("decoder not reaped")
                        time.sleep(0.05)
                    assert not records(c, cancelled) and module(c, AUDIO.id)["enabled"]
                    print(
                        "G2 解码阻塞时 G1 可独立完成；账号撤权后解码进程已回收，无部分记录。",
                        flush=True,
                    )
                    return
                path = send(c, aac, "audio/mp4", 60300000)
                task = wait_task(c, path + SEGMENTS.id, "succeeded")
                row = inspect_layout(c, task, 964000)
                assert (
                    not records(beta, task)
                    and beta.get(path + SEGMENTS.id).status_code == 404
                )
                assert (
                    c.get(path.split("/processing/")[0] + "/file")
                    .raise_for_status()
                    .content
                    == aac
                )
                assert wait_task(c, path + AUDIO.id, "succeeded")["result_count"] == 1
                print(
                    "合成 AAC-LC / M4A → 964000 帧，3 个窗口，跨 UTC 日期、时间偏差与两种授权通过。",
                    flush=True,
                )
                other = send(c, wav, "audio/wav", 60250000)
                inspect_layout(
                    c, wait_task(c, other + SEGMENTS.id, "succeeded"), 964000
                )
                access(c, module(c, AUDIO.id), False, [])
                if long_audio is not None:
                    long_url = send(c, long_audio, "audio/mp4", 1800_000_000)
                    until = time.monotonic() + 80
                    while True:
                        latest = (
                            c.get(long_url + SEGMENTS.id)
                            .raise_for_status()
                            .json()["latest"]
                        )
                        if latest["status"] == "succeeded":
                            break
                        assert (
                            latest["status"] in ("queued", "running")
                            and time.monotonic() < until
                        ), latest["failure"]
                        time.sleep(0.25)
                    long_row = inspect_layout(c, latest, RATE * 1800)
                    assert long_row["data"]["segment_count"] == 60
                    print(
                        f"30 分钟合成 AAC，原件 {len(long_audio)} 字节 → 28,800,000 帧，60 段合并为单条索引。",
                        flush=True,
                    )
                for body, media, span in (
                    (multi, "audio/mp4", 60250000),
                    (aac[:-3], "audio/mp4", 60250000),
                    (aac, "audio/wav", 60250000),
                    (wav[:-1], "audio/wav", 60250000),
                    (aac, "audio/mp4", 61000000),
                    (wav, "audio/wav", None),
                ):
                    bad = send(c, body, media, span)
                    failed = wait_task(c, bad + SEGMENTS.id, "failed")
                    assert failed["failure"] == "invalid-input" and not records(
                        c, failed
                    )
                    assert c.get(bad + AUDIO.id).json() == {"latest": None}
                print(
                    "双轨、截断、容器不符、时间偏差过大、无结束时间：均拒绝且无分段残留。",
                    flush=True,
                )
            with running(cli) as host:
                host.wait(SEGMENTS.id, "Ready")
                assert (
                    records(c, task) == [row]
                    and wait_task(c, path + SEGMENTS.id, "succeeded") == task
                )
                print("宿主重启后原令牌、分段索引、任务结果一致。", flush=True)
                return records(c, task)[0]
    finally:
        for package in reversed(installed):
            manage("uninstall", package, "--cascade")


def verify(binary: Path, bin_dir: Path, encoder: Path, quick: bool = False) -> Frame:
    tools = Tools(bin_dir / "ffmpeg", bin_dir / "ffprobe")
    tools.verify(tools.pin())
    with TemporaryDirectory(prefix="ear-g2-", dir="/var/tmp") as tmp:
        root = Path(tmp)
        frames = 964000
        wav = tone(frames)
        aac = encode(encoder, wav)
        multi = encode(encoder, wav, tracks=2)
        stereo = tone(44100 * 60 + 11025, 44100, 2)
        for pcm, compressed in ((wav, aac), (stereo, encode(encoder, stereo))):
            direct(tools, root, pcm, "audio/wav", frames)
            direct(tools, root, compressed, "audio/mp4", frames)
        for rejected in (multi, aac[:-20], b"no mp4"):
            try:
                direct(tools, root, rejected, "audio/mp4", frames)
            except InvalidAudio:
                pass
            else:
                raise AssertionError("malformed input accepted")
        print(
            "真实解码：16 kHz 单声道和 44.1 kHz 双声道 WAV、AAC 均归一到 16 kHz PCM16。",
            flush=True,
        )
        long_audio = None if quick else encode(encoder, tone(1800 * RATE))
        sock = root / "pg"
        result = None
        with postgres(sock):
            for fault in (False, True):
                folder = root / ("fault" if fault else "normal")
                folder.mkdir()
                sample = exercise(
                    binary,
                    bin_dir,
                    folder,
                    new_test_database(sock),
                    (wav, aac, multi, long_audio),
                    fault=fault,
                )
                if not fault:
                    result = sample
        assert result is not None
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="仅受信工具、合成音频和临时数据库")
    for flag in ("--tenon", "--decoder-bin", "--encoder"):
        parser.add_argument(flag, required=True, type=Path)
    parser.add_argument("--quick", action="store_true", help="跳过 30 分钟合成 AAC")
    parser.add_argument(
        "--output", type=Path, help="独占创建从数据库回读的合成分段记录 JSON"
    )
    args = parser.parse_args()
    if not __debug__ or os.getuid() == 0:
        parser.error("需要非 root 账号，不能关闭断言")
    sample = verify(
        args.tenon.resolve(strict=True),
        args.decoder_bin.resolve(strict=True),
        args.encoder.resolve(strict=True),
        args.quick,
    )
    if args.output is not None:
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(sample, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
