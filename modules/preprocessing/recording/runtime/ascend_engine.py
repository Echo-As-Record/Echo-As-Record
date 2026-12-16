"""Resident, single-client Ascend inference. Process setup and deadlines belong to the broker.

Only the host interpreter sees the NPU stack. The bundled CPU peer receives bounded PCM,
never text, filenames, account identifiers, Python objects or device instructions.
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import socket
import struct
from collections.abc import Callable
from contextlib import suppress
from importlib import import_module
from threading import Lock
from typing import TYPE_CHECKING, Any, BinaryIO, cast

if TYPE_CHECKING or __package__:
    from . import recognize as rr
else:
    rr = import_module("recognize")

ChannelError = rr.ChannelError
NPU = "npu-cpu-cpu"
CPU = "cpu-cpu-cpu"
_FRAME = struct.Struct("!cI")
_PCM = rr.LIMIT - rr.HEADER.size
_SESSION_LIMIT = 128 << 20


def _read(stream: BinaryIO, size: int) -> bytes:
    """At most size bytes, stopping at EOF, including on an unbuffered pipe."""
    data = bytearray()
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


def _write(stream: BinaryIO, data: bytes) -> None:
    view = memoryview(data)
    while view:
        count = stream.write(view)
        if not count:
            raise BrokenPipeError
        view = view[count:]
    stream.flush()


def _receive(source: BinaryIO, limit: int) -> tuple[bytes, bytes] | None:
    header = _read(source, _FRAME.size)
    if not header:
        return None
    if len(header) != _FRAME.size:
        raise ChannelError
    kind, size = _FRAME.unpack(header)
    if size > limit:
        raise ChannelError
    data = _read(source, size)
    if len(data) != size:
        raise ChannelError
    return kind, data


class _CpuModels(rr.Models):
    """Only immutable feature weights live across requests, never the ASR model."""

    def __init__(self) -> None:
        self.device = "cpu"
        self.torch = import_module("torch")
        if self.torch.__version__ != "2.11.0+cpu":
            raise RuntimeError("unexpected bundled torch")
        self.torch.set_num_threads(2)
        self.torch.set_num_interop_threads(1)
        self.torch.set_grad_enabled(False)
        self.speaker_ready = False
        self.ambient_ready = False

    def execute(self, op: bytes, pcm: bytes) -> Any:
        if op == b"S":
            if not self.speaker_ready:
                self.prepare_speaker_features(resident=True)
                self.speaker_ready = True
            return self.embedding(pcm) if pcm else None
        if not self.ambient_ready:
            self.ambient_model = rr.AmbientModel(self.torch)
            self.ambient_ready = True
        return self.ambient(pcm) if pcm else None


def _cpu_step(source: BinaryIO, output: BinaryIO, models: _CpuModels) -> bool:
    # Keep PCM and results in a call frame that is gone *before* blocking on the next read.
    message = _receive(source, _PCM)
    if message is None:
        return False
    op, pcm = message
    minimum = {b"A": rr.RATE, b"S": 2 * rr.RATE}.get(op)
    if minimum is None or (pcm and (len(pcm) < minimum or len(pcm) % 2)):
        raise ChannelError
    try:
        data = json.dumps(models.execute(op, pcm), allow_nan=False, separators=(",", ":")).encode()
        if len(data) > rr.REPLY_LIMIT:
            raise ValueError
        reply = _FRAME.pack(op, len(data)) + data
    except Exception:
        # Never write exception text, traceback, or a partial feature result on this stream.
        reply = _FRAME.pack(b"!", 0)
    _write(output, reply)
    return True


def cpu_main(source: BinaryIO, output: BinaryIO) -> None:
    """Run in the CPU jail with stdin/stdout already isolated by the launcher."""
    rr.configure()
    models = _CpuModels()
    while _cpu_step(source, output, models):
        pass


def _valid(op: bytes, pcm: bytes, value: Any) -> bool:
    if not pcm:
        return value is None
    if not isinstance(value, list):
        return False
    if op == b"S":
        return len(value) == 192 and all(type(x) is float and math.isfinite(x) for x in value)
    return len(value) <= 1024 and all(
        isinstance(event, list)
        and len(event) == 3
        and isinstance(event[0], str)
        and type(event[1]) in (float, int)
        and type(event[2]) in (float, int)
        and 0 <= event[1] < event[2] <= len(pcm) / (2 * rr.RATE) + 0.011
        for event in value
    )


class _Cpu:
    def __init__(self, channel: socket.socket):
        self.channel = channel

    def call(self, op: bytes, pcm: bytes = b"") -> Any:
        if len(pcm) > _PCM:
            raise ValueError
        try:
            self.channel.sendall(_FRAME.pack(op, len(pcm)) + pcm)
            with self.channel.makefile("rb", buffering=0) as reader:
                message = _receive(cast(BinaryIO, reader), rr.REPLY_LIMIT)
            if message is None:
                raise ChannelError
            kind, data = message
            if kind == b"!" and not data:
                raise rr.InferenceFailure
            if kind != op:
                raise ChannelError
            value = json.loads(data)
            if not _valid(op, pcm, value):
                raise ChannelError
            return value
        except rr.InferenceFailure:
            raise
        except Exception:
            self.channel.close()
            raise ChannelError from None


def _parse_cpulist(spec: str) -> set[int]:
    cpus: set[int] = set()
    for part in spec.strip().split(","):
        if not part:
            continue
        if "-" in part:
            lo_s, hi_s = part.split("-", 1)
            lo, hi = int(lo_s), int(hi_s)
            if 0 <= lo <= hi <= 4096:
                cpus.update(range(lo, hi + 1))
        else:
            val = int(part)
            if 0 <= val <= 4096:
                cpus.add(val)
    return cpus


def _dcmi_local_cpus() -> set[int]:
    try:
        dcmi = ctypes.CDLL("/usr/local/dcmi/libdcmi.so")
        if dcmi.dcmi_init() != 0:
            return set()
        count = ctypes.c_int()
        cards = (ctypes.c_int * 16)()
        if dcmi.dcmi_get_card_list(ctypes.byref(count), cards, 16) != 0 or count.value != 1:
            return set()
        buf = ctypes.create_string_buffer(256)
        size = ctypes.c_int(256)
        if dcmi.dcmi_get_affinity_cpu_info_by_device_id(cards[0], 0, buf, ctypes.byref(size)) != 0:
            return set()
        return _parse_cpulist(buf.value.decode("ascii", errors="ignore"))
    except Exception:
        return set()


def _pin_npu_worker_cpus(width: int = 4) -> None:
    with suppress(Exception):
        slot = max(0, int(os.environ.get("EAR_WORKER_SLOT", "0")))
        allowed = os.sched_getaffinity(0)
        local = sorted(allowed & _dcmi_local_cpus())
        pool = local if len(local) >= width else sorted(allowed)
        if len(pool) >= width:
            groups = len(pool) // width
            base = (slot % groups) * width
            os.sched_setaffinity(0, set(pool[base : base + width]))


class _Moss(rr.Models):
    def __init__(self, cpu: _Cpu):
        self.cpu = cpu
        _pin_npu_worker_cpus(4)
        self.torch = torch = import_module("torch")
        extension = import_module("torch_npu")
        hf = import_module("transformers")
        if (
            torch.__version__ != "2.10.0+cpu"
            or extension.__version__ != "2.10.0"
            or hf.__version__ != "5.14.1"
            or torch.npu.device_count() != 1
            or torch.npu.get_device_name(0) != "Ascend910B3"
        ):
            raise RuntimeError("unsupported Ascend stack")
        torch.set_num_threads(4)
        torch.set_num_interop_threads(1)
        torch.set_grad_enabled(False)
        torch.npu.set_device(0)
        if hasattr(torch.npu, "set_compile_mode"):
            torch.npu.set_compile_mode(jit_compile=False)
        torch.npu.set_per_process_memory_fraction(0.14, 0)
        free, total = torch.npu.mem_get_info(0)
        if not 16 * 2**30 < free <= total:
            raise RuntimeError("insufficient NPU memory")
        self.device = "npu:0"
        self._load_moss(hf, dtype=torch.bfloat16, attn_implementation="eager")
        torch.npu.synchronize()
        if not all(p.device.type == "npu" for p in self.model.parameters()):
            raise RuntimeError("unexpected model placement")

    def speech(self, pcm: bytes) -> str:
        try:
            return super().speech(pcm)
        finally:
            # Transformers may attach a generation KV cache to the resident model.
            # Keep the weights, never the previous window's keys/values, even on failure.
            vars(self.model).pop("_cache", None)

    def prepare_speaker_features(self, *, resident: bool = False) -> None:
        self.cpu.call(b"S")

    def prepare_features(self, *, resident: bool = False) -> None:
        self.prepare_speaker_features()
        self.cpu.call(b"A")

    def embedding(self, pcm: bytes) -> list[float]:
        return self.cpu.call(b"S", pcm)

    def ambient(self, pcm: bytes) -> list[tuple[str, float, float]]:
        return self.cpu.call(b"A", pcm)


class Engine:
    """One resident model pair. The broker must discard the pair on ChannelError or timeout."""

    def __init__(
        self,
        cpu: socket.socket,
        *,
        on_warm: Callable[[], None] | None = None,
    ):
        self._lock = Lock()
        self.cpu = _Cpu(cpu)
        self._model: _Moss | None = None
        self._on_warm = on_warm
        self._warm_notified = False

    def models(self, placement: str) -> _Moss:
        if placement != NPU:
            raise ValueError
        if self.cpu.channel.fileno() < 0:
            raise ChannelError
        if self._model is None:
            try:
                self._model = _Moss(self.cpu)
                if self._on_warm is not None and not self._warm_notified:
                    self._on_warm()
                    self._warm_notified = True
            except Exception:
                # Interop threads can only be set once per process. Never retry a
                # half-initialized NPU runtime; the broker will rebuild the pair.
                self.cpu.channel.close()
                raise ChannelError from None
        return self._model


class _Session:
    """Bound both directions independently, without buffering a whole session."""

    def __init__(self, source: BinaryIO, output: BinaryIO):
        self.source, self.output = source, output
        self.remaining_in = self.remaining_out = _SESSION_LIMIT

    def readline(self, size: int) -> bytes:
        line = self.source.readline(size)
        self.remaining_in -= len(line)
        if self.remaining_in < 0:
            raise ValueError
        return line

    def read(self, size: int) -> bytes:
        if size > self.remaining_in:
            raise ValueError
        self.remaining_in -= size
        return _read(self.source, size)

    def write(self, data: bytes) -> int:
        if len(data) > self.remaining_out:
            raise ValueError
        self.remaining_out -= len(data)
        _write(self.output, data)
        return len(data)

    def flush(self) -> None:
        self.output.flush()


def handle(argv: tuple[str, ...], source: BinaryIO, output: BinaryIO, engine: Engine) -> None:
    """One authenticated broker stream, through EOF. Never accept a path or fall back to CPU."""
    if not 3 <= len(argv) <= 10 or argv[0] != "recognize" or any(len(x) > 64 for x in argv):
        raise ValueError
    op, placement = argv[1:3]
    rest = argv[3:]
    stage = None
    if rest[:1] == ("--ear-stage",):
        if len(rest) < 2 or rest[1] not in ("ambient", "speech"):
            raise ValueError
        stage, rest = rest[1], rest[2:]
    ambient = stage == "ambient"
    if placement != (CPU if ambient else NPU):
        raise ValueError
    with engine._lock:
        if op == "--check":
            if rest or source.read(1):
                raise ValueError
            if ambient:
                engine.cpu.call(b"A")
            elif stage == "speech":
                engine.models(placement).prepare_speaker_features()
            else:
                engine.models(placement).prepare_features()
            return
        policy = None
        if not ambient and len(rest) in (1, 5):
            policy = rr.TokenPolicy.parse(rest[-1])
            rest = rest[:-1]
        if op == "--session" and not ambient and not rest:
            stream = cast(BinaryIO, _Session(source, output))
            rr.session(
                stream, stream, placement, engine.models, policy=policy, speech_only=bool(stage)
            )
            return
        if op != "--ear-placement" or len(rest) != 4 or rest[::2] != ("--started-at", "--ended-at"):
            raise ValueError
        audio = rr.Audio.parse(_read(source, rr.LIMIT + 1), rest[1], rest[3])
        if ambient:
            events = []
            if audio.pcm.strip(b"\0"):
                events = rr.ambient_records(audio, lambda pcm: engine.cpu.call(b"A", pcm))
            result = {"status": "complete", "ambient": events}
        else:
            result = rr.recognize(
                audio, placement, engine.models, policy=policy, speech_only=bool(stage)
            )
        wire = json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
        if len(wire) > rr.REPLY_LIMIT:
            raise ValueError
        _write(output, wire)
