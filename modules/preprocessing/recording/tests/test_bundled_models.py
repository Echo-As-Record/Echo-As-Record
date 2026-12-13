"""No downloads, model execution or dependency imports. Synthetic PCM and provider DTOs."""

from __future__ import annotations

import ctypes
import hashlib
import io
import json
import re
import select
import shutil
import subprocess
import sys
import threading
import wave
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from ear_adapter.convert import FileRef
from ear_adapter.native_channels import CaptureInput
from ear_adapter.recognition_process import _result

from modules.preprocessing.recording.runtime import build_models as builder
from modules.preprocessing.recording.runtime import build_runtime
from modules.preprocessing.recording.runtime import recognize as runtime

START = "2026-01-01T00:00:01.123456Z"
END = "2026-01-01T00:00:04.123456Z"


def wav(*, silent=False, frames=48000):
    out = io.BytesIO()
    with wave.open(out, "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", ""))
        stream.writeframes((b"\0\0" if silent else b"\1\0") * frames)
    return out.getvalue()


class Synthetic(runtime.Models):
    def __init__(self, placement):
        assert placement == "cpu-cpu-cpu"

    def prepare_features(self, *, resident=False):
        assert not resident

    def speech(self, pcm):
        return "[0][S01]第[2024]年[1.2]\n [1.3][S02]test[1.8][1.7][S01]overlap[2.999]"

    def embedding(self, pcm):
        assert len(pcm) == 38400  # Only the first turn is usable.
        return [1.0] + [0.0] * 191

    def ambient(self, pcm):
        return [("Rain", 1.0, 3.01)]


def test_ambient_processor_consumes_pcm_without_speech_results():
    audio = runtime.Audio.parse(wav(), START, END)
    model = Synthetic("cpu-cpu-cpu")

    assert runtime.ambient_records(audio, model.ambient) == [
        {
            **audio.span(1.0, 3.01),
            "audio_event_id": "a0",
            "original_label": "Rain",
            "taxonomy": "audioset-527",
            "model_version": "panns-decisionmax-dd3b4043-v1",
        }
    ]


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


SHORT_END = "2026-01-01T00:00:01.623456Z"


def frame(data: bytes, end=END) -> bytes:
    return f"{START} {end} {len(data)}\n".encode() + data


def test_session_overlaps_stages_once_and_keeps_order():
    feature_started, next_speech = threading.Event(), threading.Event()
    local = threading.local()
    loaded = []

    class Pipelined(Synthetic):
        def __init__(self, placement):
            super().__init__(placement)
            self.torch = self
            self.count = 0
            loaded.append("speech")

        def prepare_features(self, *, resident=False):
            assert resident
            loaded.append("features")

        @contextmanager
        def no_grad(self):
            local.disabled = True
            try:
                yield
            finally:
                local.disabled = False

        def speech(self, pcm):
            self.count += 1
            if self.count == 2:
                assert feature_started.wait(3)
                next_speech.set()
                raise runtime.Incomplete
            if self.count == 3:
                raise RuntimeError("must not escape")
            return super().speech(pcm)

        def ambient(self, pcm):
            assert local.disabled
            if not feature_started.is_set():
                feature_started.set()
                assert next_speech.wait(3)
            if pcm[0] == 2:
                raise ValueError("private feature failure")
            return super().ambient(pcm)

    normal = frame(wav())
    broken = frame(wav()[:44] + b"\x02\x00" * 48000)
    data = normal * 3 + broken + normal + frame(wav(silent=True))
    out = io.BytesIO()
    runtime.session(io.BytesIO(data), out, "cpu-cpu-cpu", Pipelined)
    lines = out.getvalue().splitlines()
    assert loaded == ["speech", "features"]
    assert lines[1:4] == [b'{"status":"partial"}', b'{"status":"failed"}', b'{"status":"failed"}']
    assert (
        json.loads(lines[0])
        == json.loads(lines[4])
        == runtime.recognize(runtime.Audio.parse(wav(), START, END), "cpu-cpu-cpu", Synthetic)
    )
    assert json.loads(lines[5])["asr"]["chunks"] == []
    assert out.getvalue().endswith(b"\n")


