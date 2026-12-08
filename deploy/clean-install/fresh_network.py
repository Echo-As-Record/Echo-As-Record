#!/usr/bin/python3 -I
"""Single-generation C32 local-only gate. Install as fixed, isolated root code.

No imports, scripts, nft fragments, credentials or configuration from the service
account. No Docker or systemd invocation as root. See fresh-network.md.
"""

import fcntl
import hashlib
import json
import os
import pwd
import re
import select
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

CONTROL = Path("/usr/local/libexec/ear-fresh-network")
R = Path("/run/ear-fresh-network")
APPROVAL = Path("/etc/ear-fresh-network.json")
TABLE = "ear_fresh_mapped"
RETIRED = "ear_c32_clean"
REPLACE_FLAG = "--replace-ear-c32-clean"
# The only predecessor whose kernel policy and receipt format this transfer audits.
DEV69_CONTROLLER = "8f5d60eb97c4f8758cb20f7249e2eff4a7bb25918e167affed7bd63ffd3d1bab"
NFT = "/usr/sbin/nft"
PROC = Path("/proc")
UID = 110000
LEGACY_MAX = 16  # Existing independent root approvals retain their exact scope.
UNLIMITED = "unlimited"
MAX_FRAME = 1 << 20  # Bounded wire bytes, sufficient for every three-port IPv4 lane.
# Includes retained administration, publication, fixture and conventional Docker ports.
DENY = {2375, 2376, 5432, 4222, 18100, 18186, 19443, 31415, 52329, 52330}
SETS = ("storage", "gateway")
LOOP = 'oifname "lo" ip saddr 127.0.0.1 ip daddr 127.0.0.1'
POLICY = f"""create table inet {TABLE}
table inet {TABLE} {{
 set storage {{ type inet_service; flags timeout; }}
 set gateway {{ type inet_service; flags timeout; }}
 chain mapped {{
  {LOOP} tcp dport @storage counter accept
  {LOOP} tcp dport @gateway counter accept
  {LOOP} ct direction reply ct state established tcp sport @gateway counter accept
  counter reject with icmpx type admin-prohibited comment "mapped default deny"
 }}
 chain output {{
  type filter hook output priority filter; policy accept;
  meta skuid {UID} jump mapped
 }}
}}
"""


class Refused(ValueError):
    pass


def require(value, reason):
    if not value:
        raise Refused(reason)


def run(*args, data=None):
    return subprocess.run(
        args,
        input=data,
        capture_output=True,
        text=True,
        check=True,
        cwd="/",
        env={"LC_ALL": "C"},
        timeout=10,
        close_fds=True,
    ).stdout


def identity(path):
    s = path.stat()
    return [s.st_dev, s.st_ino, s.st_uid, s.st_gid, s.st_mode]


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def site(lanes, python):
    st, exe = lanes.stat(), python.stat()
    return hashlib.sha256(
        f"{lanes}:{st.st_dev}:{st.st_ino}:{exe.st_dev}:{exe.st_ino}".encode()
    ).hexdigest()


def root_paths():
    require(os.getuid() == os.geteuid() == 0, "root required")
    require(Path(__file__) == CONTROL and sys.flags.isolated, "use installed isolated entrypoint")
    for path in (CONTROL, *CONTROL.parents, R, *R.parents):
        s = path.lstat()
        require(
            s.st_uid == s.st_gid == 0
            and not s.st_mode & 0o022
            and (stat.S_ISREG(s.st_mode) if path == CONTROL else stat.S_ISDIR(s.st_mode)),
            "unsafe root-owned path",
        )
    require(stat.S_IMODE(R.stat().st_mode) == 0o700, "private root state required")
    for ns in ("net", "pid", "user"):
        require(
            identity(PROC / "self/ns" / ns) == identity(PROC / "1/ns" / ns),
            "host namespace required",
        )


