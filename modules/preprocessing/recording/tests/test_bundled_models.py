"""No downloads, model execution or dependency imports. Synthetic PCM and provider DTOs."""

from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import wave
from pathlib import Path

import pytest
from ear_adapter.convert import FileRef
from ear_adapter.native_channels import CaptureInput
from ear_adapter.recognition_process import _result

from modules.preprocessing.recording.runtime import build_models as builder
from modules.preprocessing.recording.runtime import recognize as runtime

START = "2026-01-01T00:00:01.123456Z"
END = "2026-01-01T00:00:04.123456Z"


def wav(*, silent=False):
    out = io.BytesIO()
    with wave.open(out, "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", ""))
        stream.writeframes((b"\0\0" if silent else b"\1\0") * 48000)
    return out.getvalue()


class Synthetic(runtime.Models):
    def __init__(self, placement):
        assert placement == "cpu-cpu-cpu"

    def prepare_features(self):
        pass

    def speech(self, pcm):
        return "[0][S01]第[2024]年[1.2]\n [1.3][S02]test[1.8][1.7][S01]overlap[2.999]"

    def embedding(self, pcm):
        assert len(pcm) == 38400  # Only the first turn is usable.
        return [1.0] + [0.0] * 191

    def ambient(self, pcm):
        return [("Rain", 1.0, 3.01)]


def test_provider_output_accepted_by_native_parser():
    data = wav()
    audio = runtime.Audio.parse(data, START, END)
    capture = CaptureInput(
        "synthetic",
        "device",
        "record",
        "group",
        audio.start,
        audio.end,
        "audio/wav",
        FileRef("synthetic.wav", hashlib.sha256(data).hexdigest(), len(data)),
    )
    result = runtime.recognize(audio, "cpu-cpu-cpu", Synthetic)
    asr, speakers, events = _result(
        bytearray(json.dumps(result).encode()), capture, audio.end, False
    )
    assert [s.overlap for s in asr.segments] == [False, True, True]
    assert asr.segments[0].original_text == "第[2024]年"
    assert speakers[1].embedding is None
    assert speakers[0].embedding and speakers[0].embedding.shape == (192,)
    assert events[0].ended_at == audio.end


@pytest.mark.parametrize(
    "text",
    [
        "bad",
        "[0][S01]a[1]truncated",
        "[1][S01]a[0]",
        "[0][S01]a[4]",
        "[0][S01]a[1][1][S02]b",
        "[0][S01][1]",
    ],
)
def test_incomplete_moss_never_means_silence(text):
    with pytest.raises(runtime.Incomplete):
        runtime.turns(text, 3)


def test_portable_int8_version_is_distinct():
    class Portable(Synthetic):
        portable_int8 = True

    audio = runtime.Audio.parse(wav(), START, END)
    result = runtime.recognize(audio, "cpu-cpu-cpu", Portable)
    assert "int8-qnnpack" in result["asr"]["segments"][0]["model_version"]


def test_noncanonical_or_out_of_range_audio_is_refused():
    raw = wav()
    for invalid in (raw + b"\0", raw[:44], raw[:22] + b"\x02" + raw[23:], b"!" + raw[1:]):
        with pytest.raises(ValueError):
            runtime.Audio.parse(invalid, START, END)
    with pytest.raises(ValueError):
        runtime.Audio.parse(raw, START, START)


@pytest.mark.skipif(sys.version_info[:2] != (3, 12), reason="private CPython 3.12 runtime")
def test_isolated_protocol_and_no_fallback(tmp_path):
    script = tmp_path / "recognize.py"
    shutil.copyfile(runtime.__file__, script)
    (tmp_path / "models").mkdir()
    (tmp_path / "models/class_labels_indices.csv").write_text("synthetic")
    args = [sys.executable, "-I", "-B", "-S", str(script)]
    params = ["--ear-placement", "cpu-cpu-cpu", "--started-at", START, "--ended-at", END]
    for i, (options, code) in enumerate(
        [(params, 0), (["--check", "cuda-cpu-cpu"], 2), (["--ear-placement", "unsupported"], 2)]
    ):
        scratch = tmp_path / str(i)
        scratch.mkdir()
        result = subprocess.run(
            args + options,
            input=wav(silent=True),
            capture_output=True,
            env={},
            timeout=10,
            cwd=scratch,
        )
        assert result.returncode == code and not result.stderr
        if code:
            assert not result.stdout
        else:
            assert json.loads(result.stdout)["asr"] == {
                "status": "complete",
                "chunks": [],
                "segments": [],
            }


