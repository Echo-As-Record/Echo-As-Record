"""Linux single-process ③/④/⑤ host; only --config accepts runtime configuration.

Private JSON keys: module (attribution/extraction/dependency), storage_url,
storage_token, consumer, journal_namespace, state_dir (existing owned 0700).
Consumers are fixed: attribution / extraction.jobs / dependency.changes.
③ requires explicit cosine_threshold and gps_threshold_m; all six additional
voice options are required to opt into grouped scoring. ④ requires gateway_url
and model; its storage identity authenticates at ⑦ too. Optional
④ gateway_timeout configures only the gateway client; omitted, it uses timeout
as before. Optional schedule={start: RFC3339 UTC ending Z, every_seconds:
positive integer} is the ONLY timer opt-in. No history registration, memory
fallback or provider factory.

Keep the state directory/namespace with the same deployment and identity across
restarts. State identity also binds the storage origin (token rotation is allowed).
Do not share a consumer across hosts: flock is local, not a distributed lease.
Health describes the pump, NOT business completion, graph freshness or model
availability. A long in-flight operation may conservatively fail the age check.
SIGTERM/SIGINT stop admission between bounded cycles/jobs; in-flight synchronous
calls finish normally. Forced kills retain journal/extraction recovery evidence.
Local POSIX filesystem only; not a sandbox against malicious root/same-UID code.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import signal
import stat
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any, Literal, Self

import httpx
from ear_contracts import SystemRecord, is_id
from ear_extraction.activity_duration import (
    DEFAULT_ACTIVITY_MIN_DURATION_MINUTES,
    MAX_ACTIVITY_MIN_DURATION_MINUTES,
)
from ear_extraction.automatic_timeline import (
    DEFAULT_WINDOW_REVIEW_CONCURRENCY,
    MAX_ASR_GAPS,
    MAX_WINDOW_REVIEW_CONCURRENCY,
    AutomaticPredecessorPin,
    AutomaticTimeline,
)
from ear_extraction.course_blocks import COURSE_BLOCK_SYSTEM
from ear_extraction.course_reextract import (
    MAX_COURSE_DRAFT_SPANS,
    MAX_COURSE_REEXTRACT_PREDECESSORS,
    MAX_SCHEMA_DISCARD_ATTESTATIONS,
    CourseDraftSpan,
    ReviewedTimelineDraft,
    SchemaDiscardAttestation,
    validate_timeline_windows,
)
from ear_extraction.domain import Interval
from ear_extraction.managed_notes import ManagedRecordingNotes
from ear_extraction.model_io import SYSTEM
from ear_extraction.orchestration import (
    DEFAULT_TRANSCRIPT_MAX_CALLS,
    TERMINAL,
    TRANSCRIPT_LEASE_OVERHEAD_SECONDS,
    ExtractionService,
    validate_course_reextract_config,
)
from ear_extraction.reextract_preflight import ExactInterval, PreflightInput
from ear_extraction.worker import Schedule, serve, tick
from ear_llm_gateway.client import MAX_CLIENT_TIMEOUT_SECONDS
from ear_storage_client import Query
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.remote_errors import CommitUnknown, ResourceLimit, ServiceUnavailable
from ear_storage_client.wire import SnapshotProfile
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

if TYPE_CHECKING:
    from ear_attribution.matching import MatchConfig


LEGACY_THRESHOLD_FIELDS = {"cosine_threshold", "gps_threshold_m"}
GROUPED_VOICE_FIELDS = {
    "unnamed_margin",
    "named_threshold",
    "named_margin",
    "aggregation",
    "top_k",
    "safe_anonymous_reuse",
}

CONSUMERS = {
    "attribution": "attribution",
    "recording_attribution": "recording_attribution",
    "location_attribution": "location_attribution",
    "extraction": "extraction.jobs",
    "dependency": "dependency.changes",
}
ATTRIBUTION_FETCH_BACKOFF = (1, 2, 4, 8, 16, 30, 30, 30)
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
MAX_CONFIG = 65536
TRANSCRIPT_LEASE_FLOOR_SECONDS = 1900
COURSE_HEALTH_MARGIN_SECONDS = 30
COURSE_NOTE_SYSTEM = """
For generation, write one grounded Chinese Markdown note per final activity, with
clear sections for the main points, supporting examples or discussion, and any explicitly
stated conclusions or follow-ups, as applicable. Keep technical terms and formulas where
useful. For consolidation, combine the partial notes into that same single note, not a list of
window notes. Follow the supplied fixed rule, do not invent missing material, cite only
supplied evidence IDs, and leave action null, action_reason empty, and unchanged false.
"""
ERROR_METADATA = (
    '{"module":"mvp_worker","event_id":null,"root_feedback_id":"system",'
    '"depth":0,"code":"mvp_worker_unavailable"}'
)


class SafeModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class Timer(SafeModel):
    start: str = Field(strict=True)
    every_seconds: int = Field(strict=True, ge=1, le=604800)

    def schedule(self) -> Schedule:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", self.start):
            raise ValueError("invalid_timer")
        return Schedule(datetime.fromisoformat(self.start), timedelta(seconds=self.every_seconds))

    @model_validator(mode="after")
    def valid(self) -> Self:
        self.schedule()
        return self


class Settings(SafeModel):
    module: Literal[
        "attribution", "recording_attribution", "location_attribution", "extraction", "dependency"
    ]
    storage_url: str = Field(strict=True, repr=False)
    storage_token: SecretStr = Field(repr=False)
    consumer: str = Field(strict=True)
    journal_namespace: str = Field(strict=True, min_length=1, max_length=128, repr=False)
    state_dir: str = Field(strict=True, repr=False)
    poll_seconds: float = Field(default=1, strict=True, ge=0.05, le=60, allow_inf_nan=False)
    timeout: float = Field(default=35, strict=True, gt=0, le=120, allow_inf_nan=False)
    health_max_age_seconds: int = Field(default=300, strict=True, ge=5, le=3600)
    max_jobs_per_tick: int = Field(default=1, strict=True, ge=1, le=100)
    # Dependency admission amortizes raw-only ticks; explicit smaller batches
    # trade throughput for earlier decisions and authoritative Finish polling.
    max_events_per_tick: int = Field(
        default_factory=lambda data: 100 if data.get("module") == "dependency" else 1,
        strict=True,
        ge=1,
        le=100,
    )
    max_records: int = Field(default=5000, strict=True, ge=1, le=10000)
    cosine_threshold: float | None = Field(default=None, strict=True, allow_inf_nan=False)
    gps_threshold_m: float | None = Field(default=None, strict=True, allow_inf_nan=False)
    unnamed_margin: float | None = Field(default=None, strict=True, ge=0, allow_inf_nan=False)
    named_threshold: float | None = Field(
        default=None, strict=True, ge=-1, le=1, allow_inf_nan=False
    )
    named_margin: float | None = Field(default=None, strict=True, ge=0, allow_inf_nan=False)
    aggregation: Literal["max", "top_k_mean"] | None = None
    top_k: int | None = Field(default=None, strict=True, ge=1, le=100)
    safe_anonymous_reuse: bool | None = Field(default=None, strict=True)
    gateway_url: str | None = Field(default=None, strict=True, repr=False)
    gateway_timeout: float | None = Field(
        default=None, strict=True, gt=0, le=MAX_CLIENT_TIMEOUT_SECONDS, allow_inf_nan=False
    )
    model: str | None = Field(default=None, strict=True, min_length=1, max_length=128)
    schedule: Timer | None = None
    activity_min_duration_minutes: int = Field(
        default=DEFAULT_ACTIVITY_MIN_DURATION_MINUTES,
        strict=True,
        ge=1,
        le=MAX_ACTIVITY_MIN_DURATION_MINUTES,
    )
    transcript_only: bool = Field(default=False, strict=True)
    managed_recording_notes: ManagedRecordingNotes | None = None
    source_evidence: bool = Field(default=False, strict=True)
    transcript_course_sessions: bool = Field(default=False, strict=True)
    transcript_course_reextract: bool = Field(default=False, strict=True)
    transcript_course_reextract_draft_sha256: str | None = Field(default=None, strict=True)
    transcript_course_reextract_reconciled_run_ids: tuple[str, ...] = Field(
        default=(), max_length=MAX_COURSE_REEXTRACT_PREDECESSORS
    )
    transcript_course_reextract_draft_spans: tuple[CourseDraftSpan, ...] | None = Field(
        default=None, min_length=1, max_length=MAX_COURSE_DRAFT_SPANS, repr=False
    )
    transcript_course_reextract_schema_discard_attestations: tuple[
        SchemaDiscardAttestation, ...
    ] = Field(default=(), max_length=MAX_SCHEMA_DISCARD_ATTESTATIONS, repr=False)
    transcript_course_reextract_timeline: ReviewedTimelineDraft | None = Field(
        default=None, repr=False
    )
    transcript_automatic_timeline: PreflightInput | None = Field(default=None, repr=False)
    transcript_window_review_concurrency: int = Field(
        default=DEFAULT_WINDOW_REVIEW_CONCURRENCY,
        strict=True,
        ge=1,
        le=MAX_WINDOW_REVIEW_CONCURRENCY,
    )
    transcript_automatic_timeline_prewrite_pins: tuple[AutomaticPredecessorPin, ...] = Field(
        default=(), max_length=MAX_COURSE_REEXTRACT_PREDECESSORS, repr=False
    )
    transcript_automatic_timeline_gaps: tuple[ExactInterval, ...] = Field(
        default=(), max_length=23, repr=False
    )
    transcript_automatic_timeline_asr_gaps: tuple[ExactInterval, ...] = Field(
        default=(), max_length=MAX_ASR_GAPS, repr=False
    )
    transcript_summary_rule_id: str | None = Field(default=None, strict=True)
    transcript_windows: tuple[Interval, ...] = Field(default=(), max_length=24)

    def attribution_match_config(self) -> MatchConfig:
        from ear_attribution.matching import MatchConfig

        if (
            not LEGACY_THRESHOLD_FIELDS.issubset(self.model_fields_set)
            or self.cosine_threshold is None
            or self.gps_threshold_m is None
        ):
            raise ValueError("explicit_thresholds_required")
        grouped = self.model_fields_set & GROUPED_VOICE_FIELDS
        if not grouped:
            return MatchConfig(self.cosine_threshold, self.gps_threshold_m)
        if grouped != GROUPED_VOICE_FIELDS:
            raise ValueError("explicit_thresholds_required")
        if (
            self.unnamed_margin is None
            or self.named_threshold is None
            or self.named_margin is None
            or self.aggregation is None
            or self.safe_anonymous_reuse is None
        ):
            raise ValueError("null_voice_option")
        return MatchConfig(
            self.cosine_threshold,
            self.gps_threshold_m,
            self.unnamed_margin,
            self.named_threshold,
            self.named_margin,
            self.aggregation,
            self.top_k,
            self.safe_anonymous_reuse,
        )

    def recording_match_config(self):
        from ear_recording_attribution.matching import MatchConfig as VoiceConfig

        if self.cosine_threshold is None or self.gps_threshold_m is not None:
            raise ValueError("recording_requires_voice_threshold_only")
        grouped = self.model_fields_set & GROUPED_VOICE_FIELDS
        if not grouped:
            return VoiceConfig(self.cosine_threshold)
        if (
            grouped != GROUPED_VOICE_FIELDS
            or self.unnamed_margin is None
            or self.named_threshold is None
            or self.named_margin is None
            or self.aggregation is None
            or self.safe_anonymous_reuse is None
        ):
            raise ValueError("explicit_voice_options_required")
        return VoiceConfig(
            self.cosine_threshold,
            self.unnamed_margin,
            self.named_threshold,
            self.named_margin,
            self.aggregation,
            self.top_k,
            self.safe_anonymous_reuse,
        )

    def location_match_config(self):
        from ear_location_attribution.matching import MatchConfig as PlaceConfig

        if (
            self.gps_threshold_m is None
            or self.cosine_threshold is not None
            or any(getattr(self, f) is not None for f in GROUPED_VOICE_FIELDS)
        ):
            raise ValueError("location_requires_gps_threshold_only")
        return PlaceConfig(self.gps_threshold_m)

    @property
    def effective_gateway_timeout(self) -> float:
        return self.timeout if self.gateway_timeout is None else self.gateway_timeout

    @property
    def course_call_seconds(self) -> int:
        # One serial gateway call plus the sending and returned Storage CAS writes.
        return math.ceil(self.effective_gateway_timeout) + 2 * math.ceil(self.timeout)

    @property
    def uses_transcript_evidence(self) -> bool:
        return self.transcript_only or self.managed_recording_notes is not None

    @property
    def extraction_lease_seconds(self) -> int:
        if not self.uses_transcript_evidence:
            return 900
        if self.transcript_course_sessions:
            # The service sizes the actual durable lease from the selected cohort.
            return TRANSCRIPT_LEASE_FLOOR_SECONDS
        # Size for all serial calls, plus storage and local processing overhead.
        return max(
            TRANSCRIPT_LEASE_FLOOR_SECONDS,
            DEFAULT_TRANSCRIPT_MAX_CALLS * math.ceil(self.effective_gateway_timeout)
            + TRANSCRIPT_LEASE_OVERHEAD_SECONDS,
        )

    @model_validator(mode="after")
    def valid(self) -> Self:
        if self.consumer != CONSUMERS[self.module]:
            raise ValueError("invalid_consumer")
        if re.fullmatch(r"[A-Za-z0-9_-]{43}", self.storage_token.get_secret_value()) is None:
            raise ValueError("invalid_credentials")
        if re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", self.journal_namespace) is None:
            raise ValueError("invalid_namespace")
        checked_path(self.state_dir)
        if self.health_max_age_seconds <= self.poll_seconds:
            raise ValueError("invalid_health_interval")
        for address in (self.storage_url, self.gateway_url):
            if address is None:
                continue
            if any(ord(c) <= 32 or ord(c) == 127 or c in "?#" for c in address):
                raise ValueError("invalid_origin")
            url = httpx.URL(address)
            if (
                url.scheme not in {"http", "https"}
                or not url.host
                or url.userinfo
                or url.raw_path != b"/"
            ):
                raise ValueError("invalid_origin")
        if self.module == "attribution":
            self.attribution_match_config()
        elif self.module == "recording_attribution":
            self.recording_match_config()
        elif self.module == "location_attribution":
            self.location_match_config()
        elif any(
            getattr(self, field) is not None
            for field in LEGACY_THRESHOLD_FIELDS | GROUPED_VOICE_FIELDS
        ):
            # Preserve dev's round-trip for other workers: their serialized defaults
            # include nulls, which don't configure attribution or enable scoring.
            raise ValueError("unexpected_thresholds")
        validate_course_reextract_config(
            self.transcript_course_sessions,
            self.transcript_course_reextract,
            self.transcript_course_reextract_draft_sha256,
            self.transcript_course_reextract_reconciled_run_ids,
            self.transcript_course_reextract_draft_spans,
            self.transcript_course_reextract_schema_discard_attestations,
            self.transcript_course_reextract_timeline,
        )
        if self.transcript_course_reextract_timeline is not None:
            validate_timeline_windows(self.transcript_windows)
        if (
            self.transcript_automatic_timeline is None
            and self.transcript_automatic_timeline_prewrite_pins
        ):
            raise ValueError("automatic_timeline_prewrite_pins_require_scope")
        if self.transcript_automatic_timeline is None and self.transcript_automatic_timeline_gaps:
            raise ValueError("automatic_timeline_gaps_require_scope")
        if (
            self.transcript_automatic_timeline is None
            and self.transcript_automatic_timeline_asr_gaps
        ):
            raise ValueError("automatic_timeline_asr_gaps_require_scope")
        if self.transcript_automatic_timeline is not None:
            AutomaticTimeline.configure(
                self.transcript_automatic_timeline,
                self.transcript_windows,
                course_blocks=self.transcript_course_sessions,
                course_reextract=self.transcript_course_reextract,
                summary_rule_id=self.transcript_summary_rule_id,
                prewrite_pins=self.transcript_automatic_timeline_prewrite_pins,
                gaps=self.transcript_automatic_timeline_gaps,
                asr_gaps=self.transcript_automatic_timeline_asr_gaps,
                activity_min_duration_minutes=self.activity_min_duration_minutes,
            )
        if self.managed_recording_notes is not None and (
            self.module != "extraction"
            or self.transcript_only
            or self.schedule is not None
            or self.source_evidence
        ):
            raise ValueError("managed_notes_incompatible_extraction_profile")
        if self.source_evidence and (
            self.module != "extraction" or self.transcript_only or self.schedule is not None
        ):
            raise ValueError("source_evidence_requires_manual_general_extraction")
        if self.transcript_course_sessions and not self.transcript_only:
            raise ValueError("transcript_course_sessions_requires_transcript_only")
        if self.transcript_only:
            if (
                self.module != "extraction"
                or self.schedule is not None
                or not is_id(self.transcript_summary_rule_id)
                or not self.transcript_windows
            ):
                raise ValueError("transcript_only_requires_fixed_rule_and_windows")
            ordered = sorted(self.transcript_windows, key=lambda w: w.start)
            if any(a.end > b.start for a, b in pairwise(ordered)):
                raise ValueError("transcript_windows_overlap")
            if any(w.end - w.start > timedelta(minutes=15) for w in ordered):
                raise ValueError("transcript_window_too_long")
            if self.transcript_course_sessions:
                if tuple(ordered) != self.transcript_windows:
                    raise ValueError("transcript_course_sessions_requires_ordered_windows")
                # Health advances on Storage progress, not a blind timer. A single
                # in-flight model call and its Storage bookkeeping must fit.
                if (
                    self.health_max_age_seconds
                    < self.course_call_seconds + COURSE_HEALTH_MARGIN_SECONDS
                ):
                    raise ValueError("health_max_age_seconds_below_course_call_budget")
        elif self.transcript_summary_rule_id is not None or self.transcript_windows:
            raise ValueError("unexpected_transcript_only_settings")
        if self.uses_transcript_evidence and not self.transcript_course_sessions:
            # Preserve the old probe behavior while process() is running.
            lease = self.extraction_lease_seconds
            if lease > TRANSCRIPT_LEASE_FLOOR_SECONDS and self.health_max_age_seconds < lease:
                raise ValueError("health_max_age_seconds_below_transcript_lease")
        if self.module != "extraction" and (
            self.activity_min_duration_minutes != DEFAULT_ACTIVITY_MIN_DURATION_MINUTES
        ):
            raise ValueError("activity_min_duration_minutes_requires_extraction")
        if self.module == "extraction":
            if self.gateway_url is None or self.model is None:
                raise ValueError("gateway_required")
        elif any(
            value is not None
            for value in (self.gateway_url, self.gateway_timeout, self.model, self.schedule)
        ):
            raise ValueError("unexpected_gateway_or_timer")
        return self


def checked_path(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or path == Path("/"):
        raise ValueError("unsafe_path")
    return path


def identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def private_file(info: os.stat_result) -> None:
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise ValueError("unsafe_file")


def directory(path: Path, *, private: bool = False) -> tuple[int, tuple[tuple[int, int], ...]]:
    """Walk only directory FDs, never resolve/follow a symlink or chmod existing paths."""
    fd = os.open("/", DIR_FLAGS)
    chain = []
    info = os.fstat(fd)
    try:
        for index, part in enumerate(("/", *path.parts[1:])):
            if index:
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
            info = os.fstat(fd)
            if info.st_uid not in {0, os.geteuid()} or (
                info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX)
            ):
                raise ValueError("untrusted_ancestor")
            chain.append(identity(info))
        if private and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700):
            raise ValueError("unsafe_state_directory")
        return fd, tuple(chain)
    except BaseException:
        os.close(fd)
        raise


def read_private_at(fd: int, name: str, *, limit: int = MAX_CONFIG) -> bytes:
    opened = os.open(name, os.O_RDONLY | FILE_FLAGS, dir_fd=fd)
    try:
        before = os.fstat(opened)
        private_file(before)
        if before.st_size > limit:
            raise ValueError("file_too_large")
        content = os.read(opened, limit + 1)
        after = os.fstat(opened)
        named = os.stat(name, dir_fd=fd, follow_symlinks=False)
        private_file(after)
        private_file(named)
        if (
            identity(before) != identity(named)
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_ctime_ns != after.st_ctime_ns
            or len(content) != after.st_size
            or len(content) > limit
        ):
            raise ValueError("file_changed")
        return content
    finally:
        os.close(opened)


def unique_object(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate_key")
        result[key] = value
    return result


def load_config(value: str) -> Settings:
    path = checked_path(value)
    fd, chain = directory(path.parent)
    try:
        body = read_private_at(fd, path.name)
        fresh, current = directory(path.parent)
        os.close(fresh)
        if chain != current:
            raise ValueError("config_directory_changed")
        return Settings.model_validate(json.loads(body, object_pairs_hook=unique_object))
    finally:
        os.close(fd)


def state_binding(config: Settings) -> str:
    return hashlib.sha256(
        json.dumps(
            [config.module, config.consumer, config.journal_namespace, config.storage_url]
        ).encode()
    ).hexdigest()


class State:
    """Pinned private directory and process lock; no business data in health.json."""

    def __init__(self, config: Settings, *, existing_only: bool = False):
        self.config = config
        self.path = checked_path(config.state_dir)
        self.fd, self.chain = directory(self.path, private=True)
        self.lock: int | None = None
        try:
            self.lock = os.open(
                "runtime.lock",
                os.O_RDWR | (0 if existing_only else os.O_CREAT) | FILE_FLAGS,
                0o600,
                dir_fd=self.fd,
            )
            private_file(os.fstat(self.lock))
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.validate()
            binding = state_binding(config)
            try:
                saved = read_private_at(self.fd, "identity.json")
            except FileNotFoundError:
                if existing_only:
                    raise
                self.write("identity.json", {"binding": binding})
            else:
                if json.loads(saved) != {"binding": binding}:
                    raise ValueError("state_namespace_mismatch")
        except BaseException:
            self.close()
            raise

    def validate(self) -> None:
        fd, chain = directory(self.path, private=True)
        os.close(fd)
        if chain != self.chain:
            raise ValueError("state_directory_changed")
        assert self.lock is not None
        opened = os.fstat(self.lock)
        named = os.stat("runtime.lock", dir_fd=self.fd, follow_symlinks=False)
        private_file(opened)
        private_file(named)
        if identity(opened) != identity(named):
            raise ValueError("state_lock_changed")

    def write(self, name: str, data: dict[str, Any]) -> None:
        self.validate()
        with suppress(FileNotFoundError):
            private_file(os.stat(name, dir_fd=self.fd, follow_symlinks=False))
        temporary = ".metadata-" + os.urandom(12).hex()
        fd = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | FILE_FLAGS, 0o600, dir_fd=self.fd
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                private_file(os.fstat(stream.fileno()))
                stream.write(json.dumps(data, sort_keys=True).encode())
                stream.flush()
                os.fsync(stream.fileno())
            self.validate()
            os.replace(temporary, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            os.fsync(self.fd)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=self.fd)

    def health(self, status: str) -> None:
        self.write(
            "health.json",
            {
                "schema": 1,
                "module": self.config.module,
                "scope": "worker_pump_only",
                "status": status,
                "pid": os.getpid(),
                "updated_at": time.time(),
            },
        )

    def close(self) -> None:
        if self.lock is not None:
            os.close(self.lock)
            self.lock = None
        os.close(self.fd)


def healthy(config: Settings) -> bool:
    fd, chain = directory(checked_path(config.state_dir), private=True)
    try:
        if json.loads(read_private_at(fd, "identity.json", limit=2048)) != {
            "binding": state_binding(config)
        }:
            return False
        lock = os.open("runtime.lock", os.O_RDONLY | FILE_FLAGS, dir_fd=fd)
        try:
            private_file(os.fstat(lock))
            if identity(os.fstat(lock)) != identity(
                os.stat("runtime.lock", dir_fd=fd, follow_symlinks=False)
            ):
                return False
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass  # A live local worker must still hold the lock.
            else:
                return False
        finally:
            os.close(lock)
        data = json.loads(read_private_at(fd, "health.json", limit=2048))
        fresh, current = directory(checked_path(config.state_dir), private=True)
        os.close(fresh)
        if chain != current or set(data) != {
            "schema",
            "module",
            "scope",
            "status",
            "pid",
            "updated_at",
        }:
            return False
        if (
            data["schema"] != 1
            or data["module"] != config.module
            or data["scope"] != "worker_pump_only"
            or data["status"] not in {"ready", "busy"}
            or type(data["pid"]) is not int
            or data["pid"] <= 0
            or type(data["updated_at"]) not in {float, int}
            or not 0 <= time.time() - data["updated_at"] <= config.health_max_age_seconds
        ):
            return False
        os.kill(data["pid"], 0)
        return True
    finally:
        os.close(fd)


class AttributionFetchUnavailable(ServiceUnavailable):
    """Only the existing attribution consumer's fetch can enter backoff."""