def pins(state, rootfs):
    home = Path(pwd.getpwuid(1000).pw_dir)
    lanes = state / "host/lanes"
    require(
        state.parent == home and rootfs.is_relative_to(state) and rootfs.name == "rootfs",
        "unexpected layout",
    )
    for path in (state, state / "host", lanes, rootfs):
        s = path.stat()
        require(
            path.resolve(strict=True) == path
            and stat.S_ISDIR(s.st_mode)
            and s.st_uid == s.st_gid == 1000
            and not s.st_mode & 0o022,
            "unsafe generation path",
        )
    require(
        all(stat.S_IMODE(p.stat().st_mode) == 0o700 for p in (state, lanes)),
        "private generation required",
    )
    result = {str(p): identity(p) for p in (state, lanes, rootfs)}
    for part in ("usr", "etc", "opt", "usr/bin/python3"):
        obj = rootfs / part
        require(obj.resolve(strict=True).is_relative_to(rootfs), "rootfs escape")
        result[part] = identity(obj)
        require(
            result[part][2:4] == [1000, 1000] and not result[part][4] & 0o022,
            "unsafe rootfs object",
        )
    return result


def valid_limit(limit):
    return limit == UNLIMITED or (type(limit) is int and 1 <= limit <= LEGACY_MAX)


def parse_lanes(text, denied, limit):
    require(valid_limit(limit), "invalid site limits")
    require(text.isascii() and len(text) <= MAX_FRAME, "lane frame")
    if text == "-":
        return {}
    if limit != UNLIMITED:
        require(text.count(",") < limit, "lane count")
    result, used = {}, set()
    for row in text.split(","):
        fields = row.split(":")
        require(
            len(fields) == 4
            and re.fullmatch("[a-f0-9]{24}", fields[0])
            and fields[0] not in result,
            "invalid claim",
        )
        require(all(re.fullmatch("[1-9][0-9]{3,4}", v) for v in fields[1:]), "invalid port")
        ports = list(map(int, fields[1:]))
        require(
            all(1024 <= p <= 65535 for p in ports)
            and len(set(ports)) == 3
            and not used.intersection(ports)
            and not set(ports[:2]).intersection(denied),
            "forbidden or overlapping port",
        )
        used.update(ports)
        result[fields[0]] = ports
    return result


def endpoints(rows):
    return {ports[i]: (role, claim) for claim, ports in rows.items() for i, role in enumerate(SETS)}


def replace_ports(rows, *, temporary=False):
    lines = []
    for i, role in enumerate(SETS):
        lines.append(f"flush set inet {TABLE} {role}")
        ports = sorted(ports[i] for ports in rows.values())
        if ports:
            # Test-only permits self-expire even if the privileged probe is killed.
            content = ", ".join(str(port) + (" timeout 10s" if temporary else "") for port in ports)
            lines.append(f"add element inet {TABLE} {role} {{ {content} }}")
    run(NFT, "-f", "-", data="\n".join(lines) + "\n")


def canonical(obj: Any, parent=None) -> Any:
    if isinstance(obj, list):
        return [canonical(v) for v in obj if not (isinstance(v, dict) and "metainfo" in v)]
    if isinstance(obj, dict):
        # Ignore moving counter totals, NOT policy fields such as quota.bytes.
        return {
            k: canonical(v, k)
            for k, v in obj.items()
            if k != "handle" and not (parent == "counter" and k in ("packets", "bytes"))
        }
    return obj


def table_view():
    entries = canonical(json.loads(run(NFT, "-j", "list", "table", "inet", TABLE))["nftables"])
    ports = {}
    for row in entries:
        obj = row.get("set")
        if obj and obj["name"] in SETS:
            values = obj.pop("elem", [])
            require(all(type(p) is int for p in values), "nonexact set element")
            ports[obj["name"]] = sorted(values)
    require(set(ports) == set(SETS), "missing exact sets")
    return digest(entries), ports


def other_tables(*, before_replacement=False):
    # Only the PRE-transaction comparison may omit the retiring inet table.
    # Ordinary checks, boot restore and all post-transaction reads include it:
    # its reappearance must invalidate admission even if its contents match.
    omitted = (TABLE, RETIRED) if before_replacement else (TABLE,)
    rows = canonical(json.loads(run(NFT, "-j", "list", "ruleset"))["nftables"])
    return digest(
        [
            row
            for row in rows
            if not any(
                isinstance(v, dict)
                and v.get("family") == "inet"
                and (v.get("name") if k == "table" else v.get("table")) in omitted
                for k, v in row.items()
            )
        ]
    )


