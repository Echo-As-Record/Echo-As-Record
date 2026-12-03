"""One synchronous stock extraction tick in a trusted mapped account view.

No scheduler, API entrypoint, deployment or fallback. A reviewed launcher binds
RO directory/ and config/, and RW extraction-state/ at /ear-c32. config/ holds
stock extraction.json and an independently launcher-attested binding.json:
version=1, subject, storage_url, gateway_url, storage_token, rule_id,
adapter_version, directory_device/inode and state_device/inode. Measure directory
identity in the authoritative API writer's view, not from a copied accounts file.
The binding must be verified against the host plan/role/rule receipts before
launch; it is NOT generated from the worker config or supplied by the handshake.
Only these exact roots are exposed; never mount an entire lane or host secrets.

The host supplies MappedWork.extraction_tick=bind_tick(fixed_launcher). Every
stock admission hook asks for a host veto, then decides locally under the real
AccountDirectory inode lock. No pipe/network/worker wait spans that lock. Later
disable/stop drains already admitted synchronous work; False may follow earlier
work in the same tick. A transport failure raises a closed, secret-free error:
it does not establish that work had no effect and must not trigger blind replay.
The runner must attest maps, mounts, bundle and endpoint ownership separately.
Host permit checks must be bounded below the 30-second local veto budget (the
stock lifecycle client alone permits 8 seconds). Host pipe reads/waits deliberately
have no kill deadline: a stalled launcher can stall its caller, and cancellation
requires launcher-specific proof that potentially admitted work has drained.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import selectors
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from threading import Event

from ear_api.account_directory import AccountDirectory
from ear_api.interaction_paths import (
    _directory,
    require_disjoint_settings,
    require_private_settings_root,
)
from ear_api.models import load_json_object
from ear_api.private_settings import PrivateSettingsFile
from ear_extraction.managed_notes import ManagedRecordingNotes
from ear_extraction.orchestration import CONSUMER
from pydantic import BaseModel, ConfigDict, Field, SecretStr

# The trusted bundle supplies this stock module, never a caller-selected worker.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from tools import mvp_worker
finally:
    sys.path.pop(0)

_UNAVAILABLE = "mapped_extraction_unavailable"
_ROOT = Path("/ear-c32")
_RO = ("directory", "config")
_RW = ("extraction-state",)
_GATE = b'{"status":"at_gate"}\n'
_CONTINUE = b"continue\n"  # A host continuation is not an account grant.
_HOST_VETO_SECONDS = 30
_OUTCOMES = {"tick": 0, "not_admitted": 3}


class ExtractionUnavailable(RuntimeError):
    """Closed error; outcome may be unknown, including after a partial tick."""


class ExtractionBinding(BaseModel):
    """Protected launcher assertion, independent of stock worker settings."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)
    version: int = Field(ge=1, le=1)
    subject: str = Field(pattern=r"\A[a-z0-9][a-z0-9_-]{0,31}\z")
    storage_url: str = Field(repr=False)
    gateway_url: str = Field(repr=False)
    storage_token: SecretStr = Field(repr=False)
    rule_id: str = Field(repr=False)
    adapter_version: str
    directory_device: int = Field(ge=0)
    directory_inode: int = Field(ge=1)
    state_device: int = Field(ge=0)
    state_inode: int = Field(ge=1)


class _PinnedDirectory(AccountDirectory):
    def __init__(self, path: Path, identity: tuple[int, int]):
        super().__init__(path)
        self._identity = identity

    def _read(self, directory: int):
        # Check the descriptor ACTUALLY locked by runtime_admission. The JSON
        # file itself is replaceable; the writer/reader directory must be shared.
        if _identity(os.fstat(directory)) != self._identity:
            raise ValueError(_UNAVAILABLE)
        return super()._read(directory)


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _root_identity(path: Path) -> tuple[int, int]:
    require_private_settings_root(path)
    with _directory(path, trusted_parents=True) as fd:
        return _identity(os.fstat(fd))


def _read(path: Path) -> bytes:
    store = PrivateSettingsFile(path, mvp_worker.MAX_CONFIG, _UNAVAILABLE, trusted_parents=True)
    with store.locked(write=False) as fd:
        data = store.read(fd)
    if data is None:
        raise ValueError(_UNAVAILABLE)
    return data


def _run_lane(root: Path, subject: str, stop: Event, permit: Callable[[], bool]) -> bool:
    if stop.is_set():
        return False
    roots = tuple(root / name for name in (*_RO, *_RW))
    identities = tuple(_root_identity(path) for path in roots)
    require_disjoint_settings((), None, roots, ())
    binding_path, config_path = root / "config/binding.json", root / "config/extraction.json"
    original_binding, original_config = _read(binding_path), _read(config_path)
    binding = ExtractionBinding.model_validate(
        load_json_object(original_binding, max_bytes=mvp_worker.MAX_CONFIG, authority=False)
    )
    config = mvp_worker.Settings.model_validate(
        load_json_object(original_config, max_bytes=mvp_worker.MAX_CONFIG, authority=False)
    )
    notes = ManagedRecordingNotes(rule_id=binding.rule_id, adapter_version=binding.adapter_version)
    if (
        binding.subject != subject
        or identities[0] != (binding.directory_device, binding.directory_inode)
        or identities[2] != (binding.state_device, binding.state_inode)
        or config.module != "extraction"
        or config.consumer != CONSUMER
        or config.storage_url != binding.storage_url
        or config.gateway_url != binding.gateway_url
        or config.storage_url == config.gateway_url
        or not hmac.compare_digest(
            config.storage_token.get_secret_value(), binding.storage_token.get_secret_value()
        )
        or config.state_dir != str(root / "extraction-state")
        or config.journal_namespace != subject
        or config.managed_recording_notes != notes
        or config.model != "default"
        or config.schedule is not None
        or config.max_jobs_per_tick != 1
        or config.max_events_per_tick != 1
    ):
        raise ValueError(_UNAVAILABLE)
    directory = _PinnedDirectory(root / "directory/accounts.json", identities[0])
    denied = False

    def admit() -> bool:
        nonlocal denied
        if denied or stop.is_set():
            denied = True
            return False
        # Handshake and all config I/O precede the short lifecycle decision.
        # Require literal True; truthy transport/status objects cannot authorize.
        if permit() is not True or stop.is_set():
            denied = True
            return False
        if (
            tuple(_root_identity(path) for path in roots) != identities
            or _read(binding_path) != original_binding
            or _read(config_path) != original_config
        ):
            raise ValueError(_UNAVAILABLE)
        with directory.runtime_admission(subject) as allowed:
            granted = allowed and not stop.is_set()
        denied = not granted
        return granted

    return mvp_worker.run_extraction_tick(config, stop, admit=admit)