class PumpStorage(RemoteStorageClient):
    """Expose swallowed handler failures as generic pump failure, after SDK NACK."""

    def __init__(
        self, *args, stop: Event, state: State, admit: Callable[[], bool] | None = None, **kwargs
    ):
        self.stop, self.state, self.admit = stop, state, admit
        self.handler_failed = False
        self._storage_failure_noted = False
        super().__init__(*args, **kwargs)

    def _request(self, method, path, text=None, *, request_id=None):
        try:
            response = super()._request(method, path, text, request_id=request_id)
        except (ResourceLimit, CommitUnknown, ServiceUnavailable) as exc:
            if self.state.config.module == "attribution" and not self._storage_failure_noted:
                phase = {
                    "/v1/batches": "commit",
                    "/v1/snapshots": "create_snapshot",
                    "/v1/read": "read",
                    "/v1/consumers/fetch": "fetch",
                    "/v1/consumers/ack": "ack",
                    "/v1/consumers/nack": "nack",
                }.get(path)
                if phase is not None:
                    self._storage_failure_noted = True
                    code = (
                        "resource_limit"
                        if isinstance(exc, ResourceLimit)
                        else "commit_outcome_unknown"
                        if isinstance(exc, CommitUnknown)
                        else "storage_unavailable"
                    )
                    # Persist only closed metadata, never exception text, IDs or URLs.
                    with suppress(OSError, ValueError):
                        self.state.write(
                            "last_storage_failure.json",
                            {
                                "module": "attribution",
                                "phase": phase,
                                "code": code,
                                "observed_at": time.time(),
                            },
                        )
            if (
                self.state.config.module == "attribution"
                and method == "POST"
                and path == "/v1/consumers/fetch"
                and request_id is None
                and isinstance(exc, ServiceUnavailable)
            ):
                raise AttributionFetchUnavailable("attribution fetch unavailable") from None
            raise
        if self.state.config.transcript_course_sessions:
            # Successful authenticated Storage progress (including intent/return
            # CAS exchanges) keeps the local pump healthy. Never touch it while a
            # stalled call is in flight, and don't store any response data.
            self.state.health("busy")
        return response

    def snapshot(self, *, profile: SnapshotProfile | None = None):
        config = self.state.config
        if config.module in ("attribution", "recording_attribution", "location_attribution"):
            profile = config.module
        elif config.module == "extraction" and config.uses_transcript_evidence:
            profile = "transcript_extraction"
        elif profile == "transcript_extraction":
            raise ValueError("transcript_extraction_profile_requires_transcript_only")
        return super().snapshot(profile=profile)

    def subscribe(self, consumer, handler, *, event_types=None, from_beginning=False):
        if from_beginning or consumer != self.state.config.consumer:
            raise ValueError("unexpected_subscription")

        def guarded(event):
            try:
                # In managed mode this delivery was already admitted at poll.
                # Finish its handler and ACK/NACK even if stop arrived in fetch.
                if self.admit is None and self.stop.is_set():
                    raise RuntimeError("worker_stopping")
                handler(event)
            except Exception:
                self.handler_failed = True
                raise

        super().subscribe(consumer, guarded, event_types=event_types, from_beginning=False)

    def is_processed(self, consumer: str, event_id: str) -> bool:
        try:
            return super().is_processed(consumer, event_id)
        except Exception:
            # The SDK also NACKs read failures before entering the handler.
            self.handler_failed = True
            raise

    def poll_once(self, consumer: str | None = None) -> int:
        if consumer != self.state.config.consumer:
            raise ValueError("explicit_consumer_required")
        if self.stop.is_set():
            return 0
        self.state.health("busy")
        self._storage_failure_noted = False
        self.handler_failed = False
        # Logical admission of the remote poll (including its one fetch and
        # completion). The directory lock is released before any HTTP call.
        if self.admit is not None and (self.stop.is_set() or not self.admit()):
            return 0
        count = super().poll_once(consumer)
        if self.handler_failed and (self.admit is not None or not self.stop.is_set()):
            raise RuntimeError("worker_handler_failed")
        return count

    def poll_batch(self, consumer: str, *, max_deliveries: int) -> int:
        """Bound admission before a scheduler tick; never drain a live stream forever.

        Use the guarded poll path, not SDK run_until_idle (which bypasses this
        host's failure/stop checks). Idle or filtered progress yields to tick;
        an active stream still gets a tick after at most max_deliveries polls.
        """
        count = 0
        for _ in range(max_deliveries):
            if self.stop.is_set():
                break
            delivered = self.poll_once(consumer)
            count += delivered
            if not delivered:
                break
        return count