def verify_retired(expected):
    require(re.fullmatch("[0-9a-f]{64}", expected), "invalid reviewed table SHA-256")
    # Match sha256sum on the exact nft -s bytes, including the final LF.
    raw = subprocess.run(
        [NFT, "-s", "list", "table", "inet", RETIRED],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        cwd="/",
        env={"LC_ALL": "C"},
        timeout=10,
        close_fds=True,
    ).stdout
    require(hashlib.sha256(raw).hexdigest() == expected, "retired table SHA-256 mismatch")


def status(p):
    return dict(
        line.split(":", 1) for line in (p / "status").read_text().splitlines() if ":" in line
    )


def hostnet(p):
    return os.readlink(p / "ns/net") == os.readlink(PROC / "1/ns/net")


def mapped(p, fields, pinned):
    require(
        fields["Uid"].split() == fields["Gid"].split() == [str(UID)] * 4
        and not fields["Groups"].split()
        and fields["NoNewPrivs"].strip() == "1"
        and all(
            int(fields[k], 16) == 0 for k in ("CapEff", "CapPrm", "CapBnd", "CapAmb", "CapInh")
        ),
        "mapped identity drift",
    )
    for name in ("uid_map", "gid_map"):
        require(
            [line.split() for line in (p / name).read_text().splitlines()]
            == [["0", "1000", "1"], ["1", "100000", "65536"]],
            "mapped ID map drift",
        )
    require(
        hostnet(p)
        and all(
            os.readlink(p / "ns" / n) != os.readlink(PROC / "1/ns" / n)
            for n in ("pid", "user", "mnt")
        ),
        "mapped namespace drift",
    )
    require(
        identity(p / "root") != identity(Path("/"))
        and identity(p / "exe") == pinned["usr/bin/python3"]
        and all(identity(p / "root" / part) == pinned[part] for part in ("usr", "etc", "opt")),
        "foreign mapped process",
    )


def census(pinned=None):
    for p in PROC.glob("[0-9]*"):
        try:
            fields = status(p)
            if str(UID) in fields["Uid"].split() and hostnet(p):
                require(pinned is not None, "mapped UID already active")
                mapped(p, fields, pinned)
        except (FileNotFoundError, ProcessLookupError):
            # An extant process with a missing identity field is not a benign exit.
            require(not p.exists(), "unstable process identity")


def check_listeners(rows, prior, pinned):
    allowed, old = endpoints(rows), endpoints(prior)
    for line in run("/usr/bin/ss", "-H", "-lntp").splitlines():
        endpoint = line.split()[3]
        port = int(endpoint.rsplit(":", 1)[1])
        if port not in allowed:
            continue
        role, claim = allowed[port]
        require(
            old.get(port) == (role, claim) and endpoint == f"127.0.0.1:{port}",
            "new or nonloopback listener",
        )
        pids = re.findall(r"pid=(\d+)", line)
        require(len(pids) == 1, "ambiguous listener")
        p = PROC / pids[0]
        cgroup = (p / "cgroup").read_text().splitlines()
        require(
            len(cgroup) == 1
            and cgroup[0].startswith("0::/user.slice/user-1000.slice/")
            and cgroup[0].endswith(f"/ear_c32_{claim}_{role}.service"),
            "foreign listener unit",
        )
        fields = status(p)
        if role == "gateway":
            mapped(p, fields, pinned)
        else:
            require(
                fields["Uid"].split() == fields["Gid"].split() == ["1000"] * 4
                and fields["NoNewPrivs"].strip() == "1"
                and identity(p / "root") == identity(Path("/"))
                and hostnet(p)
                and identity(p / "exe") == pinned["usr/bin/python3"],
                "foreign storage listener",
            )


def boot():
    return (PROC / "sys/kernel/random/boot_id").read_text().strip()


def save(st):
    with tempfile.NamedTemporaryFile(mode="w", dir=R, delete=False) as out:
        json.dump(st, out, sort_keys=True)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, R / "active.json")


def check(st):
    require(not st.get("quarantined"), "quarantined generation; independent review required")
    require(
        boot() == st["boot"]
        and identity(PROC / "1/ns/net") == st["netns"]
        and st["controller"] == hashlib.sha256(CONTROL.read_bytes()).hexdigest(),
        "stale boot/controller",
    )
    require(
        pins(Path(st["state"]), Path(st["rootfs"])) == st["pins"]
        and other_tables() == st["others"],
        "environment drift",
    )
    shape, ports = table_view()
    require(
        shape == st["shape"]
        and ports == {k: sorted(v[i] for v in st["lanes"].values()) for i, k in enumerate(SETS)},
        "kernel rules drift",
    )
    census(st["pins"])
    check_listeners(st["lanes"], st["lanes"], st["pins"])


