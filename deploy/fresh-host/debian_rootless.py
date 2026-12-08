#!/usr/bin/python3 -I
"""Debian 13/amd64 dedicated-host prerequisites; opt-in fresh USER daemon only.

Never install apt packages, acquire root, edit subids, alter system units,
modify firewall rules, pull images, or adopt an existing daemon/data directory.
See debian-rootless.md for trust inputs and capability / privilege boundaries.
"""

import argparse
import grp
import hashlib
import json
import os
import platform
import pwd
import re
import shutil
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

BIN = Path("/opt/ear-rootless/bin")
ENGINE = {
    "docker",
    "dockerd",
    "dockerd-rootless.sh",
    "docker-init",
    "docker-proxy",
    "containerd",
    "containerd-shim-runc-v2",
    "runc",
}
APT = (
    "uidmap",
    "rootlesskit",
    "slirp4netns",
    "dbus-user-session",
    "iptables",
    "nftables",
    "iproute2",
    "util-linux",
)
UNIT = "ear-rootless-docker.service"
RUNTIME = Path("/run/user/1000")
CGROUP = Path("/sys/fs/cgroup")
REQUIRED = {"cpu", "memory", "pids"}
SYSTEM_PATH = "/usr/sbin:/usr/bin"


class Blocked(ValueError):
    pass


def need(value, why):
    if not value:
        raise Blocked(why)


def call(*argv):
    user = pwd.getpwuid(1000)
    env = {
        "PATH": SYSTEM_PATH,
        "LC_ALL": "C",
        "HOME": user.pw_dir,
        "USER": user.pw_name,
        "XDG_RUNTIME_DIR": str(RUNTIME),
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={RUNTIME}/bus",
    }
    p = subprocess.run(
        argv,
        cwd="/",
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        close_fds=True,
    )
    # stderr may contain daemon/unit configuration. Never echo it, run a shell or retry with sudo.
    absent = (
        argv[0] == "/usr/bin/systemctl"
        and "show" in argv
        and "--property=LoadState" in argv
        and p.returncode == 4
        and p.stdout.strip() == "not-found"
    )
    need(
        p.returncode == 0 or absent,
        f"{Path(argv[0]).name}: prerequisite command failed ({p.returncode})",
    )
    return p.stdout.strip()


def subids(text, user):
    own = []
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        fields = line.split(":")
        need(
            len(fields) == 3
            and bool(fields[0])
            and all(re.fullmatch("[0-9]+", n) for n in fields[1:]),
            "unsupported subid record",
        )
        owner, first, count = fields[0], int(fields[1]), int(fields[2])
        need(count > 0 and first + count <= 2**32, "invalid subordinate range")
        if owner in {user, "1000"}:
            own.append((first, count))
        else:
            need(first >= 165536 or first + count <= 100000, "overlapping subordinate ranges")
    need(
        own == [(100000, 65536)],
        "require exclusive 100000:65536 for host UID/GID 1000; never auto-edit",
    )


def safe(path, *, owner=0):
    need(path.is_absolute() and path.resolve(strict=True) == path, "noncanonical path")
    for p in [path, *path.parents]:
        s = p.lstat()
        need(s.st_uid in {0, owner} and not s.st_mode & 0o022, "untrusted host or tool path")


def engine_files(directory):
    # Usable offline by the independent package reviewer. The target path must
    # separately pass safe() (including parents) before any executable is run.
    need(
        set(os.listdir(directory)) == ENGINE,
        "engine directory must contain exactly the approved tools",
    )
    result = {}
    for name in sorted(ENGINE):
        p = directory / name
        s = p.lstat()
        need(
            stat.S_ISREG(s.st_mode) and stat.S_IMODE(s.st_mode) == 0o755 and s.st_nlink == 1,
            "unsafe engine executable",
        )
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            need(os.path.samestat(s, os.fstat(fd)), "engine changed")
            result[name] = hashlib.file_digest(f, "sha256").hexdigest()
            after = os.fstat(fd)
            need(
                after.st_size == s.st_size
                and after.st_ctime_ns == s.st_ctime_ns
                and os.path.samestat(after, p.lstat()),
                "engine changed",
            )
    return result