def test_cpu_build_widens_verified_weights_without_rounding(tmp_path):
    import struct

    header = json.dumps({"x": {"dtype": "BF16", "data_offsets": [0, 6], "shape": [3]}}).encode()
    src = tmp_path / "bf16"
    dst = tmp_path / "fp32"
    src.write_bytes(struct.pack("<Q", len(header)) + header + struct.pack("<3H", 0, 0x3F80, 0xC020))
    builder.expand_weights(src, dst)
    raw = dst.read_bytes()
    offset = 8 + int.from_bytes(raw[:8], "little")
    assert offset % 8 == 0
    assert json.loads(raw[8:offset])["x"] == {"dtype": "F32", "shape": [3], "data_offsets": [0, 12]}
    assert struct.unpack("<3f", raw[offset:]) == (0.0, 1.0, -2.5)


def test_pins_and_installer(monkeypatch, tmp_path):
    entries = json.loads((builder.HERE / "assets.json").read_bytes())
    assert len(set(e["path"] for e in entries)) == len(entries)
    for entry in entries:
        assert entry["url"].startswith("https://") and entry["size"] > 0
        assert re.fullmatch("[0-9a-f]{64}", entry["sha256"])
        if entry["url"].startswith(builder.HF):
            assert re.search(r"/(raw|resolve)/[0-9a-f]{40}/", entry["url"])
    calls = []
    monkeypatch.setattr(builder.subprocess, "run", lambda cmd, **kwargs: calls.append(cmd))
    for cuda in (True, False):
        builder.install(tmp_path, cuda)
        cmd = calls[-1]
        assert cmd[cmd.index("--target") + 1] == str(tmp_path)
        assert "--require-hashes" in cmd and cmd[cmd.index("--only-binary") + 1] == ":all:"
        assert Path(cmd[-1]).name == ("cu126.txt" if cuda else "cpu.txt")
        for file in (Path(cmd[-1]), builder.HERE / "common.txt"):
            for line in file.read_text().splitlines():
                if line != "-r common.txt":
                    assert re.fullmatch(r".+ --hash=sha256:[0-9a-f]{64}", line)


def test_mirror_only_on_transport_failure(monkeypatch, tmp_path):
    def read(request, timeout):
        if request.full_url.startswith(builder.HF):
            raise TimeoutError
        assert request.full_url == "https://hf-mirror.com/file"
        return Response(b"abc")

    monkeypatch.setattr(builder, "urlopen", read)
    assert builder.fetch(
        tmp_path / "asset",
        url=builder.HF + "file",
        size=3,
        sha256=hashlib.sha256(b"abc").hexdigest(),
    )
    assert (tmp_path / "asset").read_bytes() == b"abc"


class Response(io.BytesIO):
    def geturl(self):
        return "https://example.org/asset"


@pytest.mark.parametrize("value", [b"bad", b"over", b"xy"])
def test_verified_acquisition_never_falls_back_on_digest_mismatch(monkeypatch, tmp_path, value):
    requests = []

    def read(request, timeout):
        requests.append(request.full_url)
        return Response(value)

    monkeypatch.setattr(builder, "urlopen", read)
    with pytest.raises(ValueError):
        builder.fetch(
            tmp_path / "asset",
            url=builder.HF + "example",
            size=3,
            sha256=hashlib.sha256(b"abc").hexdigest(),
        )
    assert requests == [builder.HF + "example"]


@pytest.mark.skipif(sys.platform != "linux" or sys.version_info[:2] != (3, 12), reason="builder")
def test_builder_stages_only_verified_files(monkeypatch, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "NOTICE.txt").write_text("test")
    (source / "recognize.py").write_text("# synthetic script")
    (source / "assets.json").write_text(
        json.dumps(
            [
                dict(
                    path="test/asset",
                    url=builder.HF + "file",
                    size=3,
                    sha256=hashlib.sha256(b"abc").hexdigest(),
                )
            ]
        )
    )
    monkeypatch.setattr(builder, "HERE", source)
    monkeypatch.setattr(builder, "install", lambda target, cuda: target.mkdir())
    monkeypatch.setattr(builder, "urlopen", lambda *a, **kw: Response(b"bad"))
    output = tmp_path / "runtime"
    with pytest.raises(ValueError, match="incorrect asset"):
        builder.build(output, False)
    assert not list(output.iterdir())
    monkeypatch.setattr(builder, "urlopen", lambda *a, **kw: Response(b"abc"))
    builder.build(output, False)
    assert (output / "models/test/asset").read_bytes() == b"abc"
    assert (output / "packages").is_dir() and (output / "recognize.py").is_file()
    with pytest.raises(ValueError, match="refusing"):
        builder.build(output, False)
