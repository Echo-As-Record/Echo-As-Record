"""Run the scoped native recording worker. No legacy inference or discovery."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import signal
import socket
import ssl
import stat
import struct
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlsplit

import httpx
from ear_contracts.module_policy import policy_enabled
from ear_recording_contracts.native_audio import NPU_PLACEMENT, RecordingPhase, parse_task_placement
from ear_storage_client.remote import RemoteStorageClient

from ear_adapter._audio_config import AdapterConfig
from ear_adapter.native_channels import _DirectoryChain, _parent, _parse_manifest, _pin
from ear_adapter.native_pipeline import NATIVE_ADAPTER_VERSION
from ear_adapter.recognition_decode import FFmpegDecoder
from ear_adapter.recognition_long import ChunkedRecognitionProvider
from ear_adapter.recognition_process import RecognitionInterruptedError, RecognitionProcess
from ear_adapter.recording_intake import (
    PUBLISHED_AUDIO_REF_KEY,
    SPLIT_SETTINGS_KEY,
    CutoverRequired,
    ProcessingInterrupted,
    PublicationRejected,
    RecordingIntake,
    RecordingJob,
    WorkerBusy,
)
from ear_adapter.recording_worker import NativeRecordingPreparation, NativeRecordingPublication
from ear_adapter.task_placement import PHASES

_HELP = """Usage: ear-native-worker --arm-new-uploads /absolute/spool
       ear-native-worker --config /absolute/private.json [--once | --watch]
       ear-native-worker --scheduled-once  (trusted host stdin/stdout protocol)