def manifest_digest(result):
    return hashlib.sha256(
        json.dumps(result, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def engine_digest(directory):
    return manifest_digest(engine_files(directory))


def stage_engine(unpacked, destination):
    """Unprivileged build step. Never installs packages, services or host config."""
    need(os.geteuid() != 0, "stage only as an unprivileged reviewer")
    need(
        unpacked.resolve(strict=True) == unpacked and unpacked.is_dir(),
        "canonical unpacked package root required",
    )
    need(
        destination.is_absolute()
        and destination.parent.resolve(strict=True) == destination.parent
        and not destination.is_relative_to(unpacked),
        "new isolated staging directory required",
    )
    destination.mkdir(mode=0o700)
    for name in sorted(ENGINE):
        options = [
            unpacked / p / name
            for p in (
                "usr/bin",
                "usr/sbin",
                "usr/share/docker.io/contrib",
                "usr/libexec/docker",
                "usr/lib/docker",
            )
        ]
        files = [p for p in options if os.path.lexists(p)]
        need(len(files) == 1, "missing/ambiguous package payload: " + name)
        source = files[0]
        need(
            source.resolve(strict=True) == source and stat.S_ISREG(source.lstat().st_mode),
            "refusing symlink/nonregular package payload",
        )
        with source.open("rb") as src, (destination / name).open("xb") as out:
            shutil.copyfileobj(src, out)
            os.fchmod(out.fileno(), 0o755)
    return engine_digest(destination)


def check_engine(expected):
    need(
        re.fullmatch("[0-9a-f]{64}", expected) is not None,
        "expected independently approved engine digest",
    )
    for name in ENGINE:
        safe(BIN / name)
    files = engine_files(BIN)
    need(manifest_digest(files) == expected, "engine digest mismatch")
    help_text = call(
        str(BIN / "docker"), "--config", "/proc/self/fd", "network", "create", "--help"
    )
    need(
        re.search(r"^\s*--ipv4(?:\s|$)", help_text, re.M),
        "client lacks required --ipv4 network control",
    )
    return "".join(f"{value}  {BIN / name}\n" for name, value in sorted(files.items()))


def require_base():
    osr = platform.freedesktop_os_release()
    need(
        osr.get("ID") == "debian"
        and osr.get("VERSION_ID") == "13"
        and platform.machine() == "x86_64",
        "only Debian 13 amd64 is supported here",
    )
    need(
        os.getresuid() == os.getresgid() == (1000,) * 3,
        "run as the dedicated host UID/GID 1000, never sudo/root",
    )
    user = pwd.getpwuid(1000)
    try:
        docker_gid = grp.getgrnam("docker").gr_gid
    except KeyError:
        docker_gid = None
    need(docker_gid not in os.getgroups(), "refuse rootful docker group access")
    home = Path(user.pw_dir)
    safe(home, owner=1000)
    need(
        home.parent == Path("/home") and home.lstat().st_uid == 1000,
        "require dedicated local /home account",
    )
    for name in ("uid_map", "gid_map"):
        need(
            Path("/proc/self", name).read_text().split() == ["0", "0", "4294967295"],
            "host user namespace required",
        )
    # NSS subids from LDAP/SSSD are outside this local layout's trust model.
    nss = Path("/etc/nsswitch.conf").read_text().splitlines()
    need(
        all(
            line.split("#")[0].split(":", 1)[1].strip() == "files"
            for line in nss
            if line.strip().startswith("subid:")
        ),
        "local files subids required",
    )
    for name in ("subuid", "subgid"):
        subids(Path("/etc", name).read_text(), user.pw_name)
    for name in ("passwd", "group"):
        for line in Path("/etc", name).read_text().splitlines():
            fields = line.split(":")
            if len(fields) > 2 and fields[2].isdigit():
                need(
                    not 100000 <= int(fields[2]) < 165536,
                    "real local identity in subordinate allocation",
                )
    # dpkg status establishes installed prerequisites, NOT distribution authenticity;
    # the signed repository / offline image build is an independent precondition.
    for pkg in APT:
        need(
            call("/usr/bin/dpkg-query", "-W", "-f=${db:Status-Status}", pkg) == "installed",
            f"missing Debian prerequisite: {pkg}",
        )
    for name in ("newuidmap", "newgidmap"):
        path = Path("/usr/bin") / name
        safe(path)
        need(path.stat().st_mode & stat.S_ISUID, "need packaged setuid mapping helpers")
    for name in ("rootlesskit", "slirp4netns"):
        safe(Path("/usr/bin") / name)
    safe(RUNTIME, owner=1000)
    rs = RUNTIME.lstat()
    need(
        (rs.st_uid, rs.st_gid, stat.S_IMODE(rs.st_mode)) == (1000, 1000, 0o700),
        "private XDG runtime directory required",
    )
    need(stat.S_ISSOCK((RUNTIME / "bus").lstat().st_mode), "systemd user session bus required")
    need(
        call("/usr/bin/loginctl", "show-user", "1000", "--property=Linger", "--value") == "yes",
        "durable user manager requires administrator-approved linger",
    )
    cg = call(
        "/usr/bin/systemctl", "show", "user@1000.service", "--property=ControlGroup", "--value"
    )
    need(cg == "/user.slice/user-1000.slice/user@1000.service", "unexpected user manager cgroup")
    need(
        set((CGROUP / cg.lstrip("/") / "cgroup.controllers").read_text().split()) >= REQUIRED,
        "systemd user manager lacks cpu/memory/pids delegation",
    )
    need(
        call("/usr/bin/systemctl", "--user", "show", "--property=Version", "--value"),
        "unreachable systemd user manager",
    )
    # Real transient mapping, no persistent mount, service or firewall changes.
    probe = (
        "from pathlib import Path;"
        "[print(' '.join(Path('/proc/self',n).read_text().split())) "
        "for n in ('uid_map','gid_map')]"
    )
    maps = call(
        "/usr/bin/unshare",
        "--user",
        "--net",
        "--mount",
        "--pid",
        "--fork",
        "--propagation",
        "private",
        "--map-users=0:1000:1",
        "--map-users=1:100000:65536",
        "--map-groups=0:1000:1",
        "--map-groups=1:100000:65536",
        "--setgroups=allow",
        "--",
        "/usr/bin/python3",
        "-IB",
        "-c",
        probe,
    )
    need(
        maps.splitlines() == ["0 1000 1 1 100000 65536"] * 2,
        "actual subordinate mappings do not match C32",
    )
    return home


def unit():
    command = " ".join(
        [
            "/usr/bin/env -i HOME=%h USER=%u LOGNAME=%u LANG=C",
            f"PATH={BIN}:{SYSTEM_PATH}",
            "XDG_RUNTIME_DIR=%t",
            "DBUS_SESSION_BUS_ADDRESS=unix:path=%t/bus",
            "DOCKERD_ROOTLESS_ROOTLESSKIT_NET=slirp4netns",
            f"{BIN}/dockerd-rootless.sh",
            "--config-file=%h/.local/share/ear-rootless/config.json",
            "--host=unix://%t/docker.sock",
            "--group=0",
            "--data-root=%h/.local/share/ear-rootless/data",
            "--exec-root=%t/ear-rootless/exec",
            "--exec-opt=native.cgroupdriver=systemd",
        ]
    )
    return f"""[Unit]
Description=Ear private dedicated rootless Docker engine
[Service]
Type=simple
UMask=0077
Delegate=yes
RuntimeDirectory=ear-rootless
RuntimeDirectoryMode=0700
TimeoutStartSec=60
ExecStartPre=/usr/bin/sha256sum --check --strict --status %h/.local/share/ear-rootless/engine.sha256
ExecStart={command}
[Install]
WantedBy=default.target
"""


def private_dirs(path, home):
    safe(home, owner=1000)
    current = home
    for part in path.relative_to(home).parts:
        current = current / part
        if not os.path.lexists(current):
            current.mkdir(mode=0o700)
        safe(current, owner=1000)
        need(
            current.is_dir() and current.stat().st_uid == 1000,
            "unsafe user configuration directory",
        )


def layout(home):
    return home / ".local/share/ear-rootless", home / ".config/systemd/user" / UNIT


def unused(home):
    state, service = layout(home)
    for p in (
        state,
        service,
        service.with_name(UNIT + ".d"),
        RUNTIME / "docker.sock",
        RUNTIME / "dockerd-rootless",
        RUNTIME / "ear-rootless",
        home / ".local/share/docker",
        home / ".config/docker",
        Path("/run/docker.sock"),
        Path("/run/containerd/containerd.sock"),
    ):
        need(not os.path.lexists(p), "pre-existing daemon/socket/config/state: refusing adoption")
    for name in ("docker.service", "docker.socket", "containerd.service"):
        need(
            call("/usr/bin/systemctl", "show", name, "--property=LoadState", "--value")
            == "not-found",
            "pre-existing system daemon definition: refusing any changes",
        )
    for name in (UNIT, "docker.service", "docker.socket"):
        need(
            call("/usr/bin/systemctl", "--user", "show", name, "--property=LoadState", "--value")
            == "not-found",
            "existing user-service definition: refusing adoption",
        )


def bootstrap(home, expected, hostname):
    need(hostname == socket.gethostname(), "explicit --confirm-host must be this dedicated host")
    checksums = check_engine(expected)
    unused(home)
    state, service = layout(home)
    private_dirs(state.parent, home)
    private_dirs(service.parent, home)
    state.mkdir(mode=0o700)
    with (state / "engine.sha256").open("x") as f:
        f.write(checksums)
    with (state / "config.json").open("x") as f:
        f.write("{}\n")
    with service.open("x") as f:
        f.write(unit())
    call("/usr/bin/systemctl", "--user", "daemon-reload")
    for key, value in [
        ("FragmentPath", str(service)),
        ("DropInPaths", ""),
        ("ActiveState", "inactive"),
    ]:
        need(
            call("/usr/bin/systemctl", "--user", "show", UNIT, "--property=" + key, "--value")
            == value,
            "unexpected unit before startup; refusing to activate",
        )
    call("/usr/bin/systemctl", "--user", "enable", "--now", UNIT)
    # Only wait for this newly started private endpoint. Never kill, restart,
    # delete, replace, or fall back to a system socket after a partial failure.
    for _ in range(20):
        if (RUNTIME / "docker.sock").exists():
            break
        time.sleep(0.25)
    doctor(home, expected)


def doctor(home, expected):
    checksums = check_engine(expected)
    state, service = layout(home)
    safe(state / "engine.sha256", owner=1000)
    need((state / "engine.sha256").read_text() == checksums, "engine reboot proof drift")
    safe(service, owner=1000)
    safe(state / "config.json", owner=1000)
    need(
        service.read_text() == unit() and (state / "config.json").read_text() == "{}\n",
        "daemon config/definition drift",
    )
    for key, value in [
        ("LoadState", "loaded"),
        ("ActiveState", "active"),
        ("FragmentPath", str(service)),
        ("DropInPaths", ""),
        ("UnitFileState", "enabled"),
    ]:
        need(
            call("/usr/bin/systemctl", "--user", "show", UNIT, "--property=" + key, "--value")
            == value,
            "unexpected user service state: " + key,
        )
    endpoint = RUNTIME / "docker.sock"
    s = endpoint.lstat()
    need(
        stat.S_ISSOCK(s.st_mode)
        and s.st_uid == s.st_gid == 1000
        and s.st_nlink == 1
        and stat.S_IMODE(s.st_mode) in {0o600, 0o660, 0o1660},
        "untrusted rootless endpoint",
    )

    def query(*args):
        return call(
            str(BIN / "docker"),
            "--config",
            "/proc/self/fd",
            "--host",
            "unix://" + str(endpoint),
            *args,
        )

    fields = (
        "Name",
        "SecurityOptions",
        "CgroupDriver",
        "CgroupVersion",
        "DockerRootDir",
        "MemoryLimit",
        "PidsLimit",
    )
    raw = query("info", "--format", "{{println}}".join("{{json ." + k + "}}" for k in fields))
    rows = [json.loads(line) for line in raw.splitlines()]
    need(
        len(rows) == len(fields)
        and rows[0] == socket.gethostname()
        and isinstance(rows[1], list)
        and "name=rootless" in rows[1]
        and rows[2:5] == ["systemd", "2", str(state / "data")]
        and rows[5] is True
        and rows[6] is True,
        "wrong rootless daemon/driver/resources",
    )
    version = query("version", "--format", "{{.Server.APIVersion}}")
    need(
        re.fullmatch(r"1\.\d+", version) and int(version.split(".")[1]) >= 47,
        "daemon lacks explicit IPv4 bridge control",
    )
    need(
        query("network", "inspect", "--format", "{{json .EnableIPv4}}", "bridge") == "true",
        "daemon lacks required IPv4 bridge readback",
    )
    need(
        os.path.samestat(s, endpoint.lstat()) and endpoint.lstat().st_ctime_ns == s.st_ctime_ns,
        "daemon socket changed",
    )
    return {
        "daemon": "verified-local-rootless",
        "cli": str(BIN / "docker"),
        "socket": str(endpoint),
        "ear_admitted": False,
        "api_source_build": "BuildKit/buildx not checked; local --api-image needs no buildx",
    }


def main():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sp = p.add_subparsers(dest="action", required=True)
    stage = sp.add_parser("stage-engine")
    stage.add_argument("unpacked", type=Path)
    stage.add_argument("destination", type=Path)
    sp.add_parser("requirements")
    sp.add_parser("engine-digest").add_argument("directory", type=Path)
    sp.add_parser("doctor").add_argument("--engine-sha256", required=True)
    b = sp.add_parser("bootstrap")
    b.add_argument("--engine-sha256", required=True)
    b.add_argument("--confirm-host", required=True)
    a = p.parse_args()
    os.umask(0o077)
    if a.action == "stage-engine":
        print(stage_engine(a.unpacked, a.destination))
        return
    if a.action == "engine-digest":
        print(engine_digest(a.directory))
        return
    home = require_base()
    if a.action == "requirements":
        print("dedicated host prerequisites passed; daemon not checked")
        return
    if a.action == "bootstrap":
        bootstrap(home, a.engine_sha256, a.confirm_host)
        print("dedicated user daemon prepared; Ear is not admitted")
    else:
        print(json.dumps(doctor(home, a.engine_sha256)))


if __name__ == "__main__":
    try:
        main()
    except (Blocked, OSError, subprocess.SubprocessError, ValueError) as exc:
        print(
            "blocked:",
            str(exc) if isinstance(exc, Blocked) else type(exc).__name__,
            file=sys.stderr,
        )
        sys.exit(1)