def probe_gateway():
    # A mapped server, a host client and a real established reply, not merely
    # connects to a root-owned stand-in. No requests leave IPv4 loopback.
    code = """import socket
with socket.socket() as s:
 s.bind(('127.0.0.1',0)); s.listen(1); s.settimeout(5); print(s.getsockname()[1],flush=True)
 conn,_=s.accept()
 with conn:
  conn.settimeout(2)
  if conn.recv(1) != b'x': raise ValueError
  conn.sendall(b'y')
"""
    with subprocess.Popen(
        [
            "/usr/bin/setpriv",
            f"--reuid={UID}",
            f"--regid={UID}",
            "--clear-groups",
            "--no-new-privs",
            "/usr/bin/python3",
            "-I",
            "-B",
            "-c",
            code,
        ],
        cwd="/",
        env={},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as child:
        try:
            if child.stdout is None:
                raise Refused("gateway proof pipe missing")
            require(
                bool(select.select([child.stdout], [], [], 3)[0]), "gateway probe startup failed"
            )
            port = int(child.stdout.readline(8))
            # Keep the two roles disjoint even in the short-lived proof.
            with socket.socket() as reserve:
                reserve.bind(("127.0.0.1", 0))
                replace_ports({"probe": [reserve.getsockname()[1], port]}, temporary=True)
                with socket.create_connection(("127.0.0.1", port), 2) as conn:
                    conn.sendall(b"x")
                    require(conn.recv(1) == b"y", "gateway reply failed")
                require(child.wait(timeout=2) == 0, "gateway probe failed")
        finally:
            replace_ports({})


def probe():
    # Non-mutating outside this table. Actual traffic stays on IPv4 loopback.
    code = """import socket,sys
for port,expected in zip(sys.argv[1:], (True,True,False)):
 s=socket.socket();s.settimeout(1);ok=s.connect_ex(('127.0.0.1',int(port)))==0;s.close()
 if ok != expected: sys.exit(1)
"""
    with socket.socket() as storage, socket.socket() as gateway, socket.socket() as blocked:
        sockets = (storage, gateway, blocked)
        for s in sockets:
            s.bind(("127.0.0.1", 0))
            s.listen(1)
        ports = [s.getsockname()[1] for s in sockets]
        try:
            replace_ports({"probe": ports}, temporary=True)
            run(
                "/usr/bin/setpriv",
                f"--reuid={UID}",
                f"--regid={UID}",
                "--clear-groups",
                "--no-new-privs",
                "/usr/bin/python3",
                "-I",
                "-B",
                "-c",
                code,
                *map(str, ports),
            )
        finally:
            replace_ports({})
    probe_gateway()


def enrollment(st):
    # Never persist/replay live ports, successful test results or boot identity.
    return {
        k: st[k]
        for k in ("state", "rootfs", "pins", "site", "excluded", "limit", "others", "controller")
    }


def match_enrollment(st, state, rootfs, excluded, limit):
    require(
        st["state"] == str(state)
        and st["rootfs"] == str(rootfs)
        and st["excluded"] == sorted(DENY | excluded)
        and valid_limit(st["limit"])
        and valid_limit(limit)
        and st["limit"] == limit,
        "enrollment settings changed; independent review required",
    )
    if APPROVAL.exists():
        require(enrollment(st) == json.loads(APPROVAL.read_bytes()), "persisted approval mismatch")


def seal_boot():
    st = json.loads((R / "active.json").read_bytes())
    check(st)
    require(not st["lanes"], "seal before running helpers")
    census()
    with APPROVAL.open("x") as out:  # Root-owned /etc; never adopt/overwrite a prior approval.
        json.dump(enrollment(st), out, sort_keys=True)
        out.flush()
        os.fsync(out.fileno())


def restore():
    info = APPROVAL.lstat()
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == info.st_gid == 0
        and stat.S_IMODE(info.st_mode) == 0o600
        and info.st_nlink == 1,
        "unsafe boot approval",
    )
    approved = json.loads(APPROVAL.read_bytes())
    install(
        Path(approved["state"]),
        Path(approved["rootfs"]),
        set(approved["excluded"]),
        approved["limit"],
        approved=approved,
    )


