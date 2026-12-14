"""Synthetic PCM, a real stream socketpair and fake model backends (no device required)."""

from __future__ import annotations

import io
import json
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from modules.preprocessing.recording.runtime import ascend_engine as ae
from modules.preprocessing.recording.runtime import recognize as rr

START, END = "2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z"
TIMES = ("--started-at", START, "--ended-at", END)
SPEECH = ("--ear-stage", "speech")
AMBIENT = ("--ear-stage", "ambient")
POLICY = "0:8:192"


def wav(value=1):
    pcm = bytes([value, 0]) * rr.RATE
    header = rr.HEADER.pack(
        b"RIFF", len(pcm) + 36, b"WAVE", b"fmt ", 16, 1, 1, 16000, 32000, 2, 16, b"data", len(pcm)
    )
    return header + pcm


def frame(value):
    raw = wav(value)
    return f"{START} {END} {len(raw)}\n".encode() + raw


def call(engine, op, *args, data=b"", placement=ae.NPU):
    output = io.BytesIO()
    ae.handle(("recognize", op, placement, *args), io.BytesIO(data), output, engine)
    return output.getvalue()


@pytest.fixture
def pair(monkeypatch):
    loads = []
    cpu_thread = threading.local()

    def configure():
        cpu_thread.active = True

    torch = Mock(__version__="2.10.0+cpu", no_grad=nullcontext)
    torch.npu.device_count.return_value = 1
    torch.npu.get_device_name.return_value = "Ascend910B3"
    torch.npu.mem_get_info.return_value = (40 << 30, 64 << 30)
    modules = {
        "torch": torch,
        "torch_npu": SimpleNamespace(__version__="2.10.0"),
        "transformers": SimpleNamespace(__version__="5.14.1"),
    }

    def load(name):
        if getattr(cpu_thread, "active", False):
            assert name == "torch"
            return Mock(__version__="2.11.0+cpu")
        return modules[name]

    def moss(self, hf, **kwargs):
        assert hf is modules["transformers"]
        assert kwargs == {"dtype": torch.bfloat16, "attn_implementation": "eager"}
        assert self.device == "npu:0"
        self.model = SimpleNamespace(parameters=lambda: [SimpleNamespace(device=torch.npu)])
        torch.npu.type = "npu"
        loads.append("moss")

    def speaker(self, *, resident):
        assert resident
        loads.append("speaker")

    def panns(torch):
        loads.append("ambient")
        return lambda pcm: [("Wind", 0.0, 0.9)]

    def speech(self, pcm):
        if pcm[0] == 2:
            return "bad"
        if pcm[0] == 3:
            raise RuntimeError("private speech error")
        if pcm[0] == 4:
            stats = rr._ACTIVE.get()
            assert stats is not None
            stats.reason, stats.tokens = "token_limit", stats.budget
            raise rr.Incomplete
        return f"[0][S01]synthetic {pcm[0]}[1]"

    def embedding(self, pcm):
        if pcm[0] == 5:
            raise ValueError("private feature error")
        return [1.0] + [0.0] * 191

    monkeypatch.setattr(rr, "configure", configure)
    monkeypatch.setattr(ae, "import_module", load)
    monkeypatch.setattr(ae._Moss, "_load_moss", moss)
    monkeypatch.setattr(rr.Models, "speech", speech)
    monkeypatch.setattr(ae._CpuModels, "prepare_speaker_features", speaker)
    monkeypatch.setattr(ae._CpuModels, "embedding", embedding)
    monkeypatch.setattr(rr, "AmbientModel", panns)
    host, child = socket.socketpair()
    host.settimeout(5)
    child.settimeout(5)

    def cpu():
        with child, child.makefile("rb") as source, child.makefile("wb") as output:
            ae.cpu_main(source, output)

    with ThreadPoolExecutor(1) as executor:
        future = executor.submit(cpu)
        try:
            yield ae.Engine(host), loads, torch
        finally:
            host.close()
            future.result(timeout=6)