class BoundedExtraction(ExtractionService):
    """Host-only limits; existing process/schedule semantics are not reimplemented."""

    def __init__(
        self,
        *args,
        config: Settings,
        stop: Event,
        state: State,
        admit: Callable[[], bool] | None = None,
        **kwargs,
    ):
        super().__init__(
            *args,
            activity_min_duration_minutes=config.activity_min_duration_minutes,
            transcript_only=config.transcript_only,
            managed_recording_notes=config.managed_recording_notes,
            source_evidence=config.source_evidence,
            transcript_course_sessions=config.transcript_course_sessions,
            course_blocks=config.transcript_course_sessions,
            course_call_seconds=config.course_call_seconds,
            transcript_course_reextract=config.transcript_course_reextract,
            transcript_course_reextract_draft_sha256=config.transcript_course_reextract_draft_sha256,
            transcript_course_reextract_reconciled_run_ids=config.transcript_course_reextract_reconciled_run_ids,
            transcript_course_reextract_draft_spans=config.transcript_course_reextract_draft_spans,
            transcript_course_reextract_schema_discard_attestations=config.transcript_course_reextract_schema_discard_attestations,
            transcript_course_reextract_timeline=config.transcript_course_reextract_timeline,
            transcript_automatic_timeline=config.transcript_automatic_timeline,
            transcript_window_review_concurrency=config.transcript_window_review_concurrency,
            transcript_automatic_timeline_prewrite_pins=config.transcript_automatic_timeline_prewrite_pins,
            transcript_automatic_timeline_gaps=config.transcript_automatic_timeline_gaps,
            transcript_automatic_timeline_asr_gaps=config.transcript_automatic_timeline_asr_gaps,
            transcript_summary_rule_id=config.transcript_summary_rule_id,
            transcript_allowed_windows=config.transcript_windows,
            transcript_max_calls=DEFAULT_TRANSCRIPT_MAX_CALLS,
            lease_seconds=config.extraction_lease_seconds,
            **kwargs,
        )
        self.config, self.stop, self.state, self.admit = config, stop, state, admit

    def runs(self) -> list[SystemRecord]:
        found = []
        cursor = None
        seen = set()
        while True:
            page = self.storage.query(Query("extraction_run", limit=100, cursor=cursor))
            found.extend(item for item in page.items if isinstance(item, SystemRecord))
            if len(found) > self.config.max_records:
                raise RuntimeError("worker_record_limit")
            cursor = page.next_cursor
            if cursor is None:
                return found
            if cursor in seen or len(seen) >= self.config.max_records:
                raise RuntimeError("worker_page_limit")
            seen.add(cursor)

    def schedule(self, interval):
        if self.stop.is_set():
            return []
        return super().schedule(interval)

    def drain(self) -> None:
        if self.stop.is_set() or (self.admit is not None and not self.admit()):
            return
        processed = 0
        for run in self.runs():
            if self.stop.is_set():
                break
            status = run.payload["status"]
            deadline = run.payload.get("lease_until" if status == "running" else "retry_at")
            if status in TERMINAL or (deadline and datetime.fromisoformat(deadline) > self.clock()):
                continue
            self.state.health("busy")
            # This is logical admission of one synchronous stock process call.
            # Its remote CAS still fences run ownership; no directory lock spans
            # its HTTP preflight, claim, model calls, or completion.
            if self.admit is not None and (self.stop.is_set() or not self.admit()):
                break
            self.process(run.id)
            processed += 1
            if processed >= self.config.max_jobs_per_tick:
                break
        self.state.health("ready")