def install(state, rootfs, excluded, limit, *, approved=None, replace_sha256=None):
    require(not os.path.lexists(R / "active.json"), "active generation exists")
    replacing = replace_sha256 is not None
    if replacing:
        require(
            approved is None and not os.path.lexists(APPROVAL), "replacement is first-boot only"
        )
        verify_retired(replace_sha256)
    require(valid_limit(limit) and all(1 <= p <= 65535 for p in excluded), "invalid site limits")
    pinned = pins(state, rootfs)
    census()
    others = other_tables(before_replacement=True) if replacing else other_tables()
    st = dict(
        state=str(state),
        rootfs=str(rootfs),
        pins=pinned,
        site=site(state / "host/lanes", rootfs / "usr/bin/python3"),
        excluded=sorted(DENY | excluded),
        limit=limit,
        lanes={},
        boot=boot(),
        netns=identity(PROC / "1/ns/net"),
        others=others,
        controller=hashlib.sha256(CONTROL.read_bytes()).hexdigest(),
    )
    if approved is not None:
        require(enrollment(st) == approved, "boot approval mismatch; independent review required")
    transaction = POLICY + (f"delete table inet {RETIRED}\n" if replacing else "")
    run(NFT, "-c", "-f", "-", data=transaction)
    if replacing:
        # The operator must fence ALL other netfilter writers across this window.
        # nft's transaction is atomic, but a separate SHA read is not a kernel CAS.
        require(other_tables(before_replacement=True) == others, "other tables changed before swap")
        census()
        verify_retired(replace_sha256)
    run(NFT, "-f", "-", data=transaction)  # One kernel batch; CREATE is exclusive.
    if replacing:
        require(other_tables() == others, "other tables changed at swap")
        st["replaced_ear_c32_clean_sha256"] = replace_sha256  # Audit only; not in boot enrollment.
    shape, ports = table_view()
    require(ports == {"storage": [], "gateway": []}, "nonempty initial set")
    probe()  # Also detects a retained deny policy blocking local admission.
    st["shape"] = shape
    check(st)
    save(st)


def _reviewed_receipt(path, expected):
    require(re.fullmatch("[0-9a-f]{64}", expected), "invalid reviewed receipt digest")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        i = os.fstat(fd)
        require(
            stat.S_ISREG(i.st_mode)
            and i.st_nlink == 1
            and i.st_uid == i.st_gid == 0
            and stat.S_IMODE(i.st_mode) == 0o600
            and 0 < i.st_size <= MAX_FRAME,
            "unsafe predecessor receipt",
        )
        raw = f.read(MAX_FRAME + 1)
        require(
            len(raw) == i.st_size
            and hashlib.sha256(raw).hexdigest() == expected
            and os.path.samestat(i, path.lstat()),
            "predecessor receipt changed",
        )
        return json.loads(raw)


def _sync_parent(path):
    fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


PERMIT = Path("/root/ear-fresh-handoff-once.json")
HANDOFF_STATE = Path("/home/aytony/ear-live-v2")
PERMIT_MAX = 16 << 10
PERMIT_TTL = 300
_HASH_FIELDS = (
    "new_site",
    "controller_sha256",
    "manifest_sha256",
    "seal_sha256",
    "sealed_approval_sha256",
    "empty_active_sha256",
    "api_container_id",
)


def _no_duplicate(pairs):
    row = dict(pairs)
    require(len(row) == len(pairs), "duplicate handoff field")
    return row


def _object(raw):
    value = json.loads(raw, object_pairs_hook=_no_duplicate)
    require(type(value) is dict, "invalid handoff document")
    return value


