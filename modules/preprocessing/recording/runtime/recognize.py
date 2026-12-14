"""One private recording per process; one reply per normalized window. Not a sandbox.

Launch with CPython 3.12 -I -S -B, read-only bundle, network denied and fresh
private scratch as cwd. Dependency imports are deliberately lazy and bundle-only.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import struct
import sys
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path
from time import monotonic_ns
from typing import Any, BinaryIO

ROOT = Path(__file__).resolve().parent
RATE = 16000
LIMIT = RATE * 30 * 2 + 44
REPLY_LIMIT = 4 * 1024 * 1024
PLACEMENTS = ("cpu-cpu-cpu", "cuda-cpu-cpu")
HEADER = struct.Struct("<4sI4s4sIHHIIHH4sI")
PROMPT = (
    "请将音频转写为文本，每一段需以起始时间戳和说话人编号"
    "（[S01]、[S02]、[S03]…）开头，正文为对应的语音内容，"
    "并在段末标注结束时间戳，以清晰标明该段语音范围。"
)


class InferenceFailure(Exception):
    """Single-window inference failed after model initialization."""


class Incomplete(Exception):
    """A partial transcript must not be published as silence or a complete result."""


class ChannelError(Exception):
    """A lost feature peer is not a splittable recognition failure."""


@dataclass(frozen=True)
class TokenPolicy:
    dynamic: bool = True
    per_second: int = 32
    maximum: int = 2048

    @classmethod
    def parse(cls, value: str) -> TokenPolicy:
        fields = re.fullmatch(r"([01]):([1-9][0-9]{0,2}):([1-9][0-9]{2,3})", value)
        if not fields:
            raise ValueError
        dynamic, rate, maximum = map(int, fields.groups())
        if not 8 <= rate <= 128 or not 128 <= maximum <= 2048:
            raise ValueError
        return cls(bool(dynamic), rate, maximum)

    def budget(self, frames: int) -> int:
        if not self.dynamic:
            return self.maximum
        return min(self.maximum, max(128, 64 + (self.per_second * frames + RATE - 1) // RATE))


@dataclass
class Generation:
    budget: int
    tokens: int | None = None
    elapsed_ms: int = 0
    reason: str = "inference_error"


# Preserve the speech(pcm) provider interface. Only the synchronous MOSS call
# sees this context; each queued feature job receives its own window explicitly.
_ACTIVE: ContextVar[Generation | None] = ContextVar("window_generation", default=None)


@dataclass(frozen=True)
class Audio:
    pcm: bytes
    start: datetime
    end: datetime

    @classmethod
    def parse(cls, raw: bytes, start: str, end: str) -> Audio:
        # RecognitionProcess removes all metadata before handing us this exact header.
        size = len(raw) - HEADER.size
        # Half-second subwindows are real samples, never pad them to a full second.
        if not RATE <= size <= LIMIT - HEADER.size or size % 2:
            raise ValueError
        if HEADER.unpack_from(raw) != (
            b"RIFF",
            size + 36,
            b"WAVE",
            b"fmt ",
            16,
            1,
            1,
            RATE,
            RATE * 2,
            2,
            16,
            b"data",
            size,
        ):
            raise ValueError
        if not all(
            re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z", x) for x in (start, end)
        ):
            raise ValueError
        left, right = datetime.fromisoformat(start), datetime.fromisoformat(end)
        actual = left + timedelta(microseconds=round((size // 2) * 1000000 / RATE))
        if abs(right - actual) > timedelta(milliseconds=1):
            raise ValueError
        return cls(raw[44:], left, min(right, actual))

    def span(self, begin: float, end: float) -> dict[str, str]:
        start = self.start + timedelta(seconds=begin)
        stop = min(self.start + timedelta(seconds=end), self.end)
        if not self.start <= start < stop:
            raise ValueError
        return {"started_at": iso(start), "ended_at": iso(stop)}


def iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class Turn:
    start: float
    end: float
    speaker: str
    text: str


# MOSS uses decimal seconds. An internal bracketed number is ordinary transcript
# text unless followed by the end of the string or the next turn header.
_TIME = r"\[([0-9]{1,6}(?:\.[0-9]{1,6})?)\]"
_START = _TIME + r"\[(S[0-9]{1,4})\]"
_TURN = re.compile(_START + r"(.*?)" + _TIME + r"\s*(?=\Z|" + _START + ")", re.S)


def turns(text: str, duration: float) -> list[Turn]:
    text = text.strip()
    rows: list[Turn] = []
    offset = 0
    while offset < len(text):
        match = _TURN.match(text, offset)
        if not match or len(rows) >= 1024:
            raise Incomplete
        begin, speaker, words, end = match.group(1, 2, 3, 4)
        words = words.strip()
        if not words or len(words) > 16384 or "\0" in words or re.search(_START, words):
            raise Incomplete
        if not 0 <= float(begin) < min(float(end), duration) or float(end) > duration + 0.001:
            raise Incomplete
        rows.append(Turn(float(begin), min(float(end), duration), speaker, words))
        offset = match.end()
    return rows


def configure() -> None:
    if not sys.flags.isolated or not sys.flags.no_site or sys.version_info[:2] != (3, 12):
        raise RuntimeError
    if os.environ.get("EAR_CHROOT_CPU") == "1":
        # The pinned c10 CPU generator otherwise opens /dev/urandom. Resolve
        # only its seed function from the sealed jail before the first import.
        import ctypes

        ctypes.CDLL(str(ROOT / "torch_entropy.so"), mode=ctypes.RTLD_GLOBAL)
    scratch = str(Path.cwd())
    os.environ.clear()
    for key in (
        "HOME",
        "TMPDIR",
        "XDG_CACHE_HOME",
        "HF_HOME",
        "NUMBA_CACHE_DIR",
        "TORCHINDUCTOR_CACHE_DIR",
        "MPLCONFIGDIR",
    ):
        os.environ[key] = scratch
    os.environ.update(
        HF_HUB_OFFLINE="1",
        HF_HUB_DISABLE_TELEMETRY="1",
        TRANSFORMERS_OFFLINE="1",
        TOKENIZERS_PARALLELISM="false",
        MPLBACKEND="Agg",
        OMP_NUM_THREADS="2",
        OPENBLAS_NUM_THREADS="1",
        MKL_NUM_THREADS="2",
        NUMBA_NUM_THREADS="1",
    )
    sys.path.append(str(ROOT / "packages"))
    # panns-inference tries to fetch a label CSV on import if this file is missing.
    labels = Path(scratch) / "panns_data"
    labels.mkdir(mode=0o700)
    shutil.copyfile(ROOT / "models/class_labels_indices.csv", labels / "class_labels_indices.csv")


class AmbientModel:
    """PaNNs inference for a verified PCM window, independent of speech and ECAPA."""

    def __init__(self, torch):
        self.torch = torch
        models = ROOT / "models"
        self.labels = import_module("panns_inference.config").labels
        if len(self.labels) != 527:
            raise ValueError
        self.detector = (
            import_module("panns_inference.models")
            .Cnn14_DecisionLevelMax(
                sample_rate=32000,
                window_size=1024,
                hop_size=320,
                mel_bins=64,
                fmin=50,
                fmax=14000,
                classes_num=527,
            )
            .eval()
        )
        self.detector.load_state_dict(
            torch.load(models / "panns.pth", map_location="cpu", weights_only=True)["model"]
        )
        self.resample = import_module("torchaudio.functional").resample

    def __call__(self, pcm: bytes) -> list[tuple[str, float, float]]:
        samples = self.resample(
            self.torch.frombuffer(bytearray(pcm), dtype=self.torch.int16).float() / 32768,
            RATE,
            32000,
        )
        frames = self.detector(samples[None, :])["framewise_output"][0]
        if frames.shape != (len(pcm) // 320 + 1, 527) or not frames.isfinite().all():
            raise ValueError
        # 10 ms frames, threshold 0.5. Record contiguous runs >= 200 ms, not
        # every local peak. Never invent an event for an unclassified window.
        active = frames >= 0.5
        edges = self.torch.diff(self.torch.nn.functional.pad(active, (0, 0, 1, 1)), dim=0)
        result = []
        for index in active.any(dim=0).nonzero().flatten().tolist():
            boundaries = edges[:, index].nonzero().flatten().tolist()
            for left, right in zip(boundaries[::2], boundaries[1::2], strict=True):
                if right - left >= 20:
                    result.append((self.labels[index], left / 100, right / 100))
        return result


def portable_quantization(torch: Any) -> bool:
    # ARM capability strings (including SVE) are not an x86 instruction-set
    # guarantee. Use the pinned CPU wheel's baseline backend or fail preflight.
    if os.uname().machine != "aarch64" and torch.backends.cpu.get_cpu_capability() != "DEFAULT":
        return False
    quantized = torch.backends.quantized
    if "qnnpack" not in quantized.supported_engines:
        raise RuntimeError("QNNPACK required for portable CPU inference")
    quantized.engine = "qnnpack"
    return True


class Models:
    def __init__(self, placement: str):
        torch = self.torch = import_module("torch")
        torch.set_num_threads(2)
        torch.set_num_interop_threads(1)
        torch.set_grad_enabled(False)
        self.device = placement.split("-")[0]
        self.portable_int8 = self.device == "cpu" and portable_quantization(torch)
        if self.device == "cuda" and not torch.cuda.is_available():
            raise RuntimeError
        self._load_moss(import_module("transformers"), dtype=torch.float32)
        if self.device == "cpu":
            # Keep the acoustic encoder in FP32. Re-reading a float32 decoder and
            # its tied 152k output vocabulary for every token thrashes small hosts.
            # Quantize both, not the input embedding or unrelated feature models.
            q = torch.ao.quantization
            self.model.lm_head = q.quantize_dynamic(
                torch.nn.Sequential(self.model.lm_head),
                {torch.nn.Linear},
                dtype=torch.qint8,
                inplace=True,
            )[0]
            q.quantize_dynamic(
                self.model.model.language_model, {torch.nn.Linear}, dtype=torch.qint8, inplace=True
            )

    def _load_moss(self, hf: Any, **options: Any) -> None:
        # The local snapshot includes three hash-locked Apache-2.0 Python modules.
        path = str(ROOT / "models/moss")
        self.processor = hf.AutoProcessor.from_pretrained(
            path, local_files_only=True, trust_remote_code=True
        )
        self.model = (
            hf.AutoModelForCausalLM.from_pretrained(
                path, local_files_only=True, trust_remote_code=True, use_safetensors=True, **options
            )
            .to(self.device)
            .eval()
        )

    def prepare_features(self, *, resident: bool = False) -> None:
        self.prepare_speaker_features(resident=resident)
        self.ambient_model = AmbientModel(self.torch)

    def prepare_speaker_features(self, *, resident: bool = False) -> None:
        torch = self.torch
        if not resident:
            # Retain the smaller one-shot memory footprint outside a session.
            del self.model, self.processor
            if self.device == "cuda":
                torch.cuda.empty_cache()
        models = ROOT / "models"
        # Reconstruct only the embedding path from SpeechBrain's official profile;
        # no executable HyperPyYAML, downloads, or speaker classification head.
        self.fbank = import_module("speechbrain.lobes.features").Fbank(n_mels=80)
        self.normalizer = import_module("speechbrain.processing.features").InputNormalization(
            norm_type="sentence", std_norm=False
        )
        self.encoder = (
            import_module("speechbrain.lobes.models.ECAPA_TDNN")
            .ECAPA_TDNN(
                input_size=80,
                channels=[1024, 1024, 1024, 1024, 3072],
                kernel_sizes=[5, 3, 3, 3, 1],
                dilations=[1, 2, 3, 4, 1],
                attention_channels=128,
                lin_neurons=192,
            )
            .eval()
        )
        self.encoder.load_state_dict(
            torch.load(models / "ecapa.ckpt", map_location="cpu", weights_only=True)
        )

    def samples(self, pcm: bytes) -> Any:
        return self.torch.frombuffer(bytearray(pcm), dtype=self.torch.int16).float() / 32768

    def speech(self, pcm: bytes) -> str:
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "audio", "audio": "window.wav"},
                    {"type": "text", "text": PROMPT},
                ],
            }
        ]
        prompt = self.processor.apply_chat_template(
            messages, tokenize=False, add_generation_prompt=True
        )
        inputs = self.processor(text=prompt, audio=[self.samples(pcm)], return_tensors="pt")
        inputs = inputs.to(self.device)
        stats = _ACTIVE.get() or Generation(TokenPolicy().budget(len(pcm) // 2))
        start = monotonic_ns()
        try:
            ids = self.model.generate(**inputs, max_new_tokens=stats.budget, do_sample=False)
            new = ids[0, inputs["input_ids"].shape[1] :]
            stats.tokens = int(new.numel())
            if not stats.tokens or new[-1].item() != self.model.generation_config.eos_token_id:
                stats.reason = "token_limit" if stats.tokens == stats.budget else "invalid_output"
                raise Incomplete
        finally:
            stats.elapsed_ms = (monotonic_ns() - start) // 1_000_000
        return self.processor.tokenizer.decode(new, skip_special_tokens=True)

    def embedding(self, pcm: bytes) -> list[float]:
        features = self.fbank(self.samples(pcm)[None, :])
        normalized = self.normalizer(features, self.torch.ones(1))
        vector = self.encoder(normalized).flatten().float()
        return (vector / vector.norm()).tolist()

    def ambient(self, pcm: bytes) -> list[tuple[str, float, float]]:
        return self.ambient_model(pcm)


def _speech(audio: Audio, models: Models, stats: Generation) -> list[Turn]:
    token = _ACTIVE.set(stats)
    try:
        rows = turns(models.speech(audio.pcm), (audio.end - audio.start).total_seconds())
        stats.reason = "eos"
        return rows
    finally:
        _ACTIVE.reset(token)


def _failure(stats: Generation, exc: Exception) -> dict[str, Any]:
    if isinstance(exc, Incomplete):
        if stats.reason != "token_limit":
            stats.reason = "invalid_output"
        return {"status": "partial"}
    stats.reason = "inference_error"
    return {"status": "failed"}


def _generation(audio: Audio, policy: TokenPolicy | None) -> Generation:
    return Generation((policy or TokenPolicy()).budget(len(audio.pcm) // 2))


def _one(
    audio: Audio, placement: str, factory, stats: Generation, *, speech_only: bool = False
) -> dict[str, Any]:
    if not audio.pcm.strip(b"\0"):
        stats.reason, stats.tokens = "silence", 0
        return _features(audio, placement, None, [])
    models = factory(placement)
    try:
        rows = _speech(audio, models, stats)
    except Incomplete:
        raise
    except Exception as exc:
        raise InferenceFailure from exc
    if speech_only:
        models.prepare_speaker_features()
    else:
        models.prepare_features()
    try:
        return _features(audio, placement, models, rows, include_ambient=not speech_only)
    except (Incomplete, ChannelError):
        raise
    except Exception as exc:
        raise InferenceFailure from exc


def recognize(
    audio: Audio,
    placement: str,
    factory: Callable[[str], Models] = Models,
    *,
    policy: TokenPolicy | None = None,
    speech_only: bool = False,
) -> dict[str, Any]:
    stats = _generation(audio, policy)
    try:
        result = _one(audio, placement, factory, stats, speech_only=speech_only)
    except (Incomplete, InferenceFailure) as exc:
        if policy is None:
            raise
        result = _failure(stats, exc)
    if policy is not None:
        result["generation"] = asdict(stats)
    return result


def _features(
    audio: Audio,
    placement: str,
    models: Models | None,
    rows: list[Turn],
    *,
    include_ambient: bool = True,
) -> dict[str, Any]:
    segments, speakers, ambient = [], [], []
    chunks = []
    result = {
        "status": "complete",
        "asr": {"status": "complete", "chunks": chunks, "segments": segments},
        "speakers": speakers,
        "ambient": ambient,
    }
    if models is None:
        return result
    precision = "int8-decoder" if placement.startswith("cpu-") else "fp32"
    if placement == "npu-cpu-cpu":
        precision = "bf16"
    elif getattr(models, "portable_int8", False):
        precision = "int8-qnnpack"
    version = f"moss-e8681d68-{precision}-v1-{placement}"
    chunks.append(
        {
            "audio_chunk_id": "window",
            "started_at": iso(audio.start),
            "ended_at": iso(audio.end),
            "model_version": version,
        }
    )
    groups: dict[str, list[int]] = defaultdict(list)
    for i, row in enumerate(rows):
        overlap = any(
            other is not row and row.start < other.end and other.start < row.end for other in rows
        )
        groups[row.speaker].append(i)
        segments.append(
            {
                **audio.span(row.start, row.end),
                "audio_chunk_id": "window",
                "diarization_scope_id": "window",
                "local_speaker_id": row.speaker,
                "model_version": version,
                "original_text": row.text,
                "speech_segment_id": f"s{i}",
                "language": None,
                "overlap": overlap,
            }
        )
    for speaker, indices in groups.items():
        selected = [i for i in indices if not segments[i]["overlap"]]
        speech = b"".join(
            audio.pcm[2 * round(rows[i].start * RATE) : 2 * round(rows[i].end * RATE)]
            for i in sorted(selected, key=lambda i: rows[i].start)
        )
        embedding = quality = None
        if len(speech) >= 2 * RATE and speech.strip(b"\0"):
            values = models.embedding(speech)
            if len(values) != 192 or not math.isclose(math.hypot(*values), 1, abs_tol=1e-5):
                raise ValueError
            embedding = {
                "model_version": "ecapa-0f99f2d0-fp32-v1",
                "shape": [192],
                "dtype": "float32",
                "values": values,
                "provenance": {
                    "speech_segment_ids": [f"s{i}" for i in selected],
                    "preprocessing": "ear-speaker-concat-pcm16-mono16k-v1",
                    "normalization": "l2",
                },
            }
            # Duration proxy for usable speech, not a speaker identity confidence.
            quality = min(1.0, len(speech) / (2 * RATE * 5))
        speakers.append(
            {
                "resolution_id": f"r-{speaker}",
                "diarization_scope_id": "window",
                "local_speaker_id": speaker,
                "evidence_segment_ids": [f"s{i}" for i in indices],
                "embedding": embedding,
                "sample_quality": quality,
            }
        )
    if include_ambient:
        ambient.extend(ambient_records(audio, models.ambient))
    return result


def ambient_records(audio: Audio, infer) -> list[dict[str, Any]]:
    """Convert independent environment inference to the existing event wire format."""
    ambient = []
    for i, (label, begin, end) in enumerate(infer(audio.pcm)):
        if i >= 1024:
            raise ValueError
        ambient.append(
            {
                **audio.span(begin, end),
                "audio_event_id": f"a{i}",
                "original_label": label,
                "taxonomy": "audioset-527",
                "model_version": "panns-decisionmax-dd3b4043-v1",
            }
        )
    return ambient


def _request(stream: BinaryIO) -> Audio | None:
    line = stream.readline(129)
    if not line:
        return None
    frame = re.fullmatch(rb"([!-~]{1,27}) ([!-~]{1,27}) ([1-9][0-9]{0,5})\n", line)
    if not frame:
        raise ValueError
    size = int(frame[3])
    if not HEADER.size + RATE <= size <= LIMIT or size % 2:
        raise ValueError
    raw = stream.read(size)
    if len(raw) != size:
        raise ValueError
    return Audio.parse(raw, frame[1].decode("ascii"), frame[2].decode("ascii"))


def session(
    stream: BinaryIO,
    output: BinaryIO,
    placement: str,
    factory: Callable[[str], Models] = Models,
    *,
    policy: TokenPolicy | None = None,
    speech_only: bool = False,
) -> None:
    """The reader runs MOSS; a single ordered feature writer flushes even if input stalls."""
    models = factory(placement)
    if speech_only:
        models.prepare_speaker_features(resident=True)
    else:
        models.prepare_features(resident=True)

    def encode(result: dict[str, Any], stats: Generation) -> bytes:
        if policy is not None:
            result["generation"] = asdict(stats)
        return json.dumps(
            result, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode()

    def reply(
        audio: Audio, rows: list[Turn] | None, failure: dict[str, Any] | None, stats: Generation
    ) -> None:
        try:
            if failure is not None:
                result = failure
            else:
                # Autograd state is thread-local, not inherited from the MOSS thread.
                with models.torch.no_grad():
                    result = _features(
                        audio,
                        placement,
                        None if rows is None else models,
                        rows or [],
                        include_ambient=not speech_only,
                    )
            wire = encode(result, stats)
            if len(wire) > REPLY_LIMIT:
                raise ValueError
        except ChannelError:
            raise
        except Exception as exc:
            wire = encode(_failure(stats, exc), stats)
        output.write(wire + b"\n")
        output.flush()

    with ThreadPoolExecutor(max_workers=1) as features:
        pending = None
        while (audio := _request(stream)) is not None:
            stats = _generation(audio, policy)
            rows = failure = None
            try:
                if audio.pcm.strip(b"\0"):
                    rows = _speech(audio, models, stats)
                else:
                    stats.reason, stats.tokens = "silence", 0
            except Exception as exc:
                failure = _failure(stats, exc)
            # Hold at most one previous window and this one, including failed replies.
            if pending is not None:
                pending.result()
            pending = features.submit(reply, audio, rows, failure, stats)
        if pending is not None:
            pending.result()


def main() -> int:
    # Reserve stdout for the protocol even for native libraries writing directly to fd 1.
    output = os.dup(1)
    if os.environ.get("EAR_CHROOT_CPU") == "1":
        # The broker already supplied a write-only sink. No devices in the jail.
        os.dup2(2, 1)
    else:
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
    parser = argparse.ArgumentParser(allow_abbrev=False)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", choices=PLACEMENTS)
    group.add_argument("--ear-placement", choices=PLACEMENTS)
    group.add_argument("--session", choices=PLACEMENTS)
    parser.add_argument("--ear-stage", choices=("speech", "ambient"))
    parser.add_argument("--started-at")
    parser.add_argument("--ended-at")
    parser.add_argument("generation_policy", nargs="?")
    args = parser.parse_args()
    try:
        policy = None
        if args.generation_policy is not None:
            if args.check or args.generation_policy != sys.argv[-1]:
                return 2
            policy = TokenPolicy.parse(args.generation_policy)
        if args.ear_stage == "ambient" and (
            (args.ear_placement or args.check) != "cpu-cpu-cpu" or policy
        ):
            return 2
        configure()
        if args.session:
            expected = ["--session", args.session]
            if args.ear_stage:
                expected.extend(["--ear-stage", args.ear_stage])
            if sys.argv[1 : -1 if policy else None] != expected:
                return 2
            with os.fdopen(output, "wb") as stream:
                session(
                    sys.stdin.buffer,
                    stream,
                    args.session,
                    policy=policy,
                    speech_only=args.ear_stage == "speech",
                )
            return 0
        if args.check:
            if args.started_at or args.ended_at:
                return 2
            if args.ear_stage == "ambient":
                torch = import_module("torch")
                torch.set_num_threads(2)
                torch.set_grad_enabled(False)
                AmbientModel(torch)
            elif args.ear_stage == "speech":
                Models(args.check).prepare_speaker_features()
            else:
                Models(args.check).prepare_features()
            return 0
        audio = Audio.parse(sys.stdin.buffer.read(LIMIT + 1), args.started_at, args.ended_at)
        if args.ear_stage == "ambient":
            events = []
            if audio.pcm.strip(b"\0"):
                torch = import_module("torch")
                torch.set_num_threads(2)
                torch.set_grad_enabled(False)
                events = ambient_records(audio, AmbientModel(torch))
            result = {"status": "complete", "ambient": events}
        else:
            result = recognize(
                audio,
                args.ear_placement,
                policy=policy,
                speech_only=args.ear_stage == "speech",
            )
        wire = json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
        if len(wire) > REPLY_LIMIT:
            return 2
        with os.fdopen(output, "wb") as stream:
            stream.write(wire)
        return 0
    except Incomplete:
        return 3
    except InferenceFailure:
        return 4
    except Exception:
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