def test_token_policy_is_strict_and_uses_actual_pcm_frames():
    for invalid in (
        "",
        " 1:32:2048",
        "1:32:2048\n",
        "2:32:2048",
        "1:032:2048",
        "1:٣٢:2048",
        "1:8:127",
        "0:129:128",
        "0:7:128",
        "0:32:2049",
        "1:8:0128",
        "1:8:128:0",
    ):
        with pytest.raises(ValueError):
            runtime.TokenPolicy.parse(invalid)
    policy = runtime.TokenPolicy.parse("1:32:2048")
    assert policy == runtime.TokenPolicy()
    for frames, expected in [(8000, 128), (32000, 128), (32001, 129), (480000, 1024)]:
        assert policy.budget(frames) == expected
    assert runtime.TokenPolicy.parse("0:8:2048").budget(8000) == 2048
    assert runtime.TokenPolicy.parse("1:128:2048").budget(480000) == 2048
    assert runtime.TokenPolicy.parse("1:8:128").budget(480000) == 128


def test_real_generation_boundary_and_per_window_statistics():
    # Exercise the real generate() call and EOS check without importing torch or loading weights.
    caps = []

    class Inputs(dict):
        def to(self, device):
            return self

    class Processor:
        def __init__(self, decode):
            self.tokenizer = SimpleNamespace(decode=decode)

        def apply_chat_template(self, *args, **kwargs):
            return "prompt"

        def __call__(self, *args, **kwargs):
            return Inputs(input_ids=SimpleNamespace(shape=(1, 10)))

    class Tokens(list):
        def numel(self):
            return len(self)

    class Ids:
        def __init__(self, tokens):
            self.tokens = tokens

        def __getitem__(self, key):
            assert key == (0, slice(10, None))  # Do not count prompt tokens.
            return Tokens(SimpleNamespace(item=lambda n=n: n) for n in self.tokens)

    class Fake(runtime.Models):
        def __init__(self, placement):
            self.model = self
            self.device = "cpu"
            self.processor = Processor(self.decode)
            self.generation_config = SimpleNamespace(eos_token_id=99)
            self.torch = SimpleNamespace(no_grad=nullcontext)

        def samples(self, pcm):
            self.case = pcm[0]
            return ()

        def generate(self, *, input_ids, max_new_tokens, do_sample):
            caps.append(max_new_tokens)
            assert do_sample is False
            if self.case == 4:
                raise RuntimeError("must not appear in protocol")
            if self.case == 5:
                return Ids([0])  # Short generation without EOS is NOT a token-limit stop.
            return Ids(([0] * max_new_tokens) if self.case == 2 else [0, 99])

        def decode(self, new, *, skip_special_tokens):
            return "malformed" if self.case == 3 else "[0][S01]test[0.2]"

        def prepare_features(self, *, resident=False):
            pass

        def ambient(self, pcm):
            if pcm[0] == 6:
                raise ValueError("feature failure")
            return []

    def chunk(n):
        return wav()[:44] + bytes((n, 0)) * 48000

    data = b"".join(frame(chunk(n)) for n in (1, 2, 3, 4, 5, 6)) + frame(
        wav(silent=True, frames=8000), SHORT_END
    )
    policy = runtime.TokenPolicy.parse("1:40:2048")
    out = io.BytesIO()
    runtime.session(io.BytesIO(data), out, "cpu-cpu-cpu", Fake, policy=policy)
    rows = list(map(json.loads, out.getvalue().splitlines()))
    assert caps == [184] * 6
    assert [r["status"] for r in rows] == [
        "complete",
        "partial",
        "partial",
        "failed",
        "partial",
        "failed",
        "complete",
    ]
    for row, (budget, count, reason) in zip(
        rows,
        [
            (184, 2, "eos"),
            (184, 184, "token_limit"),
            (184, 2, "invalid_output"),
            (184, None, "inference_error"),
            (184, 1, "invalid_output"),
            (184, 2, "inference_error"),
            (128, 0, "silence"),
        ],
        strict=True,
    ):
        stats = row["generation"].copy()
        elapsed = stats.pop("elapsed_ms")
        assert type(elapsed) is int and elapsed >= 0
        assert stats == {"budget": budget, "tokens": count, "reason": reason}
        if row["status"] != "complete":
            assert set(row) == {"status", "generation"}
    audio = runtime.Audio.parse(chunk(1), START, END)
    assert "generation" not in runtime.recognize(audio, "cpu-cpu-cpu", Fake)
    assert caps[-1] == 160  # Default dynamic budget, legacy envelope.
    fixed = runtime.recognize(
        audio, "cpu-cpu-cpu", Fake, policy=runtime.TokenPolicy.parse("0:8:1536")
    )
    assert fixed["generation"]["budget"] == caps[-1] == 1536