@contextmanager
def stopping(stop: Event) -> Iterator[None]:
    def request_stop(_signum, _frame):
        stop.set()

    previous = {}
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, request_stop)
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def run(config: Settings, stop: Event) -> None:
    _run(config, stop)


def run_extraction_tick(config: Settings, stop: Event, *, admit: Callable[[], bool]) -> bool:
    """Trusted managed-host path: run at most one stock tick, without a timer.

    Each successful hook call is the logical admission of one stock phase
    (e.g. one poll or one run). The host must release its lock before returning
    from the hook. Disabling later does not cancel an admitted phase.
    False means a gate denied (possibly after earlier work completed in this tick).
    """
    if config.module != "extraction" or config.schedule is not None:
        raise ValueError("managed_tick_requires_extraction_without_timer")
    # Managed dispatch must never fall back to general or legacy allowlisted
    # processing if a lane predates the profile or is misconfigured.
    if config.managed_recording_notes is None:
        raise ValueError("managed_tick_requires_recording_notes_profile")
    denied = False

    def gate() -> bool:
        nonlocal denied
        if stop.is_set() or not admit():
            denied = True
            return False
        return True

    _run(config, stop, admit=gate)
    return not denied and not stop.is_set()


def run_attribution_tick(config: Settings, stop: Event, *, admit: Callable[[], bool]) -> bool:
    """One managed, independently scoped recovery/subscription and at most one delivery."""
    if config.module not in {"recording_attribution", "location_attribution"}:
        raise ValueError("split_attribution_required")
    denied = False

    def gate() -> bool:
        nonlocal denied
        if denied or stop.is_set() or admit() is not True:
            denied = True
            return False
        return True

    if not gate():
        return False
    _run(config, stop, admit=gate)
    return not denied and not stop.is_set()


