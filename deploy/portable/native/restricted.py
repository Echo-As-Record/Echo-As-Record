"""Explicit foreground launcher for one dedicated Linux container. Stdlib only.

Invoke with the verified archive interpreter -IBS. Never accepts paths, commands,
account names, credentials or environment overrides from the application.
"""

from __future__ import annotations

import ctypes as c
import fcntl
import grp
import hashlib
import os
import pwd
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import time
from contextlib import ExitStack, suppress
from pathlib import Path

from ear_instance import installed

PROFILE = installed()
BUNDLE = Path(__file__).absolute().parent
BASE = PROFILE.base
HOME = BASE / "home"
DEVICE = BASE / "device"
MEDIA = PROFILE.media
USER = PROFILE.user
DEVICE_GROUP = PROFILE.device_group
PYTHON = BUNDLE / "python/bin/python3.12"
LIBC = c.CDLL(None, use_errno=True)
STOP = False


def require(value: object, reason: str) -> None:
    if not value:
        raise RuntimeError(reason)


def owned(path: Path, uid: int, mode: int) -> None:
    info = path.lstat()
    require(
        (info.st_uid, info.st_gid, info.st_mode) == (uid, uid, stat.S_IFDIR | mode),
        "unsafe state root",
    )


def directory(path: Path, mode: int, uid: int = 0) -> None:
    if not os.path.lexists(path):
        path.mkdir(mode=0o700)
        path.chmod(mode)
        os.chown(path, uid, uid)
    owned(path, uid, mode)


def trusted(path: Path) -> None:
    for item in (*reversed(path.parents), path):
        s = item.lstat()
        require(
            stat.S_ISDIR(s.st_mode) and not s.st_uid and not s.st_mode & 0o022,
            "untrusted directory",
        )


def check_host() -> None:
    require(sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode, "use -IBS")
    require(
        os.getresuid() == os.getresgid() == (0, 0, 0)
        and (
            len(sys.argv) == 1
            or (sys.argv[1:2] == ["module"] and (BUNDLE / "official-apps.json").is_file())
            or (sys.argv[1:2] == ["processor"] and (BUNDLE / "native-processor.json").is_file())
        ),
        "dedicated launcher only",
    )
    require(
        sys.executable == str(PYTHON)
        and (BUNDLE / "ARCHITECTURE").read_text().strip() == os.uname().machine,
        "wrong interpreter or architecture",
    )
    trusted(BUNDLE)
    trusted(BASE.parent)
    if PROFILE.slot:
        require(Path("/opt") / BASE.name == BUNDLE, "wrong named bundle path")
        for kind in ("uid", "gid"):
            PROFILE.check_mapping(Path(f"/proc/self/{kind}_map").read_text())
    require(not Path("/var/run/docker.sock").exists(), "Docker socket must not be mounted")
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    require(
        int(status["Seccomp"]) == 2 and int(status["Threads"]) == 1, "container filter required"
    )
    require(
        pwd.getpwuid(USER).pw_gid == USER and grp.getgrgid(USER).gr_gid == USER,
        "service UID/GID required",
    )
    PROFILE.check_service(pwd.getpwall(), grp.getgrall())
    for entry in Path("/proc").glob("[0-9]*/status"):
        try:
            lines = entry.read_text().splitlines()
        except (ProcessLookupError, FileNotFoundError):
            continue
        for line in lines:
            if line.startswith(("Uid:", "Gid:", "Groups:")):
                require(
                    not any(PROFILE.reserved(int(v)) for v in line.split()[1:]),
                    "reserved process identity in use",
                )
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        point = Path(line.split()[4])
        require(
            not point.is_relative_to(DEVICE)
            and not point.is_relative_to(BASE / "pool")
            and not point.is_relative_to(BASE / "processors"),
            "unexpected nested mount",
        )
    require(LIBC.prctl(38, 1, 0, 0, 0) == 0, "no_new_privs unavailable")


