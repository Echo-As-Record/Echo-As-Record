"""Fast release guards and opt-in real private-decoder acceptance (no real audio)."""

from __future__ import annotations

import hashlib
import io
import os
import platform
import shutil
import subprocess
import time
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from ear_adapter.convert import FileRef
from ear_adapter.native_channels import CaptureInput
from ear_adapter.recognition_decode import FFmpegDecoder

from modules.preprocessing.recording.runtime import build_decoder as builder

pytestmark = pytest.mark.skipif(
    platform.system() != "Linux" or platform.machine() not in {"x86_64", "aarch64"},
    reason="Linux native recording release",
)


@pytest.mark.parametrize(
    "arch,machine", [("x86_64", "Advanced Micro Devices X86-64"), ("aarch64", "AArch64")]
)
def test_target_flags_and_elf_guards(monkeypatch, tmp_path, arch, machine):
    monkeypatch.setattr(platform, "machine", lambda: arch)
    label, flags = builder.native_target()
    assert label == machine and f"--arch={arch}" in flags
    assert ("--cpu=generic" if arch == "aarch64" else "--cpu=x86-64") in flags
    assert "--disable-network" in builder.FLAGS
    assert "--enable-protocol=fd,pipe" in builder.FLAGS
    elf = f"ELF64 little endian {machine}"
    headers = "LOAD"

    def output(cmd, **kwargs):
        if cmd[1] == "-hW":
            return elf
        if cmd[1] == "-lW":
            return headers
        return "Supported file protocols: Input: fd pipe Output: fd pipe"

    monkeypatch.setattr(subprocess, "check_output", output)
    binary = tmp_path / "ffmpeg"
    builder.verify(binary)
    for invalid in (
        (elf, "LOAD INTERP"),
        (elf, "LOAD DYNAMIC"),
        ("ELF64 little endian wrong", "LOAD"),
        (f"ELF64 big endian {machine}", "LOAD"),
    ):
        elf, headers = invalid
        with pytest.raises(ValueError, match="not a static"):
            builder.verify(binary)


def test_mismatching_archive_never_compiled_or_published(tmp_path):
    (tmp_path / builder.FFMPEG).write_bytes(b"not the official release")
    output = tmp_path / "release"
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        builder.build(output, tmp_path)
    assert not output.exists()


def test_release_rejects_nonempty_output(tmp_path):
    sentinel = tmp_path / "file"
    sentinel.write_bytes(b"preserve me")
    with pytest.raises(ValueError, match="empty directory"):
        builder.build(tmp_path, tmp_path)
    assert sentinel.read_bytes() == b"preserve me"


@pytest.fixture
def bundle():
    path = os.getenv("EAR_TEST_DECODER_BUNDLE")
    if path is None:
        pytest.skip("set EAR_TEST_DECODER_BUNDLE to a built release directory")
    return Path(path).resolve(strict=True)


def test_real_bundle_has_static_tools_and_corresponding_source(bundle):
    for name in builder.TOOLS:
        builder.verify(bundle / "bin" / name)
    for name, (_, digest) in builder.SOURCES.items():
        with (bundle / "share/source" / name).open("rb") as source:
            assert hashlib.file_digest(source, "sha256").hexdigest() == digest
    for notice in ("FFmpeg-COPYING.LGPLv2.1", "musl-COPYRIGHT", "FFmpeg-LICENSE.md", "NOTICE.txt"):
        assert (bundle / "share/licenses" / notice).stat().st_size
    assert (bundle / "share/source/build_decoder.py").is_file()