def _bound_bytes(path, owner, limit, *, private=False):
    # Open all parents by descriptor: root never follows a service user's link.
    # Do not open a device/FIFO for I/O before fstat proves a regular file.
    d = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        require(path.is_absolute() and ".." not in path.parts, "invalid handoff path")
        for component in path.parts[1:-1]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=d)
            os.close(d)
            d = child
            st = os.fstat(d)
            require(st.st_uid in {0, owner} and not st.st_mode & 0o022, "unsafe handoff parent")
        fd = os.open(path.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=d)
        try:
            i = os.fstat(fd)
            require(
                stat.S_ISREG(i.st_mode)
                and i.st_nlink == 1
                and i.st_uid == i.st_gid == owner
                and not i.st_mode & 0o7022
                and (not private or stat.S_IMODE(i.st_mode) == 0o600)
                and 0 < i.st_size <= limit,
                "unsafe handoff file",
            )
            with open(f"/proc/self/fd/{fd}", "rb") as stream:
                raw = stream.read(limit + 1)
            last = path.lstat()
            require(
                os.path.samestat(i, last)
                and last.st_ctime_ns == i.st_ctime_ns
                and len(raw) == i.st_size,
                "handoff file changed",
            )
            return raw
        finally:
            os.close(fd)
    finally:
        os.close(d)


def _consume():
    # Called under the controller's exclusive root lock. A no-replace hard link
    # is the consumption CAS: a crash at ANY later point cannot replay this file.
    # Never replace/remove the consumed audit record automatically.
    raw = _bound_bytes(PERMIT, 0, PERMIT_MAX, private=True)
    used = PERMIT.with_suffix(PERMIT.suffix + ".consumed")
    os.link(PERMIT, used, follow_symlinks=False)
    _sync_parent(used)
    require(os.path.samestat(used.lstat(), PERMIT.lstat()), "permit changed at consumption")
    PERMIT.unlink()
    _sync_parent(used)
    require(_bound_bytes(used, 0, PERMIT_MAX, private=True) == raw, "consumed permit changed")
    return _object(raw)


def _sudo_admin():
    # Sudo policy must independently permit this top-level command for the host
    # administrator. Environment metadata is NOT an alternate grant; the root
    # permit is also mandatory. set-local/gate do not dispatch this operation.
    require(
        os.getuid() == os.geteuid() == 0
        and os.getgid() == os.getegid() == 0
        and os.environ.get("SUDO_UID") == "1000"
        and os.environ.get("SUDO_GID") == "1000"
        and os.environ.get("SUDO_USER") == pwd.getpwuid(1000).pw_name
        and os.environ.get("SUDO_COMMAND") == str(CONTROL) + " approved-handoff-once"
        and (PROC / "self/loginuid").read_text().strip() == "1000"
        and re.fullmatch(
            r"0::/user\.slice/user-1000\.slice/session-[0-9]+\.scope",
            (PROC / "self/cgroup").read_text().strip(),
        ),
        "exact administrative sudo invocation required",
    )


def _time_scope(permit):
    a, b = permit["issued_at"], permit["expires_at"]
    require(
        type(a) is int and type(b) is int and 0 < b - a <= PERMIT_TTL and a <= time.time() < b,
        "handoff permit expired or premature",
    )
    require(
        permit["host"] == socket.gethostname() == "vm-octopus" and permit["boot_id"] == boot(),
        "wrong handoff host or boot",
    )


def _artifact_scope(permit, state, rootfs):
    _time_scope(permit)
    require(
        hashlib.sha256(CONTROL.read_bytes()).hexdigest() == permit["controller_sha256"],
        "wrong installed handoff controller",
    )
    rel = rootfs.parent
    seal = _bound_bytes(rel / "sealed.json", 1000, MAX_FRAME)
    manifest = _bound_bytes(rel / "rootfs.manifest.json", 1000, 16 << 20)
    require(
        hashlib.sha256(seal).hexdigest() == permit["seal_sha256"]
        and hashlib.sha256(manifest).hexdigest() == permit["manifest_sha256"]
        and _object(seal).get("manifest") == permit["manifest_sha256"],
        "different reviewed mapped release",
    )
    installed = _object(_bound_bytes(state / "installed.json", 1000, MAX_FRAME, private=True))
    binding = _object(_bound_bytes(state / "host/binding.json", 1000, MAX_FRAME, private=True))
    api = [permit["api_container_id"], permit["api_image_id"]]
    require(
        installed["containers"]["api"] == api
        and installed["site"]["root"] == str(state)
        and installed["site"].get("lifecycle_profile")
        == binding.get("lifecycle_profile")
        == "account-purge-v1"
        and binding["version"] == 2
        and binding["installation_mode"] == "fresh"
        and [binding["api_container_id"], binding["api_image_id"]] == api,
        "different preflighted API binding",
    )
    require(
        site(state / "host/lanes", rootfs / "usr/bin/python3") == permit["new_site"],
        "different reviewed site identity",
    )