def prepare_device() -> None:
    directory(DEVICE, 0o755)
    directory(DEVICE / "state", 0o755)
    directory(DEVICE / "state/data", 0o700, USER)
    if not (BUNDLE / "device-packages").exists():
        return
    marker = DEVICE / ".release"
    revision = (BUNDLE / "SOURCE_COMMIT").read_bytes()
    if not marker.exists():
        require(set(DEVICE.iterdir()) == {DEVICE / "state"}, "unexpected device files")
        shutil.copytree(BUNDLE / "device-template", DEVICE, dirs_exist_ok=True)
        for name in ("hosts", "resolv.conf"):
            shutil.copyfile(Path("/etc") / name, DEVICE / "etc" / name)
            (DEVICE / "etc" / name).chmod(0o444)
        with marker.open("xb") as out:
            out.write(revision)
    require(marker.read_bytes() == revision, "device image differs from installed release")
    template = BUNDLE / "device-template"

    def image(root):
        result = {}
        for folder, dirs, files in os.walk(root):
            path = Path(folder)
            if path == DEVICE:
                dirs.remove("state")
            for name in (*dirs, *files):
                item = path / name
                info = item.lstat()
                require(info.st_uid == 0 and not info.st_mode & 0o6022, "untrusted device runtime")
                key = item.relative_to(root).as_posix()
                if stat.S_ISDIR(info.st_mode):
                    result[key] = info.st_mode
                else:
                    require(
                        stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "special device file"
                    )
                    if root == DEVICE and key in {"etc/hosts", "etc/resolv.conf", ".release"}:
                        continue
                    with item.open("rb") as f:
                        result[key] = info.st_mode, hashlib.file_digest(f, "sha256").digest()
        return result

    require(image(template) == image(DEVICE), "device image integrity mismatch")


def drop(role: str, parent: int) -> None:
    if role == "app":
        # Ignore early HUP through exec until the Web loop owns reloads.
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    os.setgroups([])
    keep = {"lanes": {0, 6, 7, 18}, "media": {0, 1, 5, 6, 7, 18}}.get(role, set())
    for bit in range(int(Path("/proc/sys/kernel/cap_last_cap").read_text()) + 1):
        if bit not in keep and LIBC.prctl(24, bit, 0, 0, 0):
            os._exit(122)
    if role == "device":
        os.chroot(DEVICE)
        os.chdir("/")
    if not keep:
        gid = DEVICE_GROUP if role == "device" else USER
        os.setresgid(gid, gid, gid)
        os.setresuid(USER, USER, USER)
    if LIBC.prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != parent:
        os._exit(123)


class ShutdownError(RuntimeError):
    """A directly supervised child did not confirm a clean exit."""


def stop(child: subprocess.Popen, grace: int, *, role: str) -> None:
    started = time.monotonic()
    stage = "poll"
    code = None
    try:
        code = child.poll()
        if code is None:
            stage = "drain"
            child.terminate()
            try:
                code = child.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                stage = "force"
                child.kill()
                code = child.wait()
    except (OSError, subprocess.SubprocessError):
        reason = "unconfirmed"
    else:
        # All four direct children handle TERM and return zero after cleanup.
        # Only the application may finish on its own (as in the supervision loop).
        if stage == "force":
            reason = "timeout"  # Even if the process raced kill() and returned zero.
        elif code < 0:
            reason = "signal"
        elif code != 0:
            reason = "nonzero"
        elif stage == "poll" and role != "app":
            reason = "early-exit"
        else:
            reason = "clean"

    elapsed = int((time.monotonic() - started) * 1000)
    with suppress(OSError, ValueError):
        print(
            f"restricted shutdown role={role} stage={stage} reason={reason} "
            f"code={code if code is not None else 'unknown'} elapsed_ms={elapsed}",
            file=sys.stderr,
        )
    if reason != "clean":
        raise ShutdownError(f"{role} did not drain: {reason}")


def launch(stack: ExitStack, role: str, args: list, grace: int) -> subprocess.Popen:
    parent = os.getpid()
    env = {"LANG": "C.UTF-8"}
    if role == "app":
        env.update(
            HOME=str(HOME),
            XDG_DATA_HOME=str(HOME),
            XDG_CONFIG_HOME=str(HOME),
            XDG_STATE_HOME=str(HOME),
        )
    if role == "device":
        env.update(
            HOME="/state/data/devices/state",
            SSL_CERT_FILE="/python/lib/python3.12/site-packages/certifi/cacert.pem",
        )
    child = subprocess.Popen(
        args,
        cwd="/",
        env=env,
        stdin=subprocess.DEVNULL,
        preexec_fn=lambda: drop(role, parent),
        start_new_session=True,
    )

    def finish(_type, error, _tb):
        try:
            stop(child, grace, role=role)
        except ShutdownError as failure:
            if error is None:
                raise
            # Keep the first failure while ExitStack releases the remaining owners.
            error.add_note(str(failure))

    stack.push(finish)
    return child