Arming is a separate operator action; it permanently excludes all previously
accepted jobs in this spool. No recognition or network runs during arming.
Processing requires the dedicated recording-publish Storage identity.
To advertise readiness, --watch needs offline_sockets {"decode": "/...",
"recognize": "/..."} naming the socket paths used by its installed shims.
See modules/preprocessing/adapters/ai-docs/recording-preprocess.md for config and isolation.
"""
_KEYS = {
    "spool_root",
    "scratch_dir",
    "adapter_version",
    "offline_isolated",
    "launcher_argv",
    "ffmpeg_path",
    "ffprobe_path",
    "storage_url",
    "storage_token",
}
_PROFILE = re.compile(re.escape(NATIVE_ADAPTER_VERSION) + r"\+[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_ORIGIN = re.compile(r"https?://(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(?::[0-9]{1,5})?/?")
_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_CHANNEL = "recording_intake"
_MAX_CONFIG_BYTES = 32 << 10
_POLL_SECONDS = 1.0
_MAX_BURST = 16
_NPU_SPEECH_WINDOWS = 6
_BUNDLED_AMBIENT_WINDOWS = 4


@dataclass(frozen=True, slots=True, repr=False)
class Settings:
    spool_root: Path
    scratch_dir: Path
    version: str
    command: tuple[str, ...]
    ffmpeg: str
    ffprobe: str
    storage_url: str
    storage_token: str
    module_state_dir: Path | None = None
    offline_sockets: tuple[Path, Path] | None = None
    # Bound only by the trusted bundled adapter; never accepted from CLI JSON.
    runnable: tuple[RecordingPhase, ...] = PHASES
    resident: bool = False
    split_threshold: float | None = None
    generation: tuple[bool, int, int] | None = None
    npu: bool = False


def _text(value: object, limit: int) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or not value.isprintable()
        or len(value) > limit
        or len(value.encode("utf-8")) > limit
    ):
        raise ValueError
    return value


def _absolute(value: object) -> Path:
    text = _text(value, 4096)
    root, *parts = text.split("/")
    if (
        root
        or not 1 <= len(parts) <= 32
        or any(p in {"", ".", ".."} or len(p.encode("utf-8")) > 255 for p in parts)
    ):
        raise ValueError
    return Path(text)


@contextmanager
def _trusted_directory(path: Path) -> Iterator[tuple[int, _DirectoryChain]]:
    with _parent(path, ()) as (fd, chain):
        for _, _, directory in chain:
            info = os.fstat(directory)
            if info.st_uid not in {0, os.geteuid()} or (
                info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX)
            ):
                raise ValueError
        yield fd, chain


def _private_directory(path: Path) -> Path:
    with _trusted_directory(path) as (fd, _):
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError
    return path


def _executable(value: object) -> str:
    path = _absolute(value)
    with _trusted_directory(path.parent), _trusted_directory(path.resolve(strict=True).parent):
        info = path.stat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid not in {0, os.geteuid()}
        or info.st_mode & (0o022 | stat.S_ISUID | stat.S_ISGID)
        or not os.access(path, os.X_OK)
    ):
        raise ValueError
    # Preserve operator-selected paths (including a venv interpreter symlink).
    return str(path)


def _storage_origin(value: object) -> str:
    text = _text(value, 512)
    if _ORIGIN.fullmatch(text) is None:
        raise ValueError
    url = urlsplit(text)
    host = url.hostname
    if host is None or url.port == 0:
        raise ValueError
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if (
            url.scheme != "https"
            or len(host) > 253
            or not all(_LABEL.fullmatch(label) for label in host.split("."))
        ):
            raise ValueError from None
    else:
        if url.scheme == "http" and not address.is_loopback:
            raise ValueError
    return text


def _settings(filename: str) -> Settings:
    path = _absolute(filename)
    # Keep the directory chain pinned through the shared regular-file checks.
    with (
        _trusted_directory(path.parent) as (parent, chain),
        _pin(parent, chain, path.name, limit=_MAX_CONFIG_BYTES) as pinned,
    ):
        info = pinned.before
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError
        return _settings_bytes(pinned.read_manifest())


def _socket_paths(names: object) -> tuple[Path, Path]:
    if type(names) is not dict or names.keys() != {"decode", "recognize"}:
        raise ValueError
    decode, recognize = _absolute(names["decode"]), _absolute(names["recognize"])
    if decode == recognize or max(len(os.fsencode(path)) for path in (decode, recognize)) > 107:
        raise ValueError
    return (decode, recognize)


def _settings_bytes(raw: bytes, *, npu: bool = False) -> Settings:
    value = _parse_manifest(raw)
    if (
        value.keys() - {"module_state_dir", "offline_sockets"} != _KEYS
        or value["offline_isolated"] is not True
    ):
        raise ValueError
    version = _text(value["adapter_version"], 160)
    token = _text(value["storage_token"], 43)
    if _PROFILE.fullmatch(version) is None or _TOKEN.fullmatch(token) is None:
        raise ValueError
    args = value["launcher_argv"]
    if not isinstance(args, list) or not 1 <= len(args) <= 64:
        raise ValueError
    command = tuple(_text(arg, 4096) for arg in args)
    if any(
        arg.split("=", 1)[0] in {"--started-at", "--ended-at"} or token in arg for arg in command
    ):
        raise ValueError
    if not npu and (
        any(arg.split("=", 1)[-1] == NPU_PLACEMENT for arg in command)
        or version.endswith("." + NPU_PLACEMENT)
    ):
        raise ValueError("NPU requires the bundled release")
    sockets = _socket_paths(value["offline_sockets"]) if "offline_sockets" in value else None
    return Settings(
        spool_root=_private_directory(_absolute(value["spool_root"])),
        scratch_dir=_private_directory(_absolute(value["scratch_dir"])),
        version=version,
        command=(_executable(command[0]), *command[1:]),
        ffmpeg=_executable(value["ffmpeg_path"]),
        ffprobe=_executable(value["ffprobe_path"]),
        storage_url=_storage_origin(value["storage_url"]),
        storage_token=token,
        module_state_dir=_absolute(value["module_state_dir"])
        if "module_state_dir" in value
        else None,
        offline_sockets=sockets,
        npu=npu,
    )


class _Shutdown:
    withdraw: Callable[[], None] | None = None

    def __init__(self, stopping: Callable[[], bool] | None = None) -> None:
        self._stopping = stopping
        self._requested = False

    @property
    def requested(self) -> bool:
        return self._requested or (self._stopping is not None and self._stopping())

    def request(self, *_: object) -> None:
        # A signal handler must not raise, acquire a lock, or interrupt publication.
        self._requested = True
        if self.withdraw is not None:
            self.withdraw()


@contextmanager
def _shutdown_signals() -> Iterator[_Shutdown]:
    stop = _Shutdown()
    term = signal.signal(signal.SIGTERM, stop.request)
    try:
        interrupt = signal.signal(signal.SIGINT, stop.request)
        try:
            yield stop
        finally:
            signal.signal(signal.SIGINT, interrupt)
    finally:
        signal.signal(signal.SIGTERM, term)


def _transport() -> httpx.HTTPTransport:
    # Use the system trust locations compiled into OpenSSL, not environment
    # overrides, proxies or TLS key logging. Never downgrade HTTPS.
    paths = ssl.get_default_verify_paths()
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    cafile = paths.openssl_cafile if os.path.isfile(paths.openssl_cafile) else None
    capath = paths.openssl_capath if os.path.isdir(paths.openssl_capath) else None
    if cafile is not None or capath is not None:
        tls.load_verify_locations(cafile=cafile, capath=capath)
    return httpx.HTTPTransport(retries=0, trust_env=False, verify=tls)


@contextmanager
def _publishing_transport(
    factory: Callable[[], httpx.BaseTransport] | None,
) -> Iterator[httpx.BaseTransport]:
    with _transport() if factory is None else factory() as transport:
        # Never pass None to HTTPX: it would quietly substitute its network transport.
        if not isinstance(transport, httpx.BaseTransport):
            raise ValueError
        yield transport


def _enabled(settings: Settings) -> bool:
    return settings.module_state_dir is None or policy_enabled(
        settings.module_state_dir, "recording_upload"
    )


def _offline_preflight(paths: tuple[Path, Path]) -> None:
    # An empty connection tests the actual listener without sending audio or
    # invoking a model. The offline service exposes its listener after its own
    # isolation startup checks; this is not a model/GPU smoke test.
    for path in paths:
        _private_directory(path.parent)
        info = path.lstat()
        if (
            not stat.S_ISSOCK(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise ValueError
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(1)
            probe.connect(str(path))
            peer = probe.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            if struct.unpack("3i", peer)[1] != os.geteuid():
                raise ValueError


def _preparation(
    settings: Settings,
    *,
    bundled: bool,
    stage: RecordingPhase | None = None,
    stopping: Callable[[], bool] | None = None,
) -> NativeRecordingPreparation:
    effective_npu = bundled and settings.npu and settings.command[-1] == NPU_PLACEMENT
    resident = bundled and stage != "ambient" and settings.resident
    if bundled and settings.npu and stage == "ambient":
        parallel_windows = _BUNDLED_AMBIENT_WINDOWS
    elif effective_npu and stage == "speech":
        parallel_windows = _NPU_SPEECH_WINDOWS
    else:
        parallel_windows = 1
    provider = ChunkedRecognitionProvider(
        RecognitionProcess(
            settings.command, private_scratch=str(settings.scratch_dir) if bundled else None
        ),
        FFmpegDecoder(settings.ffmpeg, settings.ffprobe, timeout=60),
        scratch_dir=str(settings.scratch_dir),
        resident=resident,
        split_threshold=settings.split_threshold if bundled and stage != "ambient" else None,
        generation=settings.generation if bundled and stage != "ambient" else None,
        stage=stage,
        parallel_windows=parallel_windows,
        stopping=stopping,
    )
    return NativeRecordingPreparation(
        provider,
        AdapterConfig(
            adapter_version=settings.version, channel=_CHANNEL, data_root=settings.spool_root
        ),
        normalized_duration=lambda job, audio: provider.decoded_duration(
            audio, media_type=job.media_type, size=job.size
        ),
    )


def _run(
    settings: Settings,
    stop: _Shutdown,
    *,
    watch: bool,
    admit: Callable[[], bool] | None = None,
    after: int | None = None,
    transport_factory: Callable[[], httpx.BaseTransport] | None = None,
    bundled: bool = False,
) -> str:
    if transport_factory is not None and (
        after is None or (settings.offline_sockets is None and not bundled)
    ):
        raise ValueError
    if after is not None and (admit is None or watch):
        raise ValueError
    # Configured policy must be readable; no claim or transport after a denial.
    if not _enabled(settings):
        return "disabled"

    interrupted = False

    def is_stopping() -> bool:
        return stop.requested

    prepare = _preparation(settings, bundled=bundled, stopping=is_stopping)

    def prepare_anchor(job: RecordingJob, audio: BinaryIO) -> dict[str, object]:
        nonlocal interrupted
        try:
            if not bundled or job.sequence <= split_through:
                return prepare(job, audio)
            result = prepare(job, audio, phase="anchor")
        except RecognitionInterruptedError:
            interrupted = True
            raise ProcessingInterrupted("recording worker stopping") from None
        result[SPLIT_SETTINGS_KEY] = {
            "version": settings.version,
            "placement": settings.command[-1],
            "resident": settings.resident,
            "split_threshold": settings.split_threshold,
            "generation": settings.generation,
        }
        return result

    def prepare_stage(
        job: RecordingJob, audio: BinaryIO, phase: RecordingPhase, anchor: dict[str, object]
    ) -> dict[str, object]:
        pinned = anchor.get(SPLIT_SETTINGS_KEY)
        if not isinstance(pinned, dict):
            raise PublicationRejected("invalid recording processor configuration")
        version = pinned.get("version")
        # Existing tasks may survive settings changes, but never run a new
        # release's model under a different release's old version.
        saved = parse_task_placement(version) if isinstance(version, str) else None
        current = parse_task_placement(settings.version)
        if (
            not isinstance(version, str)
            or not saved
            or not current
            or saved[0] != current[0]
            or pinned.get("placement") != saved[1]
            or (saved[1] == NPU_PLACEMENT and not settings.npu)
            or (settings.npu and saved[1] == "cuda-cpu-cpu")
        ):
            raise PublicationRejected("incompatible recording processor configuration")
        NativeRecordingPublication.validate_anchor(job, anchor, version)
        generation = pinned["generation"]
        staged = replace(
            settings,
            version=version,
            command=(*settings.command[:-1], saved[1]),
            resident=pinned["resident"],
            split_threshold=pinned["split_threshold"],
            generation=tuple(generation) if generation is not None else None,
        )
        nonlocal interrupted
        try:
            result = _preparation(staged, bundled=True, stage=phase, stopping=is_stopping)(
                job, audio, phase=phase
            )
        except RecognitionInterruptedError:
            interrupted = True
            raise ProcessingInterrupted("recording worker stopping") from None
        if result[PUBLISHED_AUDIO_REF_KEY] != anchor[PUBLISHED_AUDIO_REF_KEY]:
            raise PublicationRejected("recording processor anchor mismatch")
        return result

    split_through = 2**63 - 1
    if stop.requested:
        return "stopped"
    with (
        RecordingIntake(settings.spool_root, create=after is None).worker(
            after=0 if after is None else after, recover=after is None
        ) as worker,
        _publishing_transport(transport_factory) as transport,
        RemoteStorageClient(
            settings.storage_token, settings.storage_url, transport=transport
        ) as storage,
        ExitStack() as readiness,
    ):
        publish = NativeRecordingPublication(storage)
        publication = "claimed"

        def observed_publish(job: RecordingJob, result: dict[str, object]) -> None:
            nonlocal publication
            try:
                publish(job, result)
            except PublicationRejected:
                raise
            except Exception:
                publication = "commit_unknown"
                raise
            publication = "published"

        verified = False
        while not stop.requested:
            for _ in range(_MAX_BURST if watch else 1):
                if stop.requested:
                    break
                if not _enabled(settings):
                    readiness.close()
                    verified = False
                    if not watch:
                        return "disabled"
                    break
                if not verified:
                    storage.verify_recording_publish_identity()
                    if settings.offline_sockets is not None and not stop.requested:
                        _offline_preflight(settings.offline_sockets)
                    if stop.requested:
                        break
                    if not _enabled(settings):
                        if not watch:
                            return "disabled"
                        break
                    if watch and settings.offline_sockets is not None:
                        stop.withdraw = readiness.enter_context(worker.advertise_ready())
                        readiness.callback(setattr, stop, "withdraw", None)
                    verified = True
                if stop.requested:
                    break
                if admit is not None:
                    # The host refreshes after identity/socket preflight, immediately
                    # before this one claim. No host round-trip or policy read in flight.
                    if not admit() or stop.requested or not _enabled(settings):
                        return "refused"
                    if after is not None:
                        # An activation probe alone must not mutate pending claims.
                        worker._recover()
                        if stop.requested or not _enabled(settings):
                            return "refused"
                    if transport_factory is not None:
                        # The portable scheduler is not a daemon. Never leave a
                        # readiness lease behind once this authorized pass ends.
                        readiness.enter_context(worker.advertise_ready())
                        if stop.requested:
                            return "stopped"
                    if bundled:
                        split_through = worker.enable_split_processors(
                            recover=True, runnable=settings.runnable
                        )
                        if worker.run_processor(prepare_stage, publish.publish_stage):
                            return "processed"
                        if interrupted or stop.requested:
                            return "stopped"
                        if worker.reconcile_processor(publish.confirm_stage):
                            return "processed"
                        if stop.requested:
                            return "stopped"
                        if worker.reconcile_split_anchor(publish.confirm):
                            return "processed"
                        if stop.requested:
                            return "stopped"
                    if not worker.run_one(prepare_anchor, observed_publish):
                        return "stopped" if interrupted else "idle"
                    return publication
                claimed = worker.run_one(prepare_anchor if bundled else prepare, publish)
                if not watch:
                    if not claimed and interrupted:
                        return "stopped"
                    return "processed" if claimed else "idle"
                if not claimed:
                    break
            if not stop.requested:
                time.sleep(_POLL_SECONDS)
    return "stopped"


def _report(status: str, code: int) -> int:
    print(
        json.dumps(
            {
                "module": "adapter",
                "event_id": None,
                "root_feedback_id": "system",
                "depth": 0,
                "status": status,
            }
        )
    )
    return code


def _scheduled_settings() -> Settings:
    raw = sys.stdin.buffer.readline(_MAX_CONFIG_BYTES + 1)
    if not raw.endswith(b"\n") or len(raw) > _MAX_CONFIG_BYTES:
        raise ValueError
    settings = _settings_bytes(raw)
    if settings.module_state_dir is None:
        raise ValueError
    return settings


def _host_grant() -> bool:
    print('{"status":"awaiting_admission"}', flush=True)
    return sys.stdin.buffer.readline(7) == b"grant\n"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["--help"]:
        print(_HELP)
        return 0
    arm = len(args) == 2 and args[0] == "--arm-new-uploads"
    scheduled = args == ["--scheduled-once"]
    if (
        not arm
        and not scheduled
        and (
            len(args) not in (2, 3)
            or args[0] != "--config"
            or (len(args) == 3 and args[2] not in {"--once", "--watch"})
        )
    ):
        return _report("invalid_arguments", 2)
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with _shutdown_signals() as stop:
            try:
                if sys.platform != "linux":
                    raise ValueError
                if arm:
                    RecordingIntake(_private_directory(_absolute(args[1]))).arm_new_uploads()
                    return _report("armed", 0)
                settings = _scheduled_settings() if scheduled else _settings(args[1])
            except (OSError, ValueError, TypeError, RecursionError):
                return _report("invalid_config", 2)
            status = _run(
                settings,
                stop,
                watch=args[2:] == ["--watch"],
                admit=_host_grant if scheduled else None,
            )
            return _report(status, 1 if status == "commit_unknown" else 0)
    except CutoverRequired:
        return _report("cutover_required", 1)
    except WorkerBusy:
        return _report("busy", 1)
    except Exception:
        # No private path, SDK response, credentials or model diagnostics on stdout/stderr.
        return _report("worker_unavailable", 1)
    finally:
        logging.disable(previous)


if __name__ == "__main__":
    raise SystemExit(main())
