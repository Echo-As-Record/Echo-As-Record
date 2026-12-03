"""One cooperative slot for trusted, synchronous module adapters on a local filesystem.

All callers for the resource must use the same private, persistent directory and
lane registry. Never move the directory or replace/remove its lock or state while
in use. Probes are read-only; callbacks must finish their work before returning
(no detached work). This helper is not a job queue or an effect deduplicator.
"""

import fcntl
import json
import os
import re
import stat
import tempfile
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from threading import get_ident

_LANE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_TOKEN = re.compile(r"[0-9a-f]{32}")


class Readiness(Enum):
    READY = "ready"
    DISABLED = "disabled"
    UNREADY = "unready"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Snapshot:
    readiness: Readiness
    config: bytes = b""

    def __post_init__(self) -> None:
        if not isinstance(self.readiness, Readiness) or type(self.config) is not bytes:
            raise TypeError("expected a readiness value and immutable configuration bytes")


@dataclass(frozen=True, slots=True)
class Binding:
    lane: str
    snapshot: Callable[[], Snapshot]
    run: Callable[[Snapshot], object]


@dataclass(frozen=True, slots=True)
class Claim:
    lane: str
    token: str


@dataclass(frozen=True, slots=True)
class Lease:
    claim: Claim
    snapshot: Snapshot
    run: Callable[[], object]
    hold: Callable[[], None]


class SlotBusy(RuntimeError):
    """Another caller holds the lock; nothing was dispatched."""


class SlotHeld(RuntimeError):
    """A prior claim needs operator reconciliation; nothing was dispatched."""

    def __init__(self, claim: Claim) -> None:
        self.claim = claim
        super().__init__("slot has an unresolved claim")


class ReadinessUnknown(RuntimeError):
    """Strict acquisition stopped before dispatch."""

    def __init__(self, lane: str) -> None:
        self.lane = lane
        super().__init__(f"unknown readiness for lane {lane}")


class SlotStateError(RuntimeError):
    """Missing, invalid, or unexpectedly changed state; do not dispatch."""


@dataclass(frozen=True, slots=True)
class _State:
    last: str | None = None
    pending: Claim | None = None


def _lane_id(value: object) -> bool:
    return isinstance(value, str) and _LANE.fullmatch(value) is not None


class FairSlot:
    def __init__(self, directory: Path, bindings: Iterable[Binding]) -> None:
        self._directory = Path(directory).resolve(strict=True)
        info = self._directory.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("slot directory must be private and owned by the operator")
        by_lane = {}
        for binding in bindings:
            if not _lane_id(binding.lane) or binding.lane in by_lane:
                raise ValueError("expected unique registered lane IDs")
            if not callable(binding.snapshot) or not callable(binding.run):
                raise TypeError("expected trusted probe and module callbacks")
            by_lane[binding.lane] = binding
        self._bindings = tuple(by_lane[key] for key in sorted(by_lane))
        self._state_path = self._directory / "slot.json"

    @contextmanager
    def _locked(self) -> Iterator[None]:
        # The lock has a stable inode, separate from the atomically replaced state.
        owner_pid = os.getpid()
        fd = os.open(self._directory / "slot.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise SlotStateError("slot lock must be a regular file")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SlotBusy("slot is busy") from exc
            try:
                yield
            finally:
                if os.getpid() == owner_pid:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _read(self) -> _State:
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise SlotStateError("slot state missing; initialize only a new slot") from exc
        except ValueError as exc:
            raise SlotStateError("invalid slot state") from exc
        if (
            not isinstance(data, dict)
            or data.keys() != {"version", "last", "pending"}
            or type(data["version"]) is not int
            or data["version"] != 1
        ):
            raise SlotStateError("invalid slot state")
        last, pending = data["last"], data["pending"]
        if last is not None and not _lane_id(last):
            raise SlotStateError("invalid slot cursor")
        if pending is None:
            return _State(last)
        if (
            not isinstance(pending, dict)
            or pending.keys() != {"lane", "token"}
            or not _lane_id(pending["lane"])
            or pending["lane"] != last
            or not isinstance(pending["token"], str)
            or _TOKEN.fullmatch(pending["token"]) is None
        ):
            raise SlotStateError("invalid slot claim")
        return _State(last, Claim(pending["lane"], pending["token"]))

    def _write(self, state: _State) -> None:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self._directory, prefix=".slot-", delete=False
        ) as stream:
            temp = Path(stream.name)
            try:
                json.dump({"version": 1, **asdict(state)}, stream)
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                os.replace(temp, self._state_path)
                fd = os.open(self._directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                temp.unlink(missing_ok=True)

    def initialize(self) -> None:
        """Initialize a new slot once; never use this to recover a lost state file."""
        with self._locked():
            if os.path.lexists(self._state_path):
                raise SlotStateError("slot state already exists")
            self._write(_State())

    def pending(self) -> Claim | None:
        """Inspect a claim after the owner has released the lock (or died)."""
        with self._locked():
            return self._read().pending

    def resolve(self, token: str) -> None:
        """Release exactly this held claim after checking the worker and its effects."""
        with self._locked():
            state = self._read()
            if state.pending is None or state.pending.token != token:
                raise SlotStateError("no pending claim matches this token")
            self._write(_State(state.last))

    def _select(self, last: str | None, freeze: bool) -> tuple[Binding, Snapshot] | None:
        # Scan in ID order after the last grant, then wrap (even if that lane was removed).
        split = sum(last is not None and binding.lane <= last for binding in self._bindings)
        selected = None
        for binding in self._bindings[split:] + self._bindings[:split]:
            try:
                snapshot = binding.snapshot()
            except Exception:
                # Probe failures provide no evidence of readiness. Do not leak probe values.
                snapshot = Snapshot(Readiness.UNKNOWN)
            if not isinstance(snapshot, Snapshot) or snapshot.readiness is Readiness.UNKNOWN:
                if freeze:
                    raise ReadinessUnknown(binding.lane)
            elif snapshot.readiness is Readiness.READY and selected is None:
                selected = (binding, snapshot)
                if not freeze:
                    break
        return selected

    @contextmanager
    def acquire(self, *, freeze_on_unknown: bool = False) -> Iterator[Lease | None]:
        """Yield a single-use bound lease, or None if no lane is ready.

        Strict mode vetoes dispatch if any probe is unknown. Call ``lease.run()``
        synchronously inside the context and ``lease.hold()`` if effects are uncertain.
        An exception from the callback or context also leaves the claim held.
        """
        with self._locked():
            state = self._read()
            if state.pending is not None:
                raise SlotHeld(state.pending)
            selected = self._select(state.last, freeze_on_unknown)
            if selected is None:
                yield None
                return

            binding, snapshot = selected
            claim = Claim(binding.lane, uuid.uuid4().hex)
            self._write(_State(binding.lane, claim))
            owner_pid, owner_thread = os.getpid(), get_ident()
            active, used, held = True, False, False

            def check_active() -> None:
                if not active or (os.getpid(), get_ident()) != (owner_pid, owner_thread):
                    raise RuntimeError(
                        "lease is only valid in its acquiring context, process, and thread"
                    )

            def hold() -> None:
                nonlocal held
                check_active()
                held = True

            def run() -> object:
                nonlocal used
                check_active()
                if used or held:
                    raise RuntimeError("lease has already run or is held")
                used = True
                try:
                    return binding.run(snapshot)
                except BaseException:
                    hold()
                    raise

            try:
                yield Lease(claim, snapshot, run, hold)
            finally:
                active = False
            if not held and os.getpid() == owner_pid:
                self._write(_State(binding.lane))