def run_existing_extraction_tick(
    config: Settings, stop: Event, *, admit: Callable[[], bool]
) -> bool:
    """Trusted retained-binding host ONLY; no managed profile conversion or timer.

    The host must verify the original config, state identity/lock and live owner
    before entry and at each admission. Keep schedule metadata intact, but do
    not activate it: _run's admitted path calls tick(service), never serve or
    schedule. Existing queued/scheduled jobs retain stock scope/recovery rules.
    False may follow completed work; exceptions never prove absence of effects.
    """
    if config.module != "extraction":
        raise ValueError("existing_tick_requires_extraction")
    denied = False

    def gate() -> bool:
        nonlocal denied
        if denied or stop.is_set() or admit() is not True:
            denied = True
            return False
        return True

    _run(config, stop, admit=gate, existing_state=True)
    return not denied and not stop.is_set()


def _run(
    config: Settings,
    stop: Event,
    *,
    admit: Callable[[], bool] | None = None,
    existing_state: bool = False,
) -> None:
    if stop.is_set() or (admit is not None and not admit()):
        return
    with ExitStack() as stack:
        state = State(config, existing_only=True) if existing_state else State(config)
        stack.callback(state.close)
        state.health("starting")
        try:
            client = PumpStorage(
                config.storage_token.get_secret_value(),
                config.storage_url,
                module=config.module,
                timeout=config.timeout,
                transport=httpx.HTTPTransport(retries=0, trust_env=False),
                stop=stop,
                state=state,
                **({"admit": admit} if admit is not None else {}),
            )
            stack.callback(client.close)
            if stop.is_set():
                state.health("stopped")
                return
            namespace = json.dumps(
                [config.journal_namespace, config.module, config.consumer, config.storage_url]
            )
            if config.module == "extraction":
                from ear_llm_gateway.client import GatewayClient

                assert config.gateway_url is not None and config.model is not None
                system = SYSTEM
                if config.transcript_course_sessions:
                    system += "\n" + COURSE_BLOCK_SYSTEM + COURSE_NOTE_SYSTEM
                elif config.uses_transcript_evidence:
                    system += (
                        "\nGroup the ordered utterances into coherent activities. "
                        "Usually one to three per short recording; use fewer where supported. "
                        "Do not invent activities to fill gaps. "
                        "Use privacy-preserving titles and descriptions; mask direct identifiers. "
                        "Cite a few representative evidence IDs, not all IDs."
                    )
                gateway = GatewayClient(
                    config.gateway_url,
                    config.storage_token.get_secret_value(),
                    model=config.model,
                    system=system,
                    timeout=config.effective_gateway_timeout,
                    transport=httpx.HTTPTransport(retries=0, trust_env=False),
                )
                stack.callback(gateway.close)
                service = BoundedExtraction(
                    client,
                    gateway,
                    config=config,
                    stop=stop,
                    state=state,
                    **({"admit": admit} if admit is not None else {}),
                )
                if admit is None:
                    serve(
                        service,
                        stop,
                        schedule=config.schedule.schedule() if config.schedule else None,
                        poll_seconds=config.poll_seconds,
                    )
                elif admit():
                    service.subscribe()
                    tick(service)
            else:
                if config.module in {
                    "attribution",
                    "recording_attribution",
                    "location_attribution",
                }:
                    from ear_storage_client.worker_transactions import (
                        CommitJournal as DomainJournal,
                    )

                    if config.module == "recording_attribution":
                        from ear_recording_attribution.service import (
                            AttributionService as VoiceService,
                        )

                        voice_journal = DomainJournal(state.path / "journal", namespace=namespace)
                        stack.callback(voice_journal.close)
                        worker = VoiceService.business(
                            client, config=config.recording_match_config(), journal=voice_journal
                        )
                    elif config.module == "location_attribution":
                        from ear_location_attribution.service import (
                            AttributionService as PlaceService,
                        )

                        place_journal = DomainJournal(state.path / "journal", namespace=namespace)
                        stack.callback(place_journal.close)
                        worker = PlaceService.business(
                            client, config=config.location_match_config(), journal=place_journal
                        )
                    else:
                        from ear_attribution.service import AttributionService
                        from ear_attribution.transactions import CommitJournal

                        journal = CommitJournal(state.path / "journal", namespace=namespace)
                        stack.callback(journal.close)
                        worker = AttributionService.business(
                            client, config=config.attribution_match_config(), journal=journal
                        )
                    if admit is not None and not admit():
                        state.health("stopped")
                        return
                    worker.subscribe(from_beginning=False)  # recovery MUST precede registration

                    def advance():
                        return None
                else:
                    from ear_dependency.journal import CommitJournal as DependencyJournal
                    from ear_dependency.remote import RemoteDependencyService

                    dependency_journal = DependencyJournal(
                        state.path / "journal", namespace=namespace
                    )
                    stack.callback(dependency_journal.close)
                    scheduler = RemoteDependencyService(
                        client,
                        journal=dependency_journal,
                        consumer=config.consumer,
                        max_records=config.max_records,
                    )
                    scheduler.subscribe()  # authority + recovery, never a visibility override
                    advance = scheduler.tick
                if admit is not None:
                    if config.module not in {"recording_attribution", "location_attribution"}:
                        raise ValueError("unsupported_managed_worker")
                    if admit():
                        client.poll_once(config.consumer)
                    state.health("stopped")
                    return
                fetch_failures = 0
                while not stop.is_set():
                    if config.module == "dependency":
                        client.poll_batch(
                            config.consumer, max_deliveries=config.max_events_per_tick
                        )
                    else:
                        try:
                            client.poll_once(config.consumer)
                        except AttributionFetchUnavailable:
                            if fetch_failures >= len(ATTRIBUTION_FETCH_BACKOFF):
                                raise
                            state.health("backoff")
                            stop.wait(ATTRIBUTION_FETCH_BACKOFF[fetch_failures])
                            fetch_failures += 1
                            continue
                        fetch_failures = 0
                    if not stop.is_set():
                        advance()
                        state.health("ready")
                    stop.wait(config.poll_seconds)
            state.health("stopped")
        except BaseException:
            state.health("failed")
            raise


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally echoes unknown argument values (potentially credentials).
        raise ValueError("invalid_arguments")