@pytest.mark.parametrize("packets", [50, 28125])
def test_restricted_aac_through_live_broker(tmp_path, packets):
    tools = os.environ.get("EAR_TEST_RESTRICTED_DECODER")
    if not tools:
        pytest.skip("requires a disposable restricted release and its running broker")
    root = Path(tools).resolve(strict=True)
    encoder = os.environ["EAR_TEST_AUDIO_ENCODER"]
    fixture = tmp_path / "synthetic.m4a"
    # One AAC priming packet, no edit list. Exercise both a short clip and 30 minutes.
    seconds = (packets - 1) * 1024 / 16000
    subprocess.run(
        [
            encoder,
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=16000:cl=mono",
            "-t",
            str(seconds),
            "-c:a",
            "aac",
            "-threads",
            "1",
            "-use_editlist",
            "0",
            str(fixture),
        ],
        check=True,
        timeout=120,
    )
    decoder = FFmpegDecoder(str(root / "ffmpeg"), str(root / "ffprobe"), timeout=60)
    with fixture.open("rb") as audio, (tmp_path / "normalized.pcm").open("w+b") as pcm:
        assert decoder._long_pcm(
            audio,
            pcm,
            media_type="audio/mp4",
            size=fixture.stat().st_size,
            span=None,
            deadline=time.monotonic() + 60,
            scratch_dir=str(tmp_path),
        ) == (packets * 1024, "aac")
        assert pcm.seek(0, os.SEEK_END) == packets * 1024 * 2


@pytest.mark.parametrize("codec", ["aac", "alac", "pcm_s16le"])
def test_real_fd_decoder_with_synthetic_tone(bundle, tmp_path, codec):
    # This full encoder is used ONLY to generate the fixture, not by the tested module.
    encoder = os.environ.get("EAR_TEST_AUDIO_ENCODER") or shutil.which("ffmpeg")
    if not encoder:
        pytest.skip("set EAR_TEST_AUDIO_ENCODER to a lavfi-capable test fixture generator")
    wav_input = codec == "pcm_s16le"
    fixture = tmp_path / ("synthetic.wav" if wav_input else "synthetic.m4a")
    subprocess.run(
        [
            encoder,
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration=1:sample_rate={16000 if wav_input else 48000}",
            "-c:a",
            codec,
            "-threads",
            "1",
            str(fixture),
        ],
        check=True,
        timeout=15,
    )
    ffmpeg = bundle / "bin/ffmpeg"
    ffprobe = bundle / "bin/ffprobe"
    raw = fixture.read_bytes()
    start = datetime(2000, 1, 1, tzinfo=UTC)
    capture = CaptureInput(
        "synthetic",
        "device",
        "record",
        "group",
        start,
        start + timedelta(seconds=1),
        "audio/wav" if wav_input else "audio/mp4",
        FileRef(fixture.name, hashlib.sha256(raw).hexdigest(), len(raw)),
    )
    decoder = FFmpegDecoder(str(ffmpeg), str(ffprobe))
    decoded = decoder.decode(io.BytesIO(raw), capture)
    # The managed recording module uses the spool path (read-only FD, no input filename).
    with fixture.open("rb") as audio, (tmp_path / "normalized.pcm").open("w+b") as pcm:
        assert decoder._long_pcm(
            audio,
            pcm,
            media_type=capture.media_type,
            size=len(raw),
            span=None,
            deadline=time.monotonic() + 10,
            scratch_dir=str(tmp_path),
        ) == (16000, codec)
        pcm.seek(0)
        assert pcm.read() == decoded[44:]
    with wave.open(io.BytesIO(decoded)) as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16000)
        assert wav.getnframes() == 16000 and any(wav.readframes(16000))
    # The adapter handles canonical WAV internally, so exercise both bundled tools directly too.
    if wav_input:
        for args in ([ffprobe, "-f", "wav", "fd:"], [ffmpeg, "-i", "fd:", "-f", "s16le", "pipe:1"]):
            with fixture.open("rb") as fd:
                result = subprocess.run(
                    [args[0], "-v", "error", *args[1:]],
                    stdin=fd,
                    capture_output=True,
                    check=True,
                    timeout=5,
                    env={},
                )
            if args[0] == ffmpeg:
                assert len(result.stdout) == 32000 and any(result.stdout)