def approved_handoff_once():
    _sudo_admin()
    permit = _consume()
    require(
        set(permit)
        == set(_HASH_FIELDS)
        | {
            "version",
            "action",
            "host",
            "boot_id",
            "issued_at",
            "expires_at",
            "state",
            "rootfs",
            "excluded",
            "api_image_id",
        },
        "unexpected handoff fields",
    )
    require(
        type(permit["version"]) is int
        and permit["version"] == 1
        and permit["action"] == "handoff-empty-dev69"
        and all(
            type(permit[k]) is str and re.fullmatch(r"[0-9a-f]{64}", permit[k])
            for k in _HASH_FIELDS
        )
        and type(permit["api_image_id"]) is str
        and re.fullmatch(r"sha256:[0-9a-f]{64}", permit["api_image_id"]),
        "invalid handoff permit",
    )
    state = HANDOFF_STATE
    rootfs = state / "mapped-release/rootfs"
    require(permit["state"] == str(state) and permit["rootfs"] == str(rootfs), "wrong handoff path")
    ports = permit["excluded"]
    require(
        type(ports) is list
        and all(type(v) is int and 1 <= v <= 65535 for v in ports)
        and ports == sorted(set(ports))
        and set(ports) >= DENY,
        "incomplete handoff exclusions",
    )

    def scope():
        _artifact_scope(permit, state, rootfs)

    scope()
    handoff_empty(
        state,
        rootfs,
        set(ports),
        permit["sealed_approval_sha256"],
        permit["empty_active_sha256"],
        scope=scope,
    )


def handoff_empty(state, rootfs, excluded, sealed_sha, active_sha, *, scope=None):
    """Independent root only, same paths, known #69 controller, exclusively fenced test site.

    Old workers, restart paths and public traffic must already be fenced. Never stop them
    here. Never adopt external policy, install/drop a table or transfer existing grants.
    """
    active = R / "active.json"
    old = _reviewed_receipt(active, active_sha)
    approved = _reviewed_receipt(APPROVAL, sealed_sha)
    require(
        old["controller"] == DEV69_CONTROLLER
        and enrollment(old) == approved
        and not old.get("quarantined")
        and not old["lanes"]
        and old["state"] == str(state)
        and old["rootfs"] == str(rootfs)
        and state / "mapped-release/rootfs" == rootfs
        and old["boot"] == boot()
        and old["netns"] == identity(PROC / "1/ns/net"),
        "not an empty current predecessor",
    )
    require(
        all(type(v) is int and 1 <= v <= 65535 for v in excluded)
        and set(old["excluded"]) <= DENY | excluded,
        "lost predecessor port exclusion",
    )
    pinned = pins(state, rootfs)
    new_site = site(state / "host/lanes", rootfs / "usr/bin/python3")
    require(
        new_site != old["site"]
        and all(
            pinned[k][:2] != old["pins"][k][:2]
            for k in (str(state), str(state / "host/lanes"), str(rootfs))
        ),
        "expected a newly created generation",
    )

    def empty():
        census()
        require(
            other_tables() == old["others"]
            and table_view() == (old["shape"], {"storage": [], "gateway": []}),
            "predecessor policy changed",
        )

    empty()
    if scope is not None:
        scope()
    probe()  # same scoped packet tests as first-time installation; never import old ports.
    empty()
    new = dict(
        old,
        pins=pinned,
        site=new_site,
        excluded=sorted(DENY | excluded),
        limit=UNLIMITED,
        controller=hashlib.sha256(CONTROL.read_bytes()).hexdigest(),
    )
    check(new)
    # Seal boot approval first. A crash before publishing the live empty receipt leaves
    # the old controller hash in active.json, which cannot pass a gate on this controller.
    require(
        _reviewed_receipt(APPROVAL, sealed_sha) == approved
        and _reviewed_receipt(active, active_sha) == old,
        "reviewed receipts changed",
    )
    if scope is not None:
        scope()
        require(pins(state, rootfs) == pinned, "handoff generation pins changed")
    with tempfile.NamedTemporaryFile(mode="w", dir=APPROVAL.parent, delete=False) as out:
        json.dump(enrollment(new), out, sort_keys=True)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, APPROVAL)
    _sync_parent(APPROVAL)
    save(new)
    _sync_parent(active)
    match_enrollment(json.loads(active.read_bytes()), state, rootfs, excluded, UNLIMITED)
    check(new)