def ready(child: subprocess.Popen, path: Path, mode: int) -> None:
    deadline = time.monotonic() + 180
    while not STOP and child.poll() is None and time.monotonic() < deadline:
        try:
            s = path.lstat()
            if (s.st_uid, s.st_gid, s.st_mode) == (0, USER, stat.S_IFSOCK | mode):
                kind = socket.SOCK_STREAM if mode == 0o620 else socket.SOCK_SEQPACKET
                with socket.socket(socket.AF_UNIX, kind) as conn:
                    conn.settimeout(1)
                    conn.connect(str(path))
                    cred = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                    require(
                        struct.unpack("3i", cred) == (child.pid, 0, 0), "wrong private supervisor"
                    )
                    return
        except (FileNotFoundError, ConnectionRefusedError):
            pass
        time.sleep(0.1)
    raise RuntimeError("private supervisor not ready")


def shutdown(*_args):
    global STOP
    STOP = True


def main() -> None:
    os.umask(0o077)
    check_host()
    directory(BASE, 0o755)
    with ExitStack() as stack:
        lock = os.open(BASE, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        stack.callback(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        PROFILE.bind_state(BASE)
        if sys.argv[1:2] == ["module"]:
            from ear_restricted_apps import manage

            parent = os.getpid()
            try:
                manage(BUNDLE, BASE / "official", USER, sys.argv[2:], lambda: drop("app", parent))
            except (OSError, ValueError, subprocess.SubprocessError):
                raise SystemExit(
                    "offline module command rejected; check release, archive and state"
                ) from None
            return
        broker = BUNDLE / "runtimes/recording_upload/broker.py"
        if (BUNDLE / "native-processor.json").is_file():
            from ear_native_pack import Slot

            require(not os.path.lexists(broker), "duplicate media service")
            slot = Slot(BUNDLE, BASE)
            if sys.argv[1:2] == ["processor"]:
                parent = os.getpid()
                try:
                    print(slot.manage(sys.argv[2:], drop=lambda: drop("app", parent)))
                except (OSError, ValueError, subprocess.SubprocessError):
                    raise SystemExit("offline processor command rejected") from None
                return
            if slot.current() == slot.on:
                slot.verify(slot.on)
                if slot.media:
                    broker = slot.on / "runtimes" / slot.key / "broker.py"
                    require(broker.is_file(), "missing media service")
        # Forward only a reload request to the already supervised app child.
        # Do not add a network-reachable or shared-UID management socket.
        reload_web = False

        def request_reload(*_):
            nonlocal reload_web
            reload_web = True

        signal.signal(signal.SIGHUP, request_reload)
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, shutdown)
        directory(HOME, 0o700, USER)
        directory(BASE / "pool", 0o700)
        if not os.path.lexists(BASE / "link"):
            directory(BASE / "link", 0o700)
        prepare_device()
        lanes = launch(
            stack,
            "lanes",
            [PYTHON, "-IBS", BUNDLE / "lanes/daemon.py", "--restricted", BASE, BUNDLE],
            20,
        )
        ready(lanes, BASE / "link/control.sock", 0o620)
        services = [lanes]
        if broker.is_file():
            trusted(MEDIA.parent)
            directory(MEDIA, 0o755)
            media = launch(stack, "media", [PYTHON, "-IBS", broker], 15)
            ready(media, MEDIA / "broker.sock", 0o660)
            services.append(media)
        if (BUNDLE / "device-packages").is_dir():
            services.append(
                launch(stack, "device", ["/python/bin/python3.12", "-IB", "/device_guard.py"], 20)
            )
        if STOP:
            return
        app = launch(stack, "app", [PYTHON, "-IB", BUNDLE / "supervisor.py", "run"], 120)
        while not STOP:
            require(all(s.poll() is None for s in services), "private supervisor exited")
            if app.poll() is not None:
                require(app.returncode == 0, "application stopped unexpectedly")
                return
            if reload_web:
                reload_web = False
                app.send_signal(signal.SIGHUP)
            time.sleep(0.25)


if __name__ == "__main__":
    try:
        main()
    except ShutdownError:
        # stop() already reported each outcome without exposing launcher paths.
        raise SystemExit(1) from None