def run_lane(root: Path, subject: str, stop: Event, *, permit: Callable[[], bool]) -> bool:
    """Trusted mapped-side call; runs real stock work, with no timer or detach."""
    try:
        return _run_lane(root, subject, stop, permit)
    except Exception:
        pass
    # Raise outside the handler: even exception context must not retain secrets.
    raise ExtractionUnavailable(_UNAVAILABLE)


def _launcher(launcher: Sequence[str]) -> tuple[str, ...]:
    if (
        isinstance(launcher, str | bytes)
        or not launcher
        or any(type(arg) is not str or not arg or "\0" in arg for arg in launcher)
        or not Path(launcher[0]).is_absolute()
    ):
        raise ExtractionUnavailable(_UNAVAILABLE)
    return tuple(launcher)


def _call_lane(launcher: tuple[str, ...], stop: Event, permit: Callable[[], bool]) -> bool:
    if stop.is_set():
        return False
    with subprocess.Popen(
        launcher,
        cwd="/",
        env={},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
        start_new_session=True,
    ) as child:
        assert child.stdin is not None and child.stdout is not None
        continued = False
        vetoed = False
        try:
            raw = child.stdout.readline(128)
            while raw == _GATE:
                if stop.is_set() or permit() is not True or stop.is_set():
                    vetoed = True
                    child.stdin.close()  # EOF is a veto, not a grant or a retry.
                    raw = child.stdout.readline(128)
                    break
                if child.stdin.write(_CONTINUE) != len(_CONTINUE):
                    raise OSError(_UNAVAILABLE)
                child.stdin.flush()
                continued = True
                raw = child.stdout.readline(128)
            child.stdin.close()
            extra = child.stdout.read(1) if raw.endswith(b"\n") else b"invalid"
        finally:
            child.stdin.close()
            child.stdout.close()
        code = child.wait()  # No timeout/kill: drain potentially admitted work.
    if not extra:
        for status, expected in _OUTCOMES.items():
            if (
                code == expected
                and raw == b'{"status":"' + status.encode("ascii") + b'"}\n'
                and (status == "not_admitted" or (continued and not vetoed))
            ):
                return status == "tick"
    raise ExtractionUnavailable(_UNAVAILABLE)


def call_lane(launcher: Sequence[str], stop: Event, permit: Callable[[], bool]) -> bool:
    """Host-side synchronous bridge; failure is unavailable, never a no-effect claim."""
    try:
        return _call_lane(_launcher(launcher), stop, permit)
    except Exception:
        pass
    raise ExtractionUnavailable(_UNAVAILABLE)


def bind_tick(launcher: Sequence[str]) -> Callable[[Event, Callable[[], bool]], bool]:
    """Freeze a reviewed launcher for MappedWork.extraction_tick (no launch yet)."""
    fixed = _launcher(launcher)

    def extraction_tick(stop: Event, permit: Callable[[], bool]) -> bool:
        return call_lane(fixed, stop, permit)

    return extraction_tick


def _permit() -> bool:
    fd = sys.stdin.fileno()
    sys.stdout.buffer.write(_GATE)
    sys.stdout.buffer.flush()
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        return (
            bool(selector.select(_HOST_VETO_SECONDS))
            and os.read(fd, len(_CONTINUE) + 1) == _CONTINUE
        )


def _posture(root: Path) -> None:
    if (
        os.getresuid() != (10001,) * 3
        or os.getresgid() != (10001,) * 3
        or set(os.getgroups()) - {10001}
    ):
        raise ValueError(_UNAVAILABLE)
    with open("/proc/self/status") as info:
        fields = dict(line.rstrip().split(":", 1) for line in info)
    if fields["NoNewPrivs"].strip() != "1" or any(
        int(fields[key], 16) for key in ("CapEff", "CapPrm", "CapBnd", "CapAmb", "CapInh")
    ):
        raise ValueError(_UNAVAILABLE)
    for name in (*_RO, *_RW):
        if bool(os.statvfs(root / name).f_flag & os.ST_RDONLY) != (name in _RO):
            raise ValueError(_UNAVAILABLE)


def main() -> int:
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    stop = Event()
    try:
        if sys.platform != "linux" or len(sys.argv) != 2:
            raise ValueError(_UNAVAILABLE)
        os.umask(0o077)
        with mvp_worker.stopping(stop):
            _posture(_ROOT)
            ticked = run_lane(_ROOT, sys.argv[1], stop, permit=_permit)
        status = "tick" if ticked else "not_admitted"
    except Exception:
        status = "unavailable"
    finally:
        logging.disable(previous)
    print(json.dumps({"status": status}, separators=(",", ":")), flush=True)
    return _OUTCOMES.get(status, 1)


if __name__ == "__main__":
    raise SystemExit(main())
