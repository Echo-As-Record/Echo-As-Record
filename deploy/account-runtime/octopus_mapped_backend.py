#!/usr/bin/env python3
"""Concrete split-UID C32 backend; the Runtime owns admission and the smoke lock.

Only host control receipts are opened here. Mapped private configuration and
runtime directory pins travel over the trusted worker's bounded private pipes.
The supplied attest callable is the concrete Runtime API/view attestation, not
an alternative service/worker implementation. Directory argv belongs to Runtime.
The host Gateway wrapper must allow reviewed newuidmap/newgidmap privilege;
NoNewPrivileges is enforced by the launcher AFTER mapping, not on that host unit.

Gateway units run this file with the pinned --gateway (legacy) or --fresh-gateway
entrypoint and HOST_LANE_ROOT. The fresh wrapper gates independent restarts. Provision persists
an intent before starting the unit; the wrapper durably spends a one-time start
fence BEFORE Popen. Only that first invocation may select --initialize. Every
restart is normal, even if the HTTP-ready receipt was lost. A pre-journal crash
is UNKNOWN, never permission to initialize again. The mapped Gateway alone opens
and verifies its journal, including its complete inode receipt on restart.

Gateway stop uses the inherited private stdin pipe, NEVER a signal to PID 1 or
work. The fixed worker closes admission, drains accepted requests and closes its
writer/journal before acknowledging on private stdout. Host success requires
that acknowledgement AND joining the launcher/reaper. EOF/malformed frames are
unknown failures, not proof of a graceful stop. No kill/group/timeout fallback.
KillMode=process, TimeoutStopSec=infinity and SendSIGKILL=no remain mandatory.
Do not stop Storage underneath an admitted Gateway writer. External SIGKILL of
PID 1 still destroys its namespace and is outside this guarantee.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import secrets
import selectors
import signal
import stat
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from typing import cast

import mapped_extraction
import octopus_mapped_launcher as launcher
import provision_local as local
from clean_network_guard import guard as network_guard
from ear_api.interaction_paths import _directory, require_private_settings_root
from ear_api.models import load_json_object
from ear_api.private_settings import PrivateSettingsFile
from fair_slot import Readiness
from managed_directory_client import ManagedDirectoryClient
from managed_runtime import MappedWork
from mapped_layout_client import MappedLayoutClient
from octopus_mapped_worker import Configuration, GatewayProof, WorkerRequest
from provision_accounts import (
    HostInventory,
    Lane,
    Plan,
    UnknownOutcome,
    VerifiedLane,
    _encode,
    _mapped_fingerprint,
    _require_control_lane,
    read_document,
    write_document,
    write_fixed,
)
from warm_mapped_helpers import active_pool

_ERROR = "mapped backend unavailable"
_ASSEMBLY = "lane-launch.json"
_INTENT = "gateway-intent.json"
_STARTED = "gateway-start.intent.json"
_READY = "gateway-ready.json"
_LIVE = "gateway-live.json"
_FRAME_LIMIT = 512
_PROC = Path("/proc")
_LIVE_TIMEOUT = 9.0
_ROOTS = ("resources", "directory", "policy", "registry")
_ADDED = (
    "recording-config",
    "scratch",
    "worker-policy",
    "extraction-config",
    "extraction-state",
    "gateway-journal",
    "gateway-writer",
)
_PINS = (*_ROOTS, "root", "spool", "blobs", "model-profile", *_ADDED)
_WORKER = "/opt/ear-c32/octopus_mapped_worker.py"
_SERVICES = "/opt/ear-c32/octopus_mapped_services.py"
_RECORDING = "/opt/ear-c32/octopus_mapped_recording.py"
_EXTRACTION = "/opt/ear-c32/mapped_extraction.py"
_SHIMS = tuple(f"/opt/ear-c32/offline/{name}" for name in ("ffmpeg", "ffprobe", "recognize"))
_REQUEST_LIMIT = 32768
_REPLY_LIMIT = 8192
_HELPER_TIMEOUT = 15.0
_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
# Keep exclusive pre-replay binds (no REUSEADDR/REUSEPORT). A failed bind may
# inherit TIME_WAIT from an old non-reuse listener. Space EVERY automatic retry
# beyond the start-limit window, not three failures in six seconds. If the port
# remains busy, further retries stay safe; 65s is not a promise of port release.
_RESTART_SECONDS = 65
_START_LIMIT_SECONDS = 60


def _require(ok: bool) -> None:
    if not ok:
        raise UnknownOutcome(_ERROR)


def _absolute(path: Path) -> None:
    _require(path.is_absolute() and bool(path.name) and ".." not in path.parts)
    _require(bool(re.fullmatch(r"/[A-Za-z0-9_./-]+", str(path))))


def _marker(lane: Lane, assembly: launcher.AssemblyConfig) -> dict:
    return {
        "version": 1,
        "subject": lane.plan.subject,
        "claim": lane.plan.claim,
        "assembly_sha256": hashlib.sha256(_encode(asdict(assembly))).hexdigest(),
    }


@contextmanager
def _draining_signals() -> Iterator[list[bool]]:
    stopped = [False]
    pending: list[BaseException] = []

    def stop(signum: int, frame: object) -> None:
        stopped[0] = True
        # Preserve the supervisor's stop Event (including nested drain scopes).
        # SIG_DFL/SIG_IGN are sentinels, never signals to forward to the child.
        handler = previous.get(signum)
        if callable(handler):
            try:
                handler(signum, frame)
            except BaseException as exc:
                # Even a raising handler must not interrupt Popen before we own
                # its child or bypass the caller's synchronous drain/join.
                if not pending:
                    pending.append(exc)

    previous = {}
    try:
        for signum in _SIGNALS:
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, stop)
        yield stopped
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        if pending:
            raise pending[0]


def _wait(proc: subprocess.Popen) -> int:
    while True:
        try:
            return proc.wait()  # No timeout, cancellation, kill or detach.
        except InterruptedError:
            continue


def _helper_exchange(
    argv: tuple[str, ...], data: bytes, *, directory_projection: bool = False
) -> dict:
    """Bound output in memory, reject late replies, and still join the trusted helper.

    The fixed helper has its own alarm. A transport deadline/oversized reply is
    UNKNOWN, not proof that prepare did not commit. Never kill the namespace's
    PID 1 to implement a host timeout. No stderr or exception text is exposed.
    """
    # The directory protocol pages large projections; other fixed ops retain 8 KiB.
    limit = 24 * 1024 if directory_projection else _REPLY_LIMIT
    # Only the attested fixed purge selector gets the 120 s helper/135 s transport pair.
    timeout = 135.0 if argv[-2:] == ("purge", "/ear-c32/api-config/api.json") else _HELPER_TIMEOUT
    _require(len(data) <= _REQUEST_LIMIT)
    try:
        with _draining_signals() as stopped:
            _require(not stopped[0])
            pool = active_pool.get()
            if pool is not None and pool.supports(argv):
                raw = pool.exchange(
                    argv,
                    data,
                    timeout=timeout,
                    reply_limit=limit,
                    permit=lambda: not stopped[0],
                )
                _require(not stopped[0])
                return load_json_object(raw.decode("utf-8"), max_bytes=limit, authority=False)
            proc = subprocess.Popen(
                argv,
                cwd="/",
                env={},
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
                close_fds=True,
                start_new_session=True,
            )
            assert proc.stdin is not None and proc.stdout is not None
            deadline = monotonic() + timeout
            try:
                with proc.stdin:
                    view = memoryview(data)
                    while view:
                        count = proc.stdin.write(view)
                        _require(type(count) is int and count > 0)
                        view = view[count:]
                reply = bytearray()
                with proc.stdout, selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    while True:
                        _require(not stopped[0] and monotonic() < deadline)
                        _require(bool(selector.select(max(0, deadline - monotonic()))))
                        chunk = os.read(proc.stdout.fileno(), limit + 1 - len(reply))
                        if not chunk:
                            break
                        reply.extend(chunk)
                        _require(len(reply) <= limit)
                _require(_wait(proc) == 0 and not stopped[0] and monotonic() < deadline)
                return load_json_object(reply.decode("utf-8"), max_bytes=limit, authority=False)
            finally:
                proc.stdin.close()
                proc.stdout.close()
                _wait(proc)
    except Exception:
        raise UnknownOutcome(_ERROR) from None


def _proc_text(pid: int, name: str) -> str:
    # Scanning ONLY reads stat/status; maps are read ONLY for the proven worker.
    # Never cmdline, environ, fd, root or other secret-bearing process files.
    _require(type(pid) is int and pid > 0 and name in {"stat", "status", "uid_map", "gid_map"})
    with (_PROC / str(pid) / name).open("r", encoding="ascii") as handle:
        text = handle.read(65537)
    _require(len(text) <= 65536)
    return text


def _process(pid: int) -> dict:
    before = _proc_text(pid, "stat")
    fields = before.rsplit(")", 1)[1].split()
    _require(int(before.split("(", 1)[0]) == pid and fields[0] not in {"Z", "X", "x"})
    status = dict(
        line.split(":", 1) for line in _proc_text(pid, "status").splitlines() if ":" in line
    )
    _require(int(status["Pid"]) == pid and int(status["PPid"]) == int(fields[1]))
    nspid = [int(n) for n in status["NSpid"].split()]
    _require(bool(nspid) and nspid[0] == pid and all(n > 0 for n in nspid))
    start = int(fields[19])  # Linux stat field 22; comm may contain spaces/parentheses.
    after = _proc_text(pid, "stat")
    final = after.rsplit(")", 1)[1].split()
    _require(start > 0 and int(after.split("(", 1)[0]) == pid)
    _require(final[0] not in {"Z", "X", "x"} and final[1] == fields[1] and final[19] == fields[19])
    return {
        "pid": pid,
        "ppid": int(fields[1]),
        "startticks": start,
        "nspid": nspid,
        "uids": [int(n) for n in status["Uid"].split()],
        "gids": [int(n) for n in status["Gid"].split()],
        "safe": status["NoNewPrivs"].strip() == "1"
        and not status["Groups"].split()
        and all(
            int(status[key], 16) == 0 for key in ("CapEff", "CapPrm", "CapBnd", "CapAmb", "CapInh")
        ),
    }


def _pid_identity(process: dict) -> dict:
    return {key: process[key] for key in ("pid", "startticks")}


def _identity_shape(identity: dict) -> None:
    _require(type(identity) is dict and set(identity) == {"pid", "startticks"})
    _require(all(type(n) is int and 0 < n <= 9223372036854775807 for n in identity.values()))


def _gateway_tree(wrapper: dict, launched: dict, gateway: dict, proof: GatewayProof) -> None:
    for identity in (wrapper, launched, gateway):
        _identity_shape(identity)
    snapshots = [_process(identity["pid"]) for identity in (wrapper, launched, gateway)]
    host, parent, work = snapshots
    _require(
        all(
            _pid_identity(actual) == expected
            for actual, expected in zip(snapshots, (wrapper, launched, gateway), strict=True)
        )
    )
    _require(host["uids"] == parent["uids"] == [launcher.HOST_ID] * 4)
    _require(parent["ppid"] == host["pid"] and host["startticks"] <= parent["startticks"])
    _require(work["uids"] == work["gids"] == [launcher.MAPPED_HOST_ID] * 4 and work["safe"])
    _require(len(work["nspid"]) > 1 and work["nspid"][-1] == proof.pid)
    init = _process(work["ppid"])
    _require(len(init["nspid"]) == len(work["nspid"]) and init["nspid"][-1] == 1)
    _require(init["nspid"][1:-1] == work["nspid"][1:-1])
    current = work
    seen = {work["pid"]}
    for _ in range(64):
        if current["pid"] == parent["pid"]:
            break
        ancestor = _process(current["ppid"])
        _require(ancestor["pid"] not in seen and ancestor["startticks"] <= current["startticks"])
        seen.add(ancestor["pid"])
        snapshots.append(ancestor)
        current = ancestor
    else:
        raise UnknownOutcome(_ERROR)
    _require(work["pid"] != parent["pid"])
    for name in ("uid_map", "gid_map"):
        launcher.parse_id_map(_proc_text(work["pid"], name))
    # Recheck every traversed identity after maps/tree reads (no PID reuse adoption).
    _require(all(_process(item["pid"]) == item for item in snapshots))


def _find_gateway(wrapper: dict, launched: dict, proof: GatewayProof) -> dict:
    matches = []
    for entry in _PROC.iterdir():
        if not entry.name.isascii() or not entry.name.isdecimal():
            continue
        try:
            work = _process(int(entry.name))
            if work["nspid"][-1] != proof.pid or work["uids"] != [launcher.MAPPED_HOST_ID] * 4:
                continue
            identity = _pid_identity(work)
            _gateway_tree(wrapper, launched, identity, proof)
            matches.append(identity)
        except (OSError, ValueError, KeyError, IndexError, UnknownOutcome):
            continue  # Unreadable/unrelated/vanished processes are never evidence.
    _require(len(matches) == 1)
    return matches[0]


def _live_store(root: Path) -> PrivateSettingsFile:
    return PrivateSettingsFile(root / _LIVE, 4096, _ERROR, trusted_parents=True)


def _read_live(root: Path) -> dict | None:
    store = _live_store(root)
    with store.locked(write=False) as directory:
        raw = store.read(directory)
    return (
        None
        if raw is None
        else load_json_object(raw.decode("utf-8"), max_bytes=4096, authority=False)
    )


def _replace_live(root: Path, live: dict, *, owner: dict | None = None) -> None:
    store = _live_store(root)
    with store.locked(write=True) as directory:
        raw = store.read(directory)
        if owner is not None:
            old = (
                None
                if raw is None
                else load_json_object(raw.decode("utf-8"), max_bytes=4096, authority=False)
            )
            _require(old is not None and all(old.get(k) == owner[k] for k in ("nonce", "wrapper")))
        store.write(directory, _encode(live))  # Mutable host-protected receipt; NOT write_fixed.


def _clear_live(root: Path, owner: dict) -> None:
    store = _live_store(root)
    with store.locked(write=True) as directory:
        raw = store.read(directory)
        old = (
            None
            if raw is None
            else load_json_object(raw.decode("utf-8"), max_bytes=4096, authority=False)
        )
        if old is not None and all(old.get(k) == owner[k] for k in ("nonce", "wrapper")):
            os.unlink(_LIVE, dir_fd=directory)
            os.fsync(directory)


class _DrainingServices(local.SystemdServices):
    """Independent fixed transient units; reject changed entrypoints/stop posture."""

    no_new_privileges = True

    def __call__(self, lane: Lane) -> None:
        unit = self.unit(lane)
        label = "Ear mapped C32 " + lane.plan.claim + " " + unit.rsplit("_", 1)[-1]
        state = local._command(
            [
                "/usr/bin/systemctl",
                "--user",
                "show",
                "--property=LoadState,ActiveState,Description,Transient,DropInPaths,"
                "KillMode,TimeoutStopUSec,SendSIGKILL,NoNewPrivileges,"
                "Restart,RestartUSec,StartLimitIntervalUSec,StartLimitBurst",
                unit,
            ]
        )
        captured = dict(line.split("=", 1) for line in state.stdout.splitlines() if "=" in line)
        if captured.get("LoadState") == "not-found":
            result = local._command(
                [
                    "/usr/bin/systemd-run",
                    "--user",
                    "--quiet",
                    "--unit",
                    unit,
                    "--description",
                    label,
                    "--property=UMask=0077",
                    "--property=StandardOutput=null",
                    "--property=StandardError=null",
                    "--property=KillMode=process",
                    "--property=TimeoutStopSec=infinity",
                    "--property=SendSIGKILL=no",
                    "--property=MemoryMax=384M",
                    "--property=TasksMax=64",
                    "--property=NoNewPrivileges=" + ("yes" if self.no_new_privileges else "no"),
                    "--property=Restart=on-failure",
                    f"--property=RestartSec={_RESTART_SECONDS}s",
                    "--property=CPUQuota=100%",
                    f"--property=StartLimitIntervalSec={_START_LIMIT_SECONDS}",
                    "--property=StartLimitBurst=3",
                    *self.argv(lane),
                ]
            )
        elif state.returncode or captured.get("LoadState") != "loaded":
            raise UnknownOutcome(_ERROR)
        else:
            _require(
                captured.get("Description") == label
                and captured.get("Transient") == "yes"
                and captured.get("DropInPaths") == ""
                and captured.get("KillMode") == "process"
                and captured.get("TimeoutStopUSec") == "infinity"
                and captured.get("SendSIGKILL") == "no"
                and captured.get("NoNewPrivileges") == ("yes" if self.no_new_privileges else "no")
                and captured.get("Restart") == "on-failure"
                and captured.get("RestartUSec") == "1min 5s"
                and captured.get("StartLimitIntervalUSec") == "1min"
                and captured.get("StartLimitBurst") == "3"
            )
            self._verify_unit(unit, lane)
            if captured.get("ActiveState") in {"active", "activating"}:
                return
            # A draining wrapper is still the owner; never start a second one.
            _require(captured.get("ActiveState") in {"inactive", "failed"})
            result = local._command(["/usr/bin/systemctl", "--user", "start", unit])
        _require(result.returncode == 0)


class StorageServices(_DrainingServices):
    """Host Storage and relay ONLY; never reuse the old all-in-one unit."""

    @staticmethod
    def unit(lane: Lane) -> str:
        return lane.plan.name + "_storage.service"

    @staticmethod
    def argv(lane: Lane) -> list[str]:
        return [
            sys.executable,
            "-E",
            "-s",
            "-B",
            str(Path(__file__).with_name("octopus_mapped_services.py").resolve()),
            "host",
            str(lane.root),
        ]


class GatewayServices(_DrainingServices):
    # newuidmap/newgidmap MUST acquire their reviewed setuid privilege to create
    # the userns. Host-side NNP would disable them. Launcher drops capabilities
    # and sets NNP inside that namespace before running the mapped Gateway.
    no_new_privileges = False

    @staticmethod
    def unit(lane: Lane) -> str:
        return lane.plan.name + "_gateway.service"

    @staticmethod
    def argv(lane: Lane) -> list[str]:
        # Keep the network gate on independent user-systemd restarts too.
        # No initialize selector, credential or private mapped path in unit argv.
        return [
            sys.executable,
            "-E",
            "-s",
            "-B",
            str(Path(__file__).resolve()),
            "--gateway",
            str(lane.root),
        ]


class FreshGatewayServices(GatewayServices):
    @staticmethod
    def argv(lane: Lane) -> list[str]:
        return [*GatewayServices.argv(lane)[:-2], "--fresh-gateway", str(lane.root)]


class OctopusMappedBackend(local.LocalLaneBackend):
    """Use only the same-UID HOST helpers from LocalLaneBackend, never its flows."""

    def __init__(
        self,
        inventory: HostInventory,
        *,
        assembly_path: Path,
        attest: Callable[[], None],
        layout: MappedLayoutClient,
        fresh_network: bool = False,
        broker_target: Callable[[], local._DockerTarget] | None = None,
        purge_only: bool = False,
    ) -> None:
        inventory.require_managed_nats()
        _absolute(assembly_path)
        _require(
            inventory.nats_docker_mode == "octopus-rootless"
            and inventory.api_host_uid == launcher.MAPPED_HOST_ID
            and inventory.materials_policy_file is None
            and isinstance(layout, MappedLayoutClient)
            and layout.inventory is inventory
            and callable(attest)
        )
        # Intentionally no LocalLaneBackend.__init__/__call__/resume invocation.
        self.inventory = inventory
        self.assembly_path = assembly_path
        self.attest = attest
        self.layout = layout
        self.services = StorageServices()
        _require(not purge_only or (fresh_network and broker_target is not None))
        self.purge_only = purge_only
        self.fresh_network = fresh_network
        self._selected_broker = broker_target
        self.gateway_services = FreshGatewayServices() if fresh_network else GatewayServices()

    def _broker_target(self):
        if self.fresh_network:
            _require(self._selected_broker is not None)
            assert self._selected_broker is not None
            return self._selected_broker()
        _require(self._selected_broker is None)
        return local._broker_target(self.inventory.nats_docker_mode)

    def _view(self) -> None:
        try:
            _require(self.attest() is None)
            self.layout.check_view(self.inventory)
        except Exception:
            raise UnknownOutcome(_ERROR) from None

    def _global(self) -> launcher.AssemblyConfig:
        config = launcher.load_assembly(self.assembly_path)
        sources = {
            "resources": self.layout.resource_root,
            "directory": self.inventory.account_directory_file.parent,
            "policy": self.inventory.policy_root,
            "registry": self.inventory.managed_runtime_directory,
        }
        for operation in ("service_prepare", "service_verify"):
            spec = config.select(operation)
            _require(spec.entrypoint == _WORKER and not spec.arguments)
            _require(len(spec.binds) == len(_ROOTS))
            binds = {b.target: b for b in spec.binds}
            _require(set(binds) == {f"/ear-c32/{name}" for name in _ROOTS})
            for name, source in sources.items():
                binding = binds[f"/ear-c32/{name}"]
                _require(binding.source == str(source))
                _require(
                    binding.read_only == (name != "resources" or operation != "service_prepare")
                )
        before = {b.target: b.pin for b in config.select("service_prepare").binds}
        _require(before == {b.target: b.pin for b in config.select("service_verify").binds})
        return config

    def check_launches(
        self,
        inventory: HostInventory,
        directory: ManagedDirectoryClient,
        layout: object,
    ) -> bool:
        # Attest on EVERY invocation, even a mismatched supplied object. Runtime
        # owns directory argv validation; equality is insufficient for inventory/layout.
        self._view()
        _require(inventory is self.inventory and layout is self.layout)
        _require(isinstance(directory, ManagedDirectoryClient))
        self._global()
        network_guard(
            self.inventory.managed_runtime_resources_directory,
            register=not self.purge_only,
            fresh=self.fresh_network,
        )
        return True

    def _bound(self, lane: Lane, check: Callable[[], None]) -> None:
        check()
        self._view()
        _require(
            lane.root == self.inventory.managed_runtime_resources_directory / lane.plan.subject
        )
        require_private_settings_root(lane.root)
        _require_control_lane(lane)
        _require(
            lane.plan.fingerprint == _mapped_fingerprint(self.inventory, self.layout.resource_root)
        )
        _require(read_document(lane.root / "plan.json") == lane.plan.model_dump(mode="json"))
        check()

    def _configuration(self, lane: Lane, entries: dict, rule_id: str) -> Configuration:
        profile = self.inventory.recording.adapter_version
        return Configuration(
            recording={
                "spool_root": "/ear-c32/spool",
                "scratch_dir": "/ear-c32/scratch",
                "module_state_dir": "/ear-c32/worker-policy",
                "offline_isolated": True,
                "adapter_version": profile,
                "launcher_argv": [_SHIMS[2]],
                "ffmpeg_path": _SHIMS[0],
                "ffprobe_path": _SHIMS[1],
                "storage_url": lane.plan.storage_url,
                "storage_token": entries["recording"]["token"],
            },
            extraction={
                "module": "extraction",
                "storage_url": lane.plan.storage_url,
                "storage_token": entries["extraction"]["token"],
                "consumer": local.CONSUMER,
                "journal_namespace": lane.plan.subject,
                "state_dir": "/ear-c32/extraction-state",
                "gateway_url": lane.plan.gateway_url,
                "model": "default",
                "schedule": None,
                "max_jobs_per_tick": 1,
                "max_events_per_tick": 1,
                "activity_min_duration_minutes": 1,
                "managed_recording_notes": {"rule_id": rule_id, "adapter_version": profile},
            },
            writer={
                "version": 1,
                "subject": lane.plan.subject,
                "storage_url": lane.plan.storage_url,
                "gateway_port": lane.plan.gateway_port,
                "storage_token": entries["llm_gateway"]["token"],
                "approved_base_urls": list(self.inventory.approved_model_base_urls),
            },
        )

    def _worker(
        self,
        lane: Lane,
        op: str,
        configuration: Configuration | None = None,
        *,
        publication: dict | None = None,
        gateway_proof: GatewayProof | None = None,
    ) -> dict:
        self._view()
        base = self._global()
        fields: dict[str, object] = dict(
            version=1, op=op, subject=lane.plan.subject, claim=lane.plan.claim
        )
        if configuration is not None:
            fields["configuration"] = configuration
        if publication is not None:
            fields["publication"] = publication
        if gateway_proof is not None:
            fields["gateway_proof"] = gateway_proof
        request = WorkerRequest.model_validate(fields)
        operation = "service_prepare" if op == "prepare" else "service_verify"
        argv = launcher.build_argv(self.assembly_path, operation)
        result = _helper_exchange(argv, request.model_dump_json(exclude_none=True).encode() + b"\n")
        if op == "probe":
            _require(set(result) == {"status"} and result["status"] in {"ready", "disabled"})
            return result
        _require(set(result) == {"status", "pins"})
        _require(result["status"] == ("prepared" if op == "prepare" else "verified"))
        raw = result["pins"]
        _require(type(raw) is dict and set(raw) == set(_PINS))
        pins = {}
        for name, values in raw.items():
            _require(type(values) is list and len(values) == 5)
            numbers = cast(list[int], values)
            _require(all(type(value) is int and value >= 0 for value in numbers))
            dev, ino, uid, gid, mode = numbers
            _require(ino > 0 and (uid, gid, mode) == (10001, 10001, stat.S_IFDIR | 0o700))
            pins[name] = launcher.InodePin(dev, ino, 110000, 110000, mode)
        _require(len({(pin.dev, pin.ino) for pin in pins.values()}) == len(pins))
        global_pins = {
            b.target.removeprefix("/ear-c32/"): b.pin for b in base.select(operation).binds
        }
        _require(all(pins[name] == pin for name, pin in global_pins.items()))
        return pins

    def _assembly(self, lane: Lane, pins: dict) -> launcher.AssemblyConfig:
        base = self._global()
        sources = {
            "directory": self.inventory.account_directory_file.parent,
            "policy": self.inventory.policy_root,
        }
        mapped = self.layout.resource_root / lane.plan.subject

        def bind(name: str, target: str, read_only: bool) -> launcher.DirectoryBind:
            return launcher.DirectoryBind(
                str(sources[name] if name in sources else mapped / name),
                "/ear-c32/" + target,
                pins[name],
                read_only,
            )

        subject = lane.plan.subject
        workers = ()
        # Fresh binding currently admits account services only. A protected
        # profile/settings receipt is not a per-request grant to old RPC lanes.
        # Do not even inspect the legacy socket directories in this mode.
        if not self.fresh_network:
            recording = (
                *(bind(n, n, True) for n in ("directory", "policy")),
                bind("recording-config", "config", True),
                *(bind(n, n, False) for n in ("spool", "scratch", "worker-policy")),
            )
            for source, target in launcher._RECORDING_BINDS:
                with launcher._open_chain(source, protected=True) as fd:
                    pin = launcher.InodePin.capture(os.fstat(fd))
                recording += (launcher.DirectoryBind(source, target, pin, True),)
            extraction = (
                bind("directory", "directory", True),
                bind("extraction-config", "config", True),
                bind("extraction-state", "extraction-state", False),
            )
            workers = (
                launcher.LaunchSpec("recording", subject, (), _RECORDING, (subject,), recording),
                launcher.LaunchSpec(
                    "service_verify", subject, ("extraction",), _EXTRACTION, (subject,), extraction
                ),
            )
        gateway = (
            bind("model-profile", "profile", True),
            bind("gateway-journal", "journal", False),
            bind("gateway-writer", "writer", True),
        )
        return replace(
            base,
            launches=(
                *workers,
                launcher.LaunchSpec(
                    "gateway", subject, (), _SERVICES, ("gateway", subject), gateway
                ),
                launcher.LaunchSpec(
                    "gateway",
                    subject,
                    ("--initialize",),
                    _SERVICES,
                    ("gateway", subject, "--initialize"),
                    gateway,
                ),
            ),
        )

    def _services_document(self, dsn: str) -> dict:
        return {
            "dsn": dsn,
            "approved_base_urls": list(self.inventory.approved_model_base_urls),
            "recording_profile": self.inventory.recording.adapter_version.split("+", 1)[1],
        }

    def _broker(self, lane: Lane, check: Callable[[], None], target, *, consumer=None) -> None:
        # _broker's same-UID compatibility guard predates mapped fingerprints.
        # The original plan was verified by _bound; ONLY this in-memory view
        # carries its legacy fingerprint. Root/claim/ports/credentials are exact.
        compatible = Lane(
            lane.plan.model_copy(update={"fingerprint": self.inventory.fingerprint()}), lane.root
        )
        local._broker(self.inventory, compatible, check, target=target, consumer=consumer)

    def _gateway_main(self, lane: Lane) -> int:
        unit = GatewayServices.unit(lane)
        result = local._command(
            [
                "/usr/bin/systemctl",
                "--user",
                "show",
                "--property=LoadState,ActiveState,MainPID,KillMode,TimeoutStopUSec,SendSIGKILL",
                unit,
            ]
        )
        state = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        _require(
            result.returncode == 0
            and all(
                state.get(k) == v
                for k, v in {
                    "LoadState": "loaded",
                    "ActiveState": "active",
                    "KillMode": "process",
                    "TimeoutStopUSec": "infinity",
                    "SendSIGKILL": "no",
                }.items()
            )
        )
        service = FreshGatewayServices() if self.fresh_network else GatewayServices()
        service._verify_unit(unit, lane)
        pid = state.get("MainPID", "")
        _require(pid.isascii() and pid.isdecimal() and int(pid) > 1)
        return int(pid)

    def _gateway_live(self, lane: Lane, *, wait: bool = False) -> dict:
        try:
            return self._gateway_live_checked(lane, wait=wait)
        except Exception:
            raise UnknownOutcome(_ERROR) from None

    def _gateway_live_checked(self, lane: Lane, *, wait: bool = False) -> dict:
        deadline = monotonic() + (_LIVE_TIMEOUT if wait else 0)
        while True:
            live = _read_live(lane.root)
            if live is not None and live.get("proof") is not None:
                break
            _require(wait and monotonic() < deadline)
            sleep(0.05)
        _require(
            set(live) == {"version", "marker", "nonce", "wrapper", "launcher", "gateway", "proof"}
        )
        _require(type(live["version"]) is int and live["version"] == 1)
        _require(
            type(live["nonce"]) is str and re.fullmatch(r"[a-f0-9]{64}", live["nonce"]) is not None
        )
        assembly = launcher.load_assembly(lane.root / _ASSEMBLY)
        _require(live["marker"] == _marker(lane, assembly))
        proof = GatewayProof.model_validate(live["proof"])
        _require(proof.subject == lane.plan.subject)
        for name in ("wrapper", "launcher", "gateway"):
            _identity_shape(live[name])
        _require(self._gateway_main(lane) == live["wrapper"]["pid"])
        _gateway_tree(live["wrapper"], live["launcher"], live["gateway"], proof)
        return live

    @contextmanager
    def _gateway_verification(self, lane: Lane, check: Callable[[], None]) -> Iterator[dict]:
        check()
        live = self._gateway_live(lane, wait=True)
        # Host NEVER opens the mapped journal. The existing readonly helper
        # independently ties this private startup proof to receipt AND actual DB.
        self._worker(lane, "verify", gateway_proof=GatewayProof.model_validate(live["proof"]))
        check()
        yield live
        check()
        _require(self._gateway_live(lane) == live)

    def _verify(
        self,
        lane: Lane,
        entries: dict,
        check: Callable[[], None],
        *,
        service_pid: int | None,
        register: bool = True,
    ) -> None:
        with self._gateway_verification(lane, check):
            super()._verify(lane, entries, check, service_pid=service_pid, register=register)

    def _ready_receipts(self, lane: Lane, assembly: launcher.AssemblyConfig) -> None:
        marker = _marker(lane, assembly)
        for name in (_INTENT, _STARTED, _READY):
            _require(read_document(lane.root / name) == marker)

    def __call__(self, lane: Lane, check: Callable[[], None]) -> VerifiedLane:
        self._bound(lane, check)
        network_guard(lane.root.parent, register=True, fresh=self.fresh_network)
        self._socket_spec(lane, create=True)
        check()
        target = self._broker_target()
        check()
        self._broker(lane, check, target)
        if lane.plan.standby_database:
            dsn, entries, rule_id = local._standby_resources(self.inventory, lane, check)
        else:
            dsn = local._database(self.inventory, lane, check)
            entries = local._identities(dsn, lane, check)
            rule_id = local._notes_rule(dsn, lane, entries["extraction"]["token"], check)
        configuration = self._configuration(lane, entries, rule_id)
        check()
        pins = self._worker(lane, "prepare", configuration)
        check()
        assembly = self._assembly(lane, pins)
        write_fixed(lane.root / _ASSEMBLY, _encode(asdict(assembly)))
        write_document(lane.root / "services.json", self._services_document(dsn))
        check()
        # Durable before ANY attempt to start the Gateway unit.
        write_document(lane.root / _INTENT, _marker(lane, assembly))
        self._socket_spec(lane)
        check()
        network_guard(lane.root.parent, fresh=self.fresh_network)
        pid = self.services(lane)
        check()
        self.gateway_services(lane)
        self._verify(lane, entries, check, service_pid=pid)
        check()
        # The wrapper must have spent first-start evidence, even for a live unit.
        _require(read_document(lane.root / _STARTED) == _marker(lane, assembly))
        write_document(lane.root / _READY, _marker(lane, assembly))
        self.layout.verify(lane.plan)
        check()
        network_guard(lane.root.parent, fresh=self.fresh_network)
        return VerifiedLane(entries["api_user"]["token"])

    def _resume_metadata(self, lane: Lane, check: Callable[[], None]):
        """Stock readonly resume checks, deliberately excluding spool/journal I/O."""
        self._socket_spec(lane)
        check()
        target = self._broker_target()
        check()
        dsn = local._database(self.inventory, lane, check, resume=True)
        entries = local._identities(dsn, lane, check, resume=True)
        _require(read_document(lane.root / "services.json") == self._services_document(dsn))
        receipt = read_document(lane.root / "managed-notes-rule.json")
        _require(receipt is not None and set(receipt) == {"rule_id"})
        assert receipt is not None
        rule_id = receipt["rule_id"]
        _require(local.is_id(rule_id))
        check()
        rule = local.StorageService(dsn).client(entries["extraction"]["token"]).get(rule_id)
        _require(
            isinstance(rule, local.SemanticRecord)
            and rule.data_type == "rule"
            and rule.writer == "extraction"
            and not rule.superseded
            and rule.payload == local._DEFAULT_NOTES_RULE.model_dump(mode="json")
        )
        broker = local.relay_config(lane)
        with local.connection(dsn) as conn:
            principal = local.authenticate(conn, local.token_digest(entries["extraction"]["token"]))
            row = conn.execute(
                "SELECT principal_id,module,generation,config_text,destination,ready,enabled "
                "FROM storage.consumers WHERE name=%s",
                (local.CONSUMER,),
            ).fetchone()
            filters = local.approved_filters(
                principal,
                local.registry_from_db(conn),
                ["data_changed", "reevaluation_requested"],
                broker.prefix,
            )
        _require(
            row is not None
            and row[:2] == (principal.id, "extraction")
            and row[4:] == (broker.destination, True, True)
            and type(row[2]) is str
            and bool(re.fullmatch(r"c_[a-f0-9]{48}", row[2]))
        )
        assert row is not None
        config = load_json_object(row[3], max_bytes=65536, authority=False)
        start = config.get("start_seq")
        _require(
            type(start) is int
            and start >= 1
            and config.get("filters") == filters
            and config.get("from_beginning") is False
            and config.get("event_types") == ["data_changed", "reevaluation_requested"]
        )
        self._broker(lane, check, target, consumer=(row[2], start, filters))
        local._check_attribution_consumers(dsn, lane, entries, check)
        check()
        return entries, rule_id

    def _verify_assembly(self, lane: Lane, entries: dict, rule_id: str):
        pins = self._worker(lane, "verify", self._configuration(lane, entries, rule_id))
        expected = self._assembly(lane, pins)
        actual = launcher.load_assembly(lane.root / _ASSEMBLY)
        _require(actual == expected)
        self._ready_receipts(lane, actual)
        return actual

    def resume(self, lane: Lane, check: Callable[[], None]) -> VerifiedLane:
        self._bound(lane, check)
        network_guard(lane.root.parent, fresh=self.fresh_network)
        entries, rule_id = self._resume_metadata(lane, check)
        self.layout.verify(lane.plan)
        self._verify_assembly(lane, entries, rule_id)
        check()
        network_guard(lane.root.parent, fresh=self.fresh_network)
        pid = self.services(lane)
        check()
        self.gateway_services(lane)  # Persisted ready/start fences force normal.
        self._verify(lane, entries, check, service_pid=pid, register=False)
        check()
        network_guard(lane.root.parent, fresh=self.fresh_network)
        return VerifiedLane(entries["api_user"]["token"])

    def verify_ready(self, lane: Lane, check: Callable[[], None]) -> MappedWork:
        # Returns executable work, not merely account/Storage readiness. No
        # generation-scoped, server-enforced execution session exists for fresh.
        _require(not self.fresh_network)
        self._bound(lane, check)
        network_guard(lane.root.parent, fresh=self.fresh_network)
        entries, rule_id = self._resume_metadata(lane, check)
        self.layout.verify(lane.plan)
        self._verify_assembly(lane, entries, rule_id)
        check()
        with self._gateway_verification(lane, check) as gateway:
            self._verify_http(lane, entries, check)
            self._verify_socket(lane, None)  # listener must belong to StorageServices.
            # The SQLite layout receipt is NOT evidence of the published API DTO.
            from provision_accounts import _dto

            api_lane = replace(lane, root=Path("/ear-c32/resources") / lane.plan.subject)
            publication = _dto(api_lane, self.inventory, VerifiedLane(entries["api_user"]["token"]))
            self._worker(
                lane, "verify", self._configuration(lane, entries, rule_id), publication=publication
            )
        check()
        path = lane.root / _ASSEMBLY
        recording = launcher.build_argv(path, "recording", lane.plan.subject)
        extraction = launcher.build_argv(path, "service_verify", lane.plan.subject, ("extraction",))

        def probe() -> Readiness:
            try:
                # Eligibility must not outlive the actual Gateway/private startup proof.
                with self._gateway_verification(lane, lambda: None):
                    reply = self._worker(lane, "probe")
                return Readiness.READY if reply["status"] == "ready" else Readiness.DISABLED
            except Exception:
                return Readiness.UNKNOWN

        tick = mapped_extraction.bind_tick(extraction)

        def extraction_tick(stop: Event, permit: Callable[[], bool]) -> bool:
            def gateway_permit() -> bool:
                if stop.is_set():
                    return False
                try:
                    with self._gateway_verification(lane, lambda: None) as current:
                        _require(current == gateway)  # Never adopt a restarted live owner.
                except Exception:
                    return False
                # Complete the proof's exit checks BEFORE the lifecycle grant.
                # Rejection applies only to this new phase, never in-flight work.
                return not stop.is_set() and permit() is True

            return tick(stop, gateway_permit)

        work = MappedWork(recording, probe, extraction_tick)
        check()
        return work


@contextmanager
def _gateway_lock(root: Path) -> Iterator[None]:
    """Retained host-only inode; independent from receipt-directory locks."""
    name = "gateway-wrapper.lock"
    with _directory(root, trusted_parents=True) as directory:
        fd = os.open(
            name,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            0o600,
            dir_fd=directory,
        )
        try:
            info = os.fstat(fd)
            _require(
                stat.S_ISREG(info.st_mode)
                and stat.S_IMODE(info.st_mode) == 0o600
                and (info.st_uid, info.st_gid) == (os.geteuid(), os.getegid())
                and info.st_nlink == 1
                and info.st_size == 0
            )
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            current = os.stat(name, dir_fd=directory, follow_symlinks=False)
            _require((current.st_dev, current.st_ino) == (info.st_dev, info.st_ino))
            os.fsync(directory)
            yield
        finally:
            os.close(fd)


def gateway_wrapper(root: Path, *, fresh_network: bool = False) -> int:
    """Host-only unit entrypoint. Its stdout never escapes the private child pipe."""
    try:
        _absolute(root)
        require_private_settings_root(root)
        lane = Lane(Plan.model_validate(read_document(root / "plan.json")), root)
        _require(root.name == lane.plan.subject)
        _require_control_lane(lane)
        network_guard(root.parent, fresh=fresh_network)
        path = root / _ASSEMBLY
        assembly = launcher.load_assembly(path)
        marker = _marker(lane, assembly)
        _require(read_document(root / _INTENT) == marker)
        normal = assembly.select("gateway", lane.plan.subject)
        initial = assembly.select("gateway", lane.plan.subject, ("--initialize",))
        _require(
            normal.entrypoint == initial.entrypoint == _SERVICES
            and normal.arguments == ("gateway", lane.plan.subject)
            and initial.arguments == (*normal.arguments, "--initialize")
            and normal.binds == initial.binds
            and len(normal.binds) == 3
            and {(b.target, b.read_only) for b in normal.binds}
            == {("/ear-c32/profile", True), ("/ear-c32/journal", False), ("/ear-c32/writer", True)}
        )
        # A separate permanent host lock, NOT the receipt directory's flock:
        # HTTP readiness may need host receipt reads while the Gateway is alive.
        with _gateway_lock(root), _draining_signals() as stopped:
            store = local._file(root / _STARTED)
            with store.locked(write=True) as directory:

                def read(name: str):
                    raw = local._file(root / name).read(directory)
                    return (
                        None
                        if raw is None
                        else load_json_object(raw, max_bytes=65536, authority=False)
                    )

                ready, started = read(_READY), read(_STARTED)
                _require(ready is None or ready == marker)
                _require(started is None or started == marker)
                _require(ready is None or started is not None)
                first = ready is None and started is None
                _require(not stopped[0])
                # The SAME locked directory FD; no nested flock. A failed fsync
                # or start acknowledgement leaves a permanent normal-only fence.
                if first:
                    store.write(directory, _encode(marker))
            owner = {
                "version": 1,
                "marker": marker,
                "nonce": secrets.token_hex(32),
                "wrapper": _pid_identity(_process(os.getpid())),
                "launcher": None,
                "gateway": None,
                "proof": None,
            }
            # Invalidate ALL previous proof before Popen, including failed starts.
            _replace_live(root, owner)
            try:
                return _gateway_child(root, path, lane, first, owner, stopped)
            finally:
                _clear_live(root, owner)
    except Exception:
        return 1  # No raw argv/config/child output/exception, including on the CLI.


def _gateway_child(
    root: Path, path: Path, lane: Lane, first: bool, owner: dict, stopped: list[bool]
) -> int:
    argv = launcher.build_argv(
        path, "gateway", lane.plan.subject, ("--initialize",) if first else ()
    )
    _require(not stopped[0])
    proc = subprocess.Popen(
        argv,
        cwd="/",
        env={},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
        close_fds=True,
        start_new_session=True,
    )
    assert proc.stdin is not None and proc.stdout is not None
    failed = sent = acknowledged = ready = False
    buffer = bytearray()

    def request_stop() -> None:
        nonlocal failed, sent
        assert proc.stdin is not None
        if sent:
            return
        sent = True
        # Invalidate admission proof as soon as we request stop, not after drain.
        _clear_live(root, owner)
        try:
            _require(
                os.write(proc.stdin.fileno(), launcher.GATEWAY_STOP) == len(launcher.GATEWAY_STOP)
            )
        except OSError:
            failed = True
        finally:
            proc.stdin.close()  # EOF also requests fail-closed drain if write failed.

    try:
        os.set_blocking(proc.stdin.fileno(), False)
        launched = _pid_identity(_process(proc.pid))
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                if stopped[0] or failed:
                    request_stop()
                # Poll only the local stop flag; there is NO shutdown deadline.
                if not selector.select(0.05):
                    continue
                chunk = os.read(proc.stdout.fileno(), 4096)
                if not chunk:
                    break
                if failed:
                    continue  # Bounded discard while the actual worker drains.
                buffer.extend(chunk)
                try:
                    while b"\n" in buffer:
                        frame, _, tail = buffer.partition(b"\n")
                        buffer[:] = tail
                        frame += b"\n"
                        _require(len(frame) <= _FRAME_LIMIT and not acknowledged)
                        if frame == launcher.GATEWAY_STOPPED:
                            _require(sent)
                            acknowledged = True
                        else:
                            _require(not ready)
                            proof = GatewayProof.model_validate(
                                load_json_object(
                                    frame.decode("ascii"), max_bytes=_FRAME_LIMIT, authority=False
                                )
                            )
                            _require(proof.subject == lane.plan.subject)
                            ready = True
                            if not sent and not stopped[0]:
                                gateway = _find_gateway(owner["wrapper"], launched, proof)
                                live = owner | {
                                    "launcher": launched,
                                    "gateway": gateway,
                                    "proof": proof.model_dump(),
                                }
                                _replace_live(root, live, owner=owner)
                    _require(len(buffer) <= _FRAME_LIMIT)
                except Exception:
                    failed = True
                    buffer.clear()
        failed = failed or bool(buffer)
        proc.stdin.close()
        code = _wait(proc)
    finally:
        proc.stdin.close()  # Any exceptional path asks the worker to drain via EOF.
        proc.stdout.close()
        _wait(proc)  # Never kill PID 1, even on failed proof/stop/oversized frame.
    return int(code != 0 or failed or not acknowledged)


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2 or args[0] not in {"--gateway", "--fresh-gateway"}:
        return 2
    os.umask(0o077)
    return gateway_wrapper(Path(args[1]), fresh_network=args[0] == "--fresh-gateway")


if __name__ == "__main__":
    raise SystemExit(main())