def test_independent_lazy_checks_and_reuse(pair):
    engine, loads, torch = pair
    assert call(engine, "--check", *AMBIENT, placement=ae.CPU) == b""
    assert loads == ["ambient"]
    ambient = call(engine, "--ear-placement", *AMBIENT, *TIMES, placement=ae.CPU, data=wav())
    assert json.loads(ambient)["ambient"][0]["original_label"] == "Wind"
    assert loads == ["ambient"]
    assert call(engine, "--check", *SPEECH) == call(engine, "--check") == b""
    torch.npu.set_device.assert_called_once_with(0)
    torch.npu.set_per_process_memory_fraction.assert_called_once_with(0.14, 0)
    for value in (6, 7):
        raw = call(engine, "--ear-placement", *SPEECH, *TIMES, data=wav(value))
        result = json.loads(raw)
        assert not raw.endswith(b"\n") and result["ambient"] == []
        assert result["speakers"][0]["embedding"]["shape"] == [192]
        segment = result["asr"]["segments"][0]
        assert segment["original_text"] == f"synthetic {value}"
        assert segment["model_version"] == "moss-e8681d68-bf16-v1-npu-cpu-cpu"
    assert loads == ["ambient", "moss", "speaker"]
    assert rr._ACTIVE.get() is None


def test_speech_does_not_load_ambient_and_preserves_failures(pair):
    engine, loads, _ = pair
    silent = json.loads(call(engine, "--ear-placement", *TIMES, POLICY, data=wav(0)))
    assert silent["generation"]["reason"] == "silence" and loads == []
    for code, exception in ((2, rr.Incomplete), (3, rr.InferenceFailure), (5, rr.InferenceFailure)):
        with pytest.raises(exception):
            call(engine, "--ear-placement", *SPEECH, *TIMES, data=wav(code))
    assert loads == ["moss", "speaker"]
    result = json.loads(call(engine, "--ear-placement", *SPEECH, *TIMES, POLICY, data=wav(4)))
    assert result["status"] == "partial" and result["generation"]["tokens"] == 192
    assert result["generation"]["reason"] == "token_limit"


def test_session_overlaps_cpu_with_next_window_without_mixing_failures(pair, monkeypatch):
    engine, loads, _ = pair
    cpu_started, second = threading.Event(), threading.Event()
    speech = ae._Moss.speech
    embedding = ae._CpuModels.embedding

    def overlap(self, pcm):
        if pcm[0] == 1:
            cpu_started.set()
            assert second.wait(3)
        return embedding(self, pcm)

    def infer(self, pcm):
        if pcm[0] == 2:
            assert cpu_started.wait(3)
            second.set()
        return speech(self, pcm)

    monkeypatch.setattr(ae._CpuModels, "embedding", overlap)
    monkeypatch.setattr(ae._Moss, "speech", infer)
    data = b"".join(frame(n) for n in [1, 2, 3, 4, 5, 0, 6])
    raw = call(engine, "--session", POLICY, data=data)
    assert raw.endswith(b"\n") and b"private" not in raw
    rows = [json.loads(line) for line in raw.splitlines()]
    assert [row["status"] for row in rows] == [
        "complete",
        "partial",
        "failed",
        "partial",
        "failed",
        "complete",
        "complete",
    ]
    assert [row["generation"]["reason"] for row in rows] == [
        "eos",
        "invalid_output",
        "inference_error",
        "token_limit",
        "inference_error",
        "silence",
        "eos",
    ]
    assert rows[0]["ambient"][0]["original_label"] == "Wind"
    assert rows[5]["asr"]["segments"] == []
    assert rows[-1]["asr"]["segments"][0]["original_text"] == "synthetic 6"
    assert loads == ["moss", "speaker", "ambient"]


@pytest.mark.parametrize("bad", ["version", "count", "name", "memory"])
def test_no_cpu_fallback(pair, bad):
    engine, loads, torch = pair
    if bad == "version":
        torch.__version__ = "2.11.0+cpu"
    elif bad == "count":
        torch.npu.device_count.return_value = 2
    elif bad == "name":
        torch.npu.get_device_name.return_value = "unknown"
    else:
        torch.npu.mem_get_info.return_value = (16 << 30, 64 << 30)
    with pytest.raises(ae.ChannelError):
        call(engine, "--check", *SPEECH)
    assert not loads