def main(argv: list[str] | None = None) -> int:
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", required=True, help="absolute path to owned 0600 JSON")
    parser.add_argument(
        "--healthcheck", action="store_true", help="local metadata only, no network"
    )
    parser.add_argument(
        "--check-attribution-journal",
        action="store_true",
        help="offline existing legacy journal preflight only; does not authorize cutover",
    )
    old_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        args = parser.parse_args(argv)
        config = load_config(args.config)
        if args.check_attribution_journal:
            if args.healthcheck or config.module != "attribution":
                raise ValueError("invalid_arguments")
            from ear_attribution.transactions import CommitJournal

            with ExitStack() as stack:
                state = State(config, existing_only=True)
                stack.callback(state.close)
                namespace = json.dumps(
                    [config.journal_namespace, config.module, config.consumer, config.storage_url]
                )
                stack.enter_context(
                    CommitJournal.hold_drained(state.path / "journal", namespace=namespace)
                )
                state.validate()
            return 0
        if args.healthcheck:
            return 0 if healthy(config) else 1
        stop = Event()
        with stopping(stop):
            run(config, stop)
        return 0
    except Exception:
        print(ERROR_METADATA, file=sys.stderr)
        return 1
    finally:
        logging.disable(old_logging)


if __name__ == "__main__":
    raise SystemExit(main())