def test_session_framing_is_bounded_and_exact():
    half = wav(frames=8000)
    audio = runtime._request(io.BytesIO(frame(half, SHORT_END)))
    assert audio and audio.pcm == half[44:] and runtime.iso(audio.end) == SHORT_END
    for invalid in (
        b"x" * 130,
        b"\xff\n",
        b"\n",
        frame(half, SHORT_END)[:-1],
        frame(half, SHORT_END).replace(b"16044", b"016044"),
        frame(half, SHORT_END).replace(b"16044", b"999999"),
        frame(half, SHORT_END).replace(b"RIFF", b"WAVE"),
        frame(half, END),
        frame(wav(frames=7999), SHORT_END),
    ):
        with pytest.raises(ValueError):
            runtime._request(io.BytesIO(invalid))


@pytest.mark.skipif(
    sys.platform != "linux" or sys.version_info[:2] != (3, 12) or not shutil.which("gcc"),
    reason="native runtime builder",
)
def test_isolated_session_replies_before_next_request_and_retains_confinement(tmp_path):
    if ctypes.CDLL(None).syscall(444, 0, 0, 1) < 3:
        pytest.skip("Landlock ABI 3 required")
    root = tmp_path / "bundle"
    (root / "models").mkdir(parents=True)
    (root / "models/class_labels_indices.csv").write_text("synthetic")
    build_runtime.interpreter(root)
    # Keep the production CLI, threading, DSP result framing and sandbox; substitute only models.
    script = Path(runtime.__file__).read_text()
    fixture = r"""
import contextlib, resource, socket
class Models:
    def __init__(self, placement):
        assert placement == "cpu-cpu-cpu"
        self.torch = self
        self.no_grad = contextlib.nullcontext
        if "--session" in sys.argv:
            assert resource.getrlimit(resource.RLIMIT_CPU)[0] > 1200
    def prepare_features(self, *, resident=False):
        assert resident == ("--session" in sys.argv)
    def prepare_speaker_features(self, *, resident=False):
        assert resident and "--ear-stage" in sys.argv
    def speech(self, pcm):
        assert monotonic_ns() > 0
        if pcm[0] == 2: raise RuntimeError
        if pcm[0] == 3: raise Incomplete
        return "[0][S01]test[0.5]"
    def ambient(self, pcm):
        for forbidden in (socket.socket, os.fork, lambda: open("/etc/passwd")):
            try: forbidden()
            except PermissionError: pass
            else: raise RuntimeError
        return []
"""
    (root / "recognize.py").write_text(script.replace("def _speech(", fixture + "\ndef _speech("))
    build_runtime.seal(tmp_path, root, cuda=False)
    command = [str(root / "isolated/recognize")]
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    half = wav(frames=8000)
    with subprocess.Popen(
        [*command, "--session", "cpu-cpu-cpu"],
        cwd=scratch,
        env={},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as proc:
        try:
            assert proc.stdin and proc.stdout
            proc.stdin.write(frame(half, SHORT_END))
            proc.stdin.flush()
            assert select.select([proc.stdout], [], [], 5)[0]
            first = json.loads(proc.stdout.readline())
            assert first["asr"]["chunks"][0]["ended_at"] == SHORT_END
            assert first["speakers"][0]["embedding"] is None
            remaining, _ = proc.communicate(frame(half, SHORT_END), timeout=5)
            assert json.loads(remaining) == first and proc.returncode == 0
        finally:
            if proc.poll() is None:
                proc.kill()
    one = ["--ear-placement", "cpu-cpu-cpu", "--started-at", START, "--ended-at", SHORT_END]
    speech_session = ["--session", "cpu-cpu-cpu", "--ear-stage", "speech"]
    for i, (args, data, expected) in enumerate(
        [
            (one, half, 0),
            (one, half[:44] + b"\x02" * 16000, 4),
            (one, half[:44] + b"\x03" * 16000, 3),
            (["--session", "cpu-cpu-cpu"], frame(half, SHORT_END)[:-2], 2),
            (["--session", "cpu-cpu-cpu", "--started-at", START], b"", 125),
            ([*speech_session[:-1], "ambient"], b"", 125),
            (speech_session, frame(half, SHORT_END), 0),
        ]
    ):
        cwd = tmp_path / f"probe{i}"
        cwd.mkdir(mode=0o700)
        check = subprocess.run(command + args, input=data, cwd=cwd, capture_output=True, timeout=5)
        assert check.returncode == expected
        if expected:
            assert not check.stdout
        else:
            assert json.loads(check.stdout) == first

    for i, (args, data, status, reason) in enumerate(
        [
            (one, half, "complete", "eos"),
            (one, half[:44] + b"\x02" * 16000, "failed", "inference_error"),
            (one, half[:44] + b"\x03" * 16000, "partial", "invalid_output"),
            (["--session", "cpu-cpu-cpu"], frame(half, SHORT_END), "complete", "eos"),
            (speech_session, frame(half, SHORT_END), "complete", "eos"),
        ]
    ):
        cwd = tmp_path / f"configured{i}"
        cwd.mkdir(mode=0o700)
        check = subprocess.run(
            [*command, *args, "0:32:512"], input=data, cwd=cwd, capture_output=True, timeout=5
        )
        assert not check.returncode and not check.stderr
        result = json.loads(check.stdout)
        assert result["status"] == status
        assert result["generation"] == {
            "budget": 512,
            "reason": reason,
            "tokens": None,
            "elapsed_ms": 0,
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


def test_arm64_uses_qnnpack_even_with_sve(monkeypatch):
    monkeypatch.setattr(runtime.os, "uname", lambda: SimpleNamespace(machine="aarch64"))
    quantized = SimpleNamespace(supported_engines=["qnnpack"], engine="none")
    torch = SimpleNamespace(
        backends=SimpleNamespace(
            quantized=quantized, cpu=SimpleNamespace(get_cpu_capability=lambda: "SVE256")
        )
    )
    assert runtime.portable_quantization(torch) and quantized.engine == "qnnpack"
    quantized.supported_engines = []
    with pytest.raises(RuntimeError, match="QNNPACK"):
        runtime.portable_quantization(torch)


def test_unsupported_target_rejected_before_download(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(builder, "fetch", lambda *_args, **_kwargs: pytest.fail("network"))
    for arch, cuda in (("aarch64", True), ("riscv64", False)):
        monkeypatch.setattr(builder.platform, "machine", lambda arch=arch: arch)
        with pytest.raises(RuntimeError):
            builder.build(tmp_path / "models", cuda)
        with pytest.raises(RuntimeError):
            build_runtime.build(tmp_path / "release", cuda=cuda)
    assert not list(tmp_path.iterdir())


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
    monkeypatch.setattr(sys, "platform", "linux")
    for arch, cuda, lock in (
        ("x86_64", True, "cu126.txt"),
        ("x86_64", False, "cpu.txt"),
        ("aarch64", False, "cpu-aarch64.txt"),
    ):
        monkeypatch.setattr(builder.platform, "machine", lambda arch=arch: arch)
        builder.install(tmp_path, cuda)
        cmd = calls[-1]
        assert cmd[cmd.index("--target") + 1] == str(tmp_path)
        assert "--require-hashes" in cmd and cmd[cmd.index("--only-binary") + 1] == ":all:"
        assert Path(cmd[-1]).name == lock
        if not cuda:
            wheels = Path(cmd[-1]).read_text().splitlines()[1:]
            assert len(wheels) == 2 and all(
                f"cp312-cp312-manylinux_2_28_{arch}.whl" in line for line in wheels
            )
        for file in (Path(cmd[-1]), builder.HERE / "common.txt"):
            for line in file.read_text().splitlines():
                if line != "-r common.txt":
                    assert re.fullmatch(
                        r"[^ ]+(?: @ https://[^ ]+)?(?: --hash=sha256:[0-9a-f]{64}){1,2}", line
                    )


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
