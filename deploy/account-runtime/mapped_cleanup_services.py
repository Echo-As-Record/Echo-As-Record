"""Drain only the two stock transient mapped services of a proven fresh lane.

The caller owns the *single* runtime scheduling lock, has already fenced the
logical/physical mapping, denied new API admission and joined admitted dispatch.
Never run this alongside another supervisor. The namespace/gateway wrapper
exits zero only after its private STOPPED frame and successful launcher join;
Storage drains its own HTTP requests and relay batch and unlinks its own UDS.
There is no systemctl stop-by-name, force-kill, unlink of a socket, editing an
installed unit, or resetting an unknown slot. systemd owns transient fragments.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import signal
import stat
import time
from contextlib import contextmanager
from pathlib import Path

import octopus_mapped_backend as mapped
import provision_local as local
from ear_api.private_settings import _directory
from fair_slot import FairSlot
from provision_accounts import Lane, Plan, UnknownOutcome, _encode, read_document, write_document
from provision_lane_socket import SocketSpec, _lane_name
from purge_progress import PurgeInProgress

_KINDS = {"gateway": mapped.GatewayServices(), "storage": mapped.StorageServices()}
_MANAGER = "org.freedesktop.systemd1"
_SYSTEMCTL = ["/usr/bin/systemctl", "--user", "--no-pager"]
_PROPS = (
    "Id,Names,LoadState,ActiveState,SubState,MainPID,InvocationID,ExecMainPID,ExecMainCode,"
    "ExecMainStatus,Result,FragmentPath,DropInPaths,Transient,Description,KillMode,"
    "TimeoutStopUSec,SendSIGKILL,NoNewPrivileges,Restart,ControlGroup,Job"
)


def _check(ok):
    if not ok:
        raise UnknownOutcome("cannot prove mapped service drain")


def _state(unit):
    p = local._command([*_SYSTEMCTL, "show", "--all", "--property=" + _PROPS, unit])
    props = dict(row.split("=", 1) for row in p.stdout.splitlines() if "=" in row)
    _check(props.get("Id") == unit and props.get("LoadState") in {"loaded", "not-found"})
    _check(p.returncode == 0 or (p.returncode == 4 and props["LoadState"] == "not-found"))
    return props


@contextmanager
def _reference(unit):
    # A *persistent connection* matters: command-line busctl RefUnit followed by
    # exit immediately drops the reference and loses the terminal exit status.
    lib = ctypes.CDLL("libsystemd.so.0")
    pointer = ctypes.c_void_p
    string = ctypes.c_char_p
    lib.sd_bus_open_user.argtypes = [ctypes.POINTER(pointer)]
    lib.sd_bus_flush_close_unref.argtypes = [pointer]
    lib.sd_bus_flush_close_unref.restype = pointer
    lib.sd_bus_call_method.argtypes = [
        pointer,
        string,
        string,
        string,
        string,
        pointer,
        pointer,
        string,
    ]
    bus = pointer()
    _check(lib.sd_bus_open_user(ctypes.byref(bus)) >= 0)
    try:
        _check(
            lib.sd_bus_call_method(
                bus,
                _MANAGER.encode(),
                b"/org/freedesktop/systemd1",
                b"org.freedesktop.systemd1.Manager",
                b"RefUnit",
                None,
                None,
                b"s",
                string(unit.encode()),
            )
            >= 0
        )
        yield
    finally:
        lib.sd_bus_flush_close_unref(bus)


def _fragment(unit):
    return Path(f"/run/user/{os.getuid()}/systemd/transient") / unit


def _missing(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def _gone(unit):
    # A manager error or a persistent replacement is never proof of removal.
    state = _state(unit)
    return (
        state["LoadState"] == "not-found"
        and state.get("MainPID") == "0"
        and _missing(_fragment(unit))
    )


def _empty_group(group):
    path = Path("/sys/fs/cgroup") / group.lstrip("/") / "cgroup.events"
    try:
        fields = dict(row.split() for row in path.read_text().splitlines())
    except FileNotFoundError:
        return _missing(path.parent)
    return fields.get("populated") == "0"


def _target(lane):
    return {
        "subject": lane.plan.subject,
        "claim": lane.plan.claim,
        "fingerprint": lane.plan.fingerprint,
    }


def _boot():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def _validate_proof(lane, proof):
    _check(
        proof == {"version": 1, **_target(lane), "boot": _boot(), "units": proof["units"]}
        and set(proof["units"]) == set(_KINDS)
    )
    for kind, entry in proof["units"].items():
        group = entry["group"]
        _check(
            set(entry) == {"invocation", "group", "main", "binding"}
            and group.startswith("/")
            and ".." not in Path(group).parts
            and Path(group).name == _KINDS[kind].unit(lane)
        )
        _check(re.fullmatch("[a-f0-9]{32}", entry["invocation"]))
        mapped._identity_shape(entry["main"])


def _expected_root(backend, lane):
    _lane_name(lane.plan.subject)
    _check(lane.root == backend.inventory.managed_runtime_resources_directory / lane.plan.subject)
    _check(bool(re.fullmatch("[a-f0-9]{24}", lane.plan.claim)))


def _service(backend, kind):
    if getattr(backend, "fresh_network", False) is True and kind == "gateway":
        return mapped.FreshGatewayServices()
    return _KINDS[kind]


def _unit_proof(backend, lane, kind):
    service = _service(backend, kind)
    unit = service.unit(lane)
    before = _state(unit)
    for key, val in {
        "Names": unit,
        "LoadState": "loaded",
        "ActiveState": "active",
        "SubState": "running",
        "Description": "Ear mapped C32 " + lane.plan.claim + " " + kind + ".service",
        "Transient": "yes",
        "FragmentPath": str(_fragment(unit)),
        "DropInPaths": "",
        "KillMode": "process",
        "SendSIGKILL": "no",
        "TimeoutStopUSec": "infinity",
        "Restart": "on-failure",
        "NoNewPrivileges": "yes" if service.no_new_privileges else "no",
    }.items():
        _check(before.get(key) == val)
    _check(before.get("Job") in {"", "0"})
    invocation = before["InvocationID"]
    group = before["ControlGroup"]
    _check(re.fullmatch(r"[a-f0-9]{32}", invocation) and invocation != "0" * 32)
    _check(group.startswith("/") and ".." not in Path(group).parts and Path(group).name == unit)
    service._verify_unit(unit, lane)  # typed D-Bus ExecStart, exact interpreter and argv
    pid = int(before["MainPID"])
    _check(pid > 1 and str(pid) == before["ExecMainPID"])
    proc = mapped._process(pid)
    _check(proc["uids"] == [os.getuid()] * 4)
    identity = mapped._pid_identity(proc)
    if kind == "gateway":
        # Prove the exact namespace, wrapper, launcher, receipt and live DB inode.
        with backend._gateway_verification(lane, lambda: None) as live:
            _check(live["wrapper"] == identity)
            attestation = hashlib.sha256(_encode(live)).hexdigest()
    else:
        spec = backend._socket_spec(lane)
        if spec is None:
            raise UnknownOutcome("missing Storage socket binding")
        _check(spec.listener_pid(lane.plan.subject) == pid)
        sock = (spec.directory / _lane_name(lane.plan.subject)).lstat()
        _check(stat.S_ISSOCK(sock.st_mode))
        attestation = [sock.st_dev, sock.st_ino]
    _check(_state(unit) == before)
    return {"invocation": invocation, "group": group, "main": identity, "binding": attestation}


# Keep only the user-manager reference (not the slot, smoke lock, process or
# a thread) between bounded cleanup passes. It preserves ExecMainStatus until
# we have checked the exact invocation and durably recorded the observation.
_REFERENCES = {}
_DRAIN_SLICE = 0.35


class DrainPending(PurgeInProgress):
    pass


def _release_reference(unit):
    item = _REFERENCES.pop(unit, None)
    if item is not None:
        item["ref"].__exit__(None, None, None)


def _drain_unit(backend, lane, kind, proof, guard):
    unit = _KINDS[kind].unit(lane)
    path = lane.root / ("cleanup-" + kind + "-drained.json")
    intent = lane.root / ("cleanup-" + kind + "-stop.json")
    receipt = {"version": 1, **_target(lane), "service": kind, "proof": proof}
    if (old := read_document(path)) is not None:
        _check(old == receipt and _gone(unit) and _empty_group(proof["group"]))
        return
    old = read_document(intent)
    _check(old is None or old == receipt)
    item = _REFERENCES.get(unit)
    if item is None:
        ref = _reference(unit)
        ref.__enter__()
        item = _REFERENCES[unit] = {"ref": ref, "invocation": proof["invocation"], "sent": False}
    try:
        _check(item["invocation"] == proof["invocation"])
        status = _state(unit)
        _check(status["InvocationID"] == proof["invocation"] and status["LoadState"] == "loaded")
        if not item["sent"] and status["ActiveState"] == "active":
            # An interrupted stop intent can be reissued ONLY to a freshly
            # re-attested original pidfd. Never substitute a name or numeric PID.
            fd = os.pidfd_open(proof["main"]["pid"])
            try:
                try:
                    current = _unit_proof(backend, lane, kind)
                except Exception:
                    if old is None:
                        raise
                    # May already be draining (e.g. wrapper removed live proof).
                    # No new signal; only the pinned original terminal outcome counts.
                else:
                    _check(current == proof)
                    guard()
                    if old is None:
                        write_document(intent, receipt)
                        old = receipt
                    guard()
                    signal.pidfd_send_signal(fd, signal.SIGTERM)
                    item["sent"] = True
            finally:
                os.close(fd)
        _check(old == receipt)
        end = time.monotonic() + _DRAIN_SLICE
        while True:
            status = _state(unit)
            _check(
                status["InvocationID"] == proof["invocation"] and status["LoadState"] == "loaded"
            )
            if status["ActiveState"] == "inactive":
                break
            _check(status["ActiveState"] in {"active", "deactivating"})
            if time.monotonic() >= end:
                raise DrainPending("waiting for authorized service drain")
            time.sleep(0.025)
        for key, val in {
            "Result": "success",
            "MainPID": "0",
            "SubState": "dead",
            "ExecMainPID": str(proof["main"]["pid"]),
            "ExecMainCode": "1",
            "ExecMainStatus": "0",
        }.items():
            _check(status.get(key) == val)
        _check(_empty_group(proof["group"]))
        guard()
        write_document(path, receipt)
    except DrainPending:
        raise
    except BaseException:
        _release_reference(unit)
        raise
    _release_reference(unit)
    _check(_gone(unit))


def _known_group(members, owner, helpers, parent):
    """No command lines, no signals. Unknown or reparented work prevents purge."""
    _check(owner in members and helpers <= members and owner not in helpers)
    for pid in members - {owner}:
        seen = set()
        current = pid
        while current not in helpers:
            _check(current not in seen and current in members and current != owner)
            seen.add(current)
            current = parent(current)
        _check(parent(current) == owner)


def _dispatch_quiet(backend):
    # Only the long-lived, dedicated, stable systemd owner is supported. The
    # synchronous scheduler joined its last tick; check the actual cgroup too:
    # a predecessor can have died after launching an admitted worker. Refuse to
    # signal *anything* if such a child survived. Other service and Docker
    # cgroups are not the dispatcher's; never iterate their process arguments.
    owner = os.getpid()
    (record,) = Path("/proc/self/cgroup").read_text().splitlines()
    group = record.removeprefix("0::")
    unit = Path(group).name
    _check(
        record == "0::" + group
        and group.startswith("/")
        and ".." not in Path(group).parts
        and re.fullmatch(r"[a-zA-Z0-9_.@-]+\.service", unit)
    )
    fresh = getattr(backend, "purge_only", False) is True
    if fresh:
        root = backend.inventory.managed_runtime_resources_directory.parent.parent
        expected = "ear-" + hashlib.sha256(os.fsencode(root)).hexdigest()[:12] + "-purge.service"
        _check(unit == expected and backend.fresh_network and backend.attest.warm is None)
        from v2_purge_scope import verify_main_argv

        verify_main_argv(root, Path("/proc/self/cmdline").read_bytes())
    state = _state(unit)
    _check(
        state["LoadState"] == "loaded"
        and (state["ActiveState"] == "active" or (fresh and state["ActiveState"] == "activating"))
        and state["ControlGroup"] == group
        and state["MainPID"] == str(owner)
    )
    if fresh:
        _check(
            state["FragmentPath"] == str(Path.home() / ".config/systemd/user" / unit)
            and not state["DropInPaths"]
            and state["Names"] == unit
            and state["Transient"] == "no"
            and state["Restart"] == "no"
            and state["ExecMainPID"] == str(owner)
            and state["KillMode"] == "process"
            and state["SendSIGKILL"] == "no"
            and state["TimeoutStopUSec"] == "infinity"
            and mapped.active_pool.get() is None
        )
    cgroup = Path("/sys/fs/cgroup") / group.lstrip("/")
    _check(
        dict(row.split() for row in (cgroup / "cgroup.stat").read_text().splitlines())[
            "nr_descendants"
        ]
        == "0"
    )
    pool = mapped.active_pool.get()
    idle = [] if pool is None else [proc for _, proc in pool.idle.values()]
    warm = backend.attest.warm
    if warm is not None and warm._proc is not None:
        idle.append(warm._proc)
    helpers = {proc.pid for proc in idle if proc.poll() is None}
    members = {int(pid) for pid in (cgroup / "cgroup.procs").read_text().splitlines()}
    _known_group(members, owner, helpers, lambda pid: mapped._process(pid)["ppid"])


class FreshServices:
    def __init__(self, backend, slot_directory, smoke):
        self.backend, self.slot, self.smoke = backend, Path(slot_directory), smoke
        self._v2_guard = None

    @contextmanager
    def v2_scope(self):
        # The fresh once-only owner already holds the generation flock. Hold
        # the fair-slot inode across every proof and the final directory CAS.
        _check(
            self._v2_guard is None and self.backend.purge_only is True and self.smoke.fd is not None
        )
        binding = self.smoke.binding
        _check(
            binding.version == 2
            and binding.lifecycle_profile in ("account-purge-v1", "account-purge-earlink-v1")
        )
        _dispatch_quiet(self.backend)
        with self._slot_lock() as slot_guard:

            def held():
                slot_guard()
                from offline_execution_lock import fresh_lock_fields

                path = binding.smoke_path
                fresh_lock_fields(path.parent.parent, binding.model_dump(mode="json"))
                _check(
                    self.smoke.fd is not None
                    and os.path.samestat(os.fstat(self.smoke.fd), path.lstat())
                )

            held()
            self._v2_guard = held
            try:
                yield held
            finally:
                self._v2_guard = None

    @contextmanager
    def _quiet(self):
        _dispatch_quiet(self.backend)
        if self._v2_guard is not None:
            self._v2_guard()
            yield self._v2_guard
            return
        _check(getattr(self.backend, "purge_only", False) is not True)
        with self._slot_lock() as locked:
            _check(self.smoke.acquire())
            try:
                yield locked
            finally:
                self.smoke.release()

    @contextmanager
    def _slot_lock(self):
        # Never create a missing lock as FairSlot.pending() could; take the same
        # retained inode and inspect the existing durable claim under that lock.
        slot = FairSlot(self.slot, ())
        with _directory(self.slot, trusted_parents=True) as directory:
            fd = os.open(
                "slot.lock",
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=directory,
            )
            try:
                import fcntl

                st = os.fstat(fd)
                _check(
                    stat.S_ISREG(st.st_mode)
                    and st.st_nlink == 1
                    and st.st_uid == os.getuid()
                    and stat.S_IMODE(st.st_mode) == 0o600
                )
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

                def locked():
                    current = os.stat("slot.lock", dir_fd=directory, follow_symlinks=False)
                    _check((st.st_dev, st.st_ino) == (current.st_dev, current.st_ino))
                    parent = os.fstat(directory)
                    now = self.slot.lstat()
                    _check((now.st_dev, now.st_ino) == (parent.st_dev, parent.st_ino))
                    _check(slot._read().pending is None and not self.smoke.unknown)

                locked()
                yield locked
            finally:
                os.close(fd)

    def capture(self, lane):
        _expected_root(self.backend, lane)
        with self._quiet() as locked:
            self.backend._bound(lane, locked)
            return {
                "version": 1,
                **_target(lane),
                "boot": _boot(),
                "units": {k: _unit_proof(self.backend, lane, k) for k in _KINDS},
            }

    def remove(self, lane, proof, guard):
        _expected_root(self.backend, lane)
        _validate_proof(lane, proof)
        with self._quiet() as locked:

            def check():
                locked()
                guard()

            self.backend._bound(lane, check)
            for kind in _KINDS:  # Gateway/writer MUST finish before Storage.
                check()
                deadline = time.monotonic() + 120
                while True:
                    try:
                        _drain_unit(self.backend, lane, kind, proof["units"][kind], check)
                        break
                    except DrainPending:
                        if self._v2_guard is None:
                            raise
                        # Keep this invocation's D-Bus reference until exact exit
                        # proof is durable. Never kill or restart on uncertainty.
                        _check(time.monotonic() < deadline)
                        check()
            self._socket_absent(lane.plan.subject)

    def _socket_absent(self, subject):
        inv = self.backend.inventory
        if inv.storage_socket_root is None or inv.api_host_uid is None:
            raise UnknownOutcome("missing Storage socket root")
        SocketSpec(inv.storage_socket_root, inv.api_host_uid, True).require_unbound(subject)

    def absent(self, lane, proof):
        _expected_root(self.backend, lane)
        _validate_proof(lane, proof)
        for kind, entry in proof["units"].items():
            receipt = {"version": 1, **_target(lane), "service": kind, "proof": entry}
            _check(read_document(lane.root / ("cleanup-" + kind + "-drained.json")) == receipt)
        return self.post_erase_absent(lane, proof)

    def post_erase_absent(self, lane, proof):
        """Only after controller has journaled absent() and the host erase intent."""
        _expected_root(self.backend, lane)
        _validate_proof(lane, proof)
        with self._quiet():
            self._socket_absent(lane.plan.subject)
            for kind, service in _KINDS.items():
                unit = service.unit(lane)
                group = proof["units"][kind]["group"]
                _check(
                    group.startswith("/")
                    and ".." not in Path(group).parts
                    and Path(group).name == unit
                )
                _check(_gone(unit) and _empty_group(group))
        return True

    def uninitialized_absent(self, subject):
        self._socket_absent(subject)  # validates the subject before constructing a path
        target = self.backend.inventory.managed_runtime_resources_directory / subject
        _check(_missing(target))
        # No claim exists to derive a unit name. Enumerate only Ear's C32 unit
        # namespace. Fail closed on an unloaded/foreign/ambiguous fragment.
        with self._quiet():
            loaded = _list("list-units", "unit")
            files = _list("list-unit-files", "unit_file")
            _check(files <= loaded)
            for unit in loaded:
                _check(re.fullmatch(r"ear_c32_[0-9a-f]{24}_(storage|gateway)\.service", unit))
                bus = ["/usr/bin/busctl", "--user", "--json=short"]
                p = local._command(
                    [
                        *bus,
                        "call",
                        _MANAGER,
                        "/org/freedesktop/systemd1",
                        _MANAGER + ".Manager",
                        "GetUnit",
                        "s",
                        unit,
                    ]
                )
                _check(p.returncode == 0)
                (path,) = json.loads(p.stdout)["data"]
                p = local._command(
                    [*bus, "get-property", _MANAGER, path, _MANAGER + ".Service", "ExecStart"]
                )
                _check(p.returncode == 0)
                (command,) = json.loads(p.stdout)["data"]
                argv = command[1]
                _check(isinstance(argv, list) and len(argv) == 7 and argv[-1].startswith("/"))
                root = Path(argv[-1])
                _check(root == root.resolve(strict=True) and root != target)
                kind = unit.rsplit("_", 1)[-1].removesuffix(".service")
                _check(root.parent == target.parent)
                peer = Lane(Plan.model_validate(read_document(root / "plan.json")), root)
                service = _service(self.backend, kind)
                _check(peer.plan.subject == root.name and service.unit(peer) == unit)
                _check(service.argv(peer) == argv)
                _check(command[:3] == [argv[0], argv, False])
            _check(_missing(target))
            self._socket_absent(subject)
        return True


def _list(verb, field):
    p = local._command([*_SYSTEMCTL, "--all", "--output=json", verb, "ear_c32_*.service"])
    _check(p.returncode == 0)
    rows = json.loads(p.stdout)
    _check(type(rows) is list)
    return {row[field] for row in rows}