def quarantine(st):
    # An integrity failure is sticky. Close existing dynamic permits only if
    # this is still the enrolled boot, namespace and owned table structure;
    # do not try to repair/adopt a different or unrecognisable firewall.
    try:
        if (
            st["boot"] == boot()
            and st["netns"] == identity(PROC / "1/ns/net")
            and table_view()[0] == st["shape"]
        ):
            replace_ports({})
    finally:
        save(st | {"quarantined": True})


def dynamic(action, selector, raw):
    st = json.loads((R / "active.json").read_bytes())
    require(selector == st["site"] and re.fullmatch("[a-f0-9]{64}", selector), "wrong generation")
    require(not st.get("quarantined"), "quarantined generation; independent review required")
    rows = parse_lanes(raw, st["excluded"], st["limit"])
    try:
        check(st)
    except Exception:
        quarantine(st)
        raise
    if action == "gate":
        require(rows == st["lanes"], "unregistered plans")
        return
    require(action == "set-local", "invalid action")
    if rows == st["lanes"]:
        return
    check_listeners(rows, st["lanes"], st["pins"])
    # Never transfer ownership of a live role to another claim in one call.
    require(
        all(claim not in rows or rows[claim] == ports for claim, ports in st["lanes"].items()),
        "lane role changed",
    )
    before, after = endpoints(st["lanes"]), endpoints(rows)
    require(all(before[p] == after[p] for p in before.keys() & after), "endpoint owner changed")
    try:
        replace_ports(rows)
        st["lanes"] = rows
        check(st)
        save(st)
    except BaseException:
        # Even if nft succeeded but readback/receipt failed, do not leave NEW grants.
        quarantine(st)
        raise


def main(args):
    os.umask(0o077)
    root_paths()
    with (R / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        replacing = len(args) == 7 and args[0] == "install" and args[5] == REPLACE_FLAG
        if replacing or (len(args) == 5 and args[0] in ("install", "verify-enrollment")):
            # Do NOT grant this operation in sudoers. Run only from root's session.
            require("SUDO_USER" not in os.environ, "install requires independent root session")
            excluded = set(map(int, args[3].split(",")))
            limit = UNLIMITED if args[4] == UNLIMITED else int(args[4])
            require(valid_limit(limit), "invalid site limits")
            if args[0] == "install":
                install(
                    Path(args[1]),
                    Path(args[2]),
                    excluded,
                    limit,
                    replace_sha256=args[6] if replacing else None,
                )
            else:
                receipt = R / "active.json"
                # A boot-only receipt must match this submission before restore installs policy.
                st = json.loads((receipt if receipt.exists() else APPROVAL).read_bytes())
                match_enrollment(st, Path(args[1]), Path(args[2]), excluded, limit)
        elif args == ["approved-handoff-once"]:
            approved_handoff_once()
        elif len(args) == 6 and args[0] == "handoff-empty-dev69":
            require("SUDO_USER" not in os.environ, "handoff requires independent root session")
            handoff_empty(
                Path(args[1]), Path(args[2]), set(map(int, args[3].split(","))), args[4], args[5]
            )
        elif args in (["seal-boot"], ["restore"]):
            require(
                "SUDO_USER" not in os.environ, "boot maintenance requires independent root session"
            )
            (seal_boot if args == ["seal-boot"] else restore)()
        elif len(args) >= 3 and args[0] in ("gate", "set-local"):
            # Multiple argv fields avoid Linux's single argument size limit. All
            # chunks form ONE complete snapshot, checked before one transaction.
            require(re.fullmatch("[a-f0-9]{64}", args[1]), "wrong generation")
            chunks = args[2:]
            require(sum(map(len, chunks)) + len(chunks) - 1 <= MAX_FRAME, "lane frame")
            dynamic(args[0], args[1], ",".join(chunks))
        else:
            raise Refused("invalid invocation")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Exception as exc:
        # Never echo paths, subprocess output or untrusted argument text via sudo.
        print(
            "fresh network denied:",
            str(exc) if isinstance(exc, Refused) else type(exc).__name__,
            file=sys.stderr,
        )
        sys.exit(1)