def test_failed_load_requires_a_fresh_process_pair(pair, monkeypatch):
    replacement, _, torch = pair
    left, right = socket.socketpair()
    with left, right, monkeypatch.context() as fault:
        broken = ae.Engine(left)
        fault.setattr(ae._Moss, "_load_moss", Mock(side_effect=RuntimeError("private")))
        for _ in range(2):
            with pytest.raises(ae.ChannelError) as error:
                call(broken, "--check", *SPEECH)
            assert not str(error.value)
        assert left.fileno() == -1 and broken._model is None
        torch.set_num_interop_threads.assert_called_once_with(1)
    assert call(replacement, "--check", *SPEECH) == b""


def test_generation_cache_is_discarded_on_every_window(pair, monkeypatch):
    engine, _, _ = pair
    base = rr.Models.speech

    def cached(self, pcm):
        assert not hasattr(self.model, "_cache")
        self.model._cache = pcm
        return base(self, pcm)

    monkeypatch.setattr(rr.Models, "speech", cached)
    rows = call(engine, "--session", *SPEECH, data=frame(1) + frame(4) + frame(3) + frame(6))
    assert [json.loads(line)["status"] for line in rows.splitlines()] == [
        "complete",
        "partial",
        "failed",
        "complete",
    ]
    assert not hasattr(engine.models(ae.NPU).model, "_cache")
    with pytest.raises(rr.InferenceFailure):
        call(engine, "--ear-placement", *SPEECH, *TIMES, data=wav(3))
    assert not hasattr(engine.models(ae.NPU).model, "_cache")


def test_fail_closed_on_bad_requests(pair):
    engine, loads, _ = pair
    for op, placement, args, data in [
        ("--check", ae.NPU, (), b"not empty"),
        ("--check", ae.NPU, AMBIENT, b""),
        ("--check", ae.CPU, SPEECH, b""),
        ("--check", "cuda-cpu-cpu", (), b""),
        ("--check", ae.NPU, (POLICY,), b""),
        ("--session", ae.CPU, AMBIENT, b""),
        ("--session", ae.NPU, ("1:8:4096",), b""),
        ("--ear-placement", ae.CPU, (*AMBIENT, *TIMES, POLICY), wav()),
        ("--ear-placement", ae.NPU, TIMES, wav() + b"x"),
        ("--ear-placement", ae.NPU, TIMES, bytes(rr.LIMIT + 1)),
    ]:
        with pytest.raises(ValueError):
            call(engine, op, *args, data=data, placement=placement)
    assert not loads


def test_unframed_or_truncated_cpu_data_cannot_cross_requests():
    for wire in [
        b"A",
        ae._FRAME.pack(b"A", ae._PCM + 1),
        ae._FRAME.pack(b"S", 32),
        ae._FRAME.pack(b"A", 1) + b"x",
        ae._FRAME.pack(b"X", 0),
    ]:
        with pytest.raises(ae.ChannelError):
            ae._cpu_step(io.BytesIO(wire), io.BytesIO(), Mock())
    left, right = socket.socketpair()
    with left, right:
        right.sendall(ae._FRAME.pack(b"A", rr.REPLY_LIMIT + 1))
        with pytest.raises(ae.ChannelError):
            call(ae.Engine(left), "--check", *AMBIENT, placement=ae.CPU)
        assert left.fileno() == -1


def test_session_channel_errors_are_not_splittable(pair, monkeypatch):
    engine, _, _ = pair

    def disconnected(self, pcm):
        raise ae.ChannelError

    monkeypatch.setattr(ae._Moss, "embedding", disconnected)
    with pytest.raises(ae.ChannelError):
        call(engine, "--session", *SPEECH, POLICY, data=frame(1))


def test_session_bounds(pair, monkeypatch):
    engine, _, _ = pair
    monkeypatch.setattr(ae, "_SESSION_LIMIT", len(frame(1)) - 1)
    with pytest.raises(ValueError):
        call(engine, "--session", *SPEECH, data=frame(1))
    with pytest.raises(ValueError):
        call(engine, "--session", *SPEECH, data=frame(1)[:-1])
