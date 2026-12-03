"""Closed retained-role contracts; opt-in REAL namespaces with synthetic sources only.

EAR_C32_TEST_RETAINED_KERNEL=1 builds an unpublished stdlib fixture, overlays
fixed source names in a PRIVATE mount namespace, and runs production assembler,
posture, PID-1 reaper and exec. No production paths are read/written, no Docker,
model, GPU, original locks/DBs or network services. Local dependency copying is
not release provenance or original-service/DNS acceptance.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
from dataclasses import asdict, replace
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import octopus_mapped_launcher as m
    import octopus_mapped_offline as offline
finally:
    sys.path.pop(0)


def role_binds(role="recording"):
    result = []
    for i, target in enumerate(sorted(m._RETAINED_ROLES[role])):
        source, uid, mode, ro = m._RETAINED_PATHS[target]
        file = target.endswith(".json")
        cls = m.FilePin if file else m.InodePin
        pin = cls(
            7,
            100 + i,
            uid,
            uid,
            (stat.S_IFREG if file else stat.S_IFDIR) | mode,
            *((1, 2, 10) if file else (None, None, None)),
        )
        result.append(m.RetainedBind(source, target, pin, ro))
    return tuple(result)


def authority():
    return tuple(
        m.DirectoryBind(
            "/srv/authority/" + Path(t).name,
            t,
            m.InodePin(7, 200 + i, 110000, 110000, stat.S_IFDIR | 0o700),
            True,
        )
        for i, t in enumerate(sorted(m._RETAINED_AUTHORITY))
    )


def retained_spec(role="recording", subject="static-alpha", common=None):
    return m.LaunchSpec(
        "retained_probe",
        subject,
        (role,),
        "@retained-" + role,
        (),
        (*role_binds(role), *(authority() if common is None else common)),
    )


def assembly(spec):
    return m.AssemblyConfig(
        1,
        "/usr/bin/python3",
        str(HERE / "octopus_mapped_launcher.py"),
        "/srv/reviewed",
        m.InodePin(7, 999, 1000, 1000, stat.S_IFDIR | 0o755, 1, 2, 10),
        "/usr/bin/python3",
        4,
        500,
        True,
        True,
        (spec,),
    )


@pytest.mark.parametrize("role", ["recording", "extraction"])
def test_retained_roundtrip_and_exact_selector(role):
    c = assembly(retained_spec(role))
    assert m._decode(json.dumps(asdict(c)).encode()) == c
    assert c.select("retained_probe", "static-alpha", (role,)) == c.launches[0]
    for args in (
        ("recording", "static-alpha", ()),
        ("retained_probe", "static-beta", (role,)),
        ("retained_probe", "static-alpha", (role, "--execute")),
    ):
        with pytest.raises(ValueError):
            c.select(*args)


@pytest.mark.parametrize("role", ["recording", "extraction"])
def test_retained_sources_targets_owner_mode_and_mutability_are_closed(role):
    for b in role_binds(role):
        for changes in (
            {"source": "/home/aytony"},
            {"source": b.source + "-other"},
            {"source": b.source + "/child"},
            {"target": "/ear-c32/arbitrary"},
            {"target": b.target + "/child"},
            {"read_only": not b.read_only},
            {"pin": replace(b.pin, uid=1234)},
            {"pin": replace(b.pin, gid=1234)},
            {"pin": replace(b.pin, mode=b.pin.mode | 0o020)},
        ):
            with pytest.raises(ValueError):
                replace(b, **changes)
        # Same metadata cannot be smuggled through the general mount class.
        with pytest.raises(ValueError):
            m.DirectoryBind(b.source, b.target, b.pin, b.read_only)


@pytest.mark.parametrize("role", ["recording", "extraction"])
def test_retained_specs_require_complete_roles_and_read_only_authority(role):
    s = retained_spec(role)
    for changes in (
        {"subject": None},
        {"operation": "probe"},
        {"entrypoint": "@probe"},
        {"entrypoint": "/opt/ear-c32/octopus_existing_runtime.py"},
        {"extra_argv": ("shell",)},
        {"arguments": ("--execute",)},
        {"binds": s.binds[1:]},
        {"binds": (*s.binds, s.binds[0])},
        {"binds": (*s.binds[:-1], replace(s.binds[-1], read_only=False))},
    ):
        with pytest.raises(ValueError):
            replace(s, **changes)
    with pytest.raises(ValueError):
        replace(s, binds=(*s.binds[:-1], replace(s.binds[-1], source=s.binds[0].source)))
    for operation in m.OPERATIONS - {"retained_probe"}:
        with pytest.raises(ValueError):
            m.LaunchSpec(operation, "static-alpha", (), "/opt/ear-c32/other.py", (), s.binds)


def test_config_pin_checks_replacement_mutation_and_owner():
    pin = next(b.pin for b in role_binds() if type(b.pin) is m.FilePin)
    for field in ("mtime_ns", "ctime_ns", "size"):
        with pytest.raises(ValueError):
            replace(pin, **{field: None})
    from types import SimpleNamespace

    info = dict(
        st_dev=pin.dev,
        st_ino=pin.ino,
        st_uid=10001,
        st_gid=10001,
        st_mode=pin.mode,
        st_mtime_ns=1,
        st_ctime_ns=2,
        st_size=10,
    )
    pin.check(SimpleNamespace(**info), mapped=True)
    for key in info:
        with pytest.raises(ValueError):
            pin.check(SimpleNamespace(**(info | {key: info[key] + 1})), mapped=True)


def test_probe_never_claims_execution_network_or_peer_readiness():
    compile(m._PROBE_CODE.rsplit("print(", 1)[0] + m._RETAINED_PROBE_CODE, "retained", "exec")
    assert '"execution_enabled":False' in m._RETAINED_PROBE_CODE
    assert '"network_verified":False' in m._RETAINED_PROBE_CODE
    assert '"peer_verified":False' in m._RETAINED_PROBE_CODE


def _copy_runtime(root):
    """Copy only local public executables/stdlib/ELF libs; never bind host /usr."""
    import re

    python = Path("/usr/bin/python3").resolve()
    stdlib = Path(
        subprocess.check_output(
            (str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('stdlib'))"),
            text=True,
        ).strip()
    )

    def copy(source):
        destination = root / str(source).lstrip("/")
        if not destination.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination, follow_symlinks=True)
            destination.chmod(0o755 if os.access(source, os.X_OK) else 0o644)

    copy(python)
    (root / "usr/bin/python3").symlink_to(python.name)
    copy(Path("/usr/bin/sh"))
    shutil.copytree(
        stdlib,
        root / str(stdlib).lstrip("/"),
        ignore=shutil.ignore_patterns(
            "__pycache__", "site-packages", "test", "tests", "lib-dynload"
        ),
    )
    # Only modules used by this stdlib-only probe/shim, not optional Tk/readline.
    extension_probe = (
        "import sys,json,os,ctypes,fcntl,select,shlex,signal,socket,stat,struct,"
        "subprocess,tempfile,time,datetime,dataclasses,hashlib,pathlib,typing,errno,argparse; "
        "print('\\n'.join(m.__file__ for m in sys.modules.values() "
        "if getattr(m,'__file__','').endswith('.so')))"
    )
    extensions = [
        Path(p)
        for p in subprocess.check_output(
            (str(python), "-I", "-c", extension_probe), text=True
        ).splitlines()
    ]
    for extension in extensions:
        copy(extension)
    binaries = [python, Path("/usr/bin/sh"), *extensions]
    for executable in binaries:
        result = subprocess.run(
            ("ldd", str(executable)), capture_output=True, text=True, check=True
        )
        assert "not found" not in result.stdout
        for path in re.findall(r"(?:=>\s+|^\s*)(/[^\s]+)", result.stdout, re.M):
            original = Path(path)
            # The launcher synthesizes /lib* -> /usr/lib*.
            normalized = Path("/usr" + path) if path.startswith(("/lib/", "/lib64/")) else original
            destination = root / str(normalized).lstrip("/")
            if not destination.exists():
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(original, destination)
                destination.chmod(0o755)
    for directory in (root, *[p for p in root.rglob("*") if p.is_dir()]):
        directory.chmod(0o755)


# Exec'd after the REAL assembler/chroot/drop, before the production builtin probe.
# No stock worker or model runs. All content below is synthetic, including config.
_CHECK = r"""
import errno,json,os,subprocess,sys
from pathlib import Path
sys.path.insert(0,"/opt/ear-c32")
import ear_recording_offline as stock
role=sys.argv[1]; reject=sys.argv[2] in {"wrong-uid","wrong-gid"}
assert not any(os.path.lexists(p) for p in ("/home","/run","/var","/sys","/proc/sys"))
assert os.getresuid()==os.getresgid()==(10001,)*3 and not os.getgroups()
config=Path("/private/worker.json" if role=="recording" else "/private/config.json")
before=config.read_bytes(); value=json.loads(before)
assert value["storage_url"] == ("http://127.0.0.1:18100" if role=="recording" else "http://storage:8000")
assert value["gateway_url"]=="http://gateway:8077"
# Actual writes must fail, not just read_only metadata.
for path in (config,Path("/ear-c32/directory/accounts.json"),Path("/ear-c32/policy/settings.json")):
    try: path.open("ab")
    except OSError as e: assert e.errno in (errno.EROFS,errno.EACCES)
    else: raise AssertionError("RO resource was writable")
if role=="recording":
    assert value["spool_root"]=="/recording-spool/intake"
    assert value["scratch_dir"]=="/scratch" and value["module_state_dir"]=="/recording-policy"
    for name in ("ffmpeg","ffprobe"):
        assert value[name+"_path"]=="/opt/ear-formal/peer/"+name
    assert value["launcher_argv"]==["/opt/ear-formal/peer/recognize"]
    try: Path("/recording-policy/new").write_text("never")
    except OSError as e: assert e.errno in (errno.EROFS,errno.EACCES)
    else: raise AssertionError("policy writable")
    for root in (Path("/recording-spool/intake"),Path("/scratch")):
        (root/"write-probe").write_bytes(b"synthetic")
        assert (root/"write-probe").read_bytes()==b"synthetic"
        (root/"write-probe").unlink()
    jobs=[("ffprobe",stock.PROBE_ARGS,b"synthetic",b'{"streams":[]}'),
          ("ffmpeg",stock.pcm_args("aac"),b"synthetic",b"\x00\x01"),
          ("recognize",("--started-at","2026-01-01T00:00:00.000000Z","--ended-at","2026-01-01T00:00:01.000000Z"),b"R"*44,b'{"synthetic":true}')]
    if reject: jobs=jobs[:1]
    for name,args,body,want in jobs:
        with os.fdopen(os.memfd_create("synthetic",os.MFD_CLOEXEC),"w+b") as f:
            f.write(body); f.seek(0)
            result=subprocess.run(("/opt/ear-formal/peer/"+name,*args),stdin=f,capture_output=True,env={})
        if reject:
            assert result.returncode==1 and result.stdout==b""
            assert result.stderr==b"mapped offline unavailable\n"
        else:
            assert result.returncode==0 and result.stdout==want and not result.stderr,(name,result)
else:
    assert value["state_dir"]=="/state"
    Path("/state/write-probe").write_bytes(b"synthetic")
    Path("/state/write-probe").unlink()
assert config.read_bytes()==before
print(json.dumps({"fixture":"synthetic","original_literals":True,"writes_checked":True,
                  "shim_execs":(1 if reject else 3) if role=="recording" else 0}),flush=True)
"""


def _kernel_main(base_text, role, fault):
    base = Path(base_text)
    root = base / "root"
    linux = m.Linux()
    m._check_maps()
    assert os.getpid() == 1 and os.getppid() == 0
    last = int(Path("/proc/sys/kernel/cap_last_cap").read_text())
    net = m._namespace("net")
    linux.mount(None, "/", None, m._MS_REC | m._MS_PRIVATE)
    # These two overlays exist ONLY in the fresh mount namespace. They hide
    # originals before ANY source traversal; no mkdir/chown of a real volume.
    for parent in ("/home/aytony/.local", "/run/user/1000"):
        linux.mount("tmpfs", parent, "tmpfs", m._SAFE_MOUNT, "mode=0700,size=4m")
    payload = {
        "storage_url": "http://127.0.0.1:18100" if role == "recording" else "http://storage:8000",
        "gateway_url": "http://gateway:8077",
        "state_dir": "/state",
        "spool_root": "/recording-spool/intake",
        "scratch_dir": "/scratch",
        "module_state_dir": "/recording-policy",
        "ffmpeg_path": "/opt/ear-formal/peer/ffmpeg",
        "ffprobe_path": "/opt/ear-formal/peer/ffprobe",
        "launcher_argv": ["/opt/ear-formal/peer/recognize"],
    }
    bindings = []
    for target in sorted(m._RETAINED_ROLES[role]):
        source, uid, mode, ro = m._RETAINED_PATHS[target]
        path = Path(source)
        path.parent.mkdir(parents=True, exist_ok=True)
        file = target.endswith(".json")
        if file:
            path.write_text(json.dumps(payload))
            path.parent.chmod(0o700)
        else:
            path.mkdir(mode=mode)
        if target in {"/d", "/r"}:
            m._bind(linux, str(base / target.lstrip("/")), source, read_only=True)
        else:
            path.chmod(mode)
            os.chown(path, 10001 if uid == 110000 else 0, 10001 if uid == 110000 else 0)
        if target == "/recording-spool/intake" and fault == "nested-source":
            (path / "nested").mkdir(mode=0o755)
            m._bind(linux, str(base / "d"), str(path / "nested"), read_only=True)
        if file and fault == "hardlink-config":
            os.link(path, path.with_name("alias.json"))
        cls = m.FilePin if file else m.InodePin
        info = path.stat()
        if file:
            os.chown(path.parent, 10001, 10001)
        pin = replace(cls.capture(info, immutable=file), uid=uid, gid=uid)
        if target == "/recording-spool/intake":
            if fault == "wrong-pin":
                pin = replace(pin, ino=pin.ino + 1)
            elif fault == "source-symlink":
                path.rename(path.with_name("retained-original"))
                path.symlink_to("retained-original", target_is_directory=True)
        bindings.append(m.RetainedBind(source, target, pin, ro))
    linux.mount("tmpfs", str(base / "authority"), "tmpfs", m._SAFE_MOUNT, "mode=0700,size=4m")
    for target in sorted(m._RETAINED_AUTHORITY):
        path = base / "authority" / Path(target).name
        path.mkdir(parents=True, mode=0o700)
        for name in ("accounts.json", "settings.json"):
            (path / name).write_text('{"synthetic":true}')
            (path / name).chmod(0o600)
            os.chown(path / name, 10001, 10001)
        info = path.stat()
        os.chown(path, 10001, 10001)
        pin = replace(m.InodePin.capture(info), uid=110000, gid=110000)
        bindings.append(m.DirectoryBind(str(path), target, pin, True))
    spec = m.LaunchSpec(
        "retained_probe", "static-alpha", (role,), "@retained-" + role, (), tuple(bindings)
    )
    config = replace(
        assembly(spec),
        rootfs=str(root),
        rootfs_pin=replace(m.InodePin.capture(root.stat(), immutable=True), uid=1000, gid=1000),
        network_dev=net[0],
        network_ino=net[1],
    )
    (base / "stage").mkdir(mode=0o700)
    m._assemble(linux, config, spec, str(base / "stage"))
    m._drop(linux, last)
    m.check_posture(spec)
    checked = subprocess.run(
        (config.runtime_python, "-I", "-B", "-c", _CHECK, role, fault), capture_output=True, env={}
    )
    assert checked.returncode == 0, checked.stderr.decode()
    os.write(1, checked.stdout)
    # No fake _exec, fake mount or relaxed protected ancestor checks.
    return m._run_pid1(spec, config)


@pytest.mark.skipif(
    os.environ.get("EAR_C32_TEST_RETAINED_KERNEL") != "1" or sys.platform != "linux",
    reason="opt-in synthetic retained namespace / original-path exec",
)
@pytest.mark.parametrize(
    "role,fault",
    [
        ("recording", "good"),
        ("extraction", "good"),
        *(
            ("recording", fault)
            for fault in (
                "missing-shim",
                "stock-shim",
                "wrong-pin",
                "source-symlink",
                "nested-source",
                "hardlink-config",
                "wrong-uid",
                "wrong-gid",
            )
        ),
    ],
)
def test_real_retained_namespace_original_paths_and_exec(role, fault):
    assert os.getresuid() == os.getresgid() == (1000,) * 3
    # Protected ancestors, unlike /tmp; private tmpfs overlays contain all mapped data.
    cache = Path.home() / ".cache"
    with tempfile.TemporaryDirectory(prefix="ear-retained-test-", dir=cache) as text:
        base = Path(text)
        root = base / "root"
        (base / "authority").mkdir(mode=0o700)
        for name in ("usr", "opt/ear-c32", "opt/ear-formal/peer", "etc"):
            (root / name).mkdir(parents=True, exist_ok=True)
        _copy_runtime(root)
        for source in (
            HERE / "octopus_mapped_offline.py",
            HERE.parent.parent / "tools/ear_recording_offline.py",
        ):
            shutil.copyfile(source, root / "opt/ear-c32" / source.name)
            (root / "opt/ear-c32" / source.name).chmod(0o644)
        offline.install_shims(root / "opt/ear-formal/peer")
        if fault == "missing-shim":
            (root / "opt/ear-formal/peer/recognize").unlink()
        elif fault == "stock-shim":
            (root / "opt/ear-formal/peer/recognize").write_text("#!/bin/sh\nexit 0\n")
        done = threading.Event()
        errors, received, threads, listeners, denied = [], [], [], [], []

        def exact(conn, length):
            out = b""
            while len(out) < length:
                part = conn.recv(length - len(out))
                assert part
                out += part
            return out

        def serve(listener, lane):
            import struct

            frame = struct.Struct("!4sBI")
            try:
                while not done.is_set():
                    try:
                        conn, _ = listener.accept()
                    except TimeoutError:
                        continue
                    with conn:
                        conn.settimeout(10)
                        pid, uid, gid = offline._UCRED.unpack(
                            conn.getsockopt(
                                socket.SOL_SOCKET, socket.SO_PEERCRED, offline._UCRED.size
                            )
                        )
                        assert pid > 0 and (uid, gid) == (110000, 110000)
                        if fault in {"wrong-uid", "wrong-gid"}:
                            assert conn.recv(1) == b""  # Reject before any header/payload.
                            denied.append((uid, gid))
                            continue
                        magic, op, size = frame.unpack(exact(conn, frame.size))
                        assert magic == b"EAO1" and op in ({1, 2, 3} if lane == "d" else {4})
                        if op == 4:
                            exact(conn, 54)
                        body = exact(conn, size)
                        received.append((lane, op, len(body)))
                        reply = {1: b'{"streams":[]}', 2: b"\x00\x01", 4: b'{"synthetic":true}'}[op]
                        conn.sendall(frame.pack(b"EAO1", 0, len(reply)) + reply)
            except BaseException as exc:
                errors.append(exc)

        try:
            for lane in ("d", "r"):
                directory = base / lane
                directory.mkdir(mode=0o711)
                directory.chmod(0o711)
                listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                listeners.append(listener)
                listener.bind(str(directory / "execution.sock"))
                (directory / "execution.sock").chmod(0o622)
                if fault in {"wrong-uid", "wrong-gid"}:
                    uid, gid = (10001, 0) if fault == "wrong-uid" else (0, 10001)
                    setup = (
                        "import os,socket,sys; os.setgroups([]); "
                        "u,g=int(sys.argv[2]),int(sys.argv[3]); "
                        "os.setresgid(g,g,g); os.setresuid(u,u,u); "
                        "socket.socket(fileno=int(sys.argv[1])).listen(8)"
                    )
                    subprocess.run(
                        (
                            "/usr/bin/unshare",
                            "--user",
                            "--map-users",
                            "0:1000:1",
                            "--map-users",
                            "1:100000:65536",
                            "--map-groups",
                            "0:1000:1",
                            "--map-groups",
                            "1:100000:65536",
                            "--setgroups=allow",
                            "--",
                            "/usr/bin/python3",
                            "-I",
                            "-B",
                            "-c",
                            setup,
                            str(listener.fileno()),
                            str(uid),
                            str(gid),
                        ),
                        pass_fds=(listener.fileno(),),
                        capture_output=True,
                        check=True,
                        env={},
                    )
                else:
                    listener.listen(8)
                listener.settimeout(0.1)
                thread = threading.Thread(target=serve, args=(listener, lane))
                threads.append(thread)
                thread.start()
            command = (
                "/usr/bin/unshare",
                "--user",
                "--mount",
                "--pid",
                "--fork",
                "--propagation",
                "private",
                "--map-users",
                "0:1000:1",
                "--map-users",
                "1:100000:65536",
                "--map-groups",
                "0:1000:1",
                "--map-groups",
                "1:100000:65536",
                "--setgroups=allow",
                "--",
                sys.executable,
                "-I",
                "-B",
                str(Path(__file__).resolve()),
                "--_kernel",
                text,
                role,
                fault,
            )
            result = subprocess.run(command, capture_output=True, env={})
            if fault in {
                "missing-shim",
                "stock-shim",
                "wrong-pin",
                "source-symlink",
                "nested-source",
                "hardlink-config",
            }:
                assert result.returncode != 0 and not result.stdout
                assert not received and not denied and not errors
                # No accidental early fixture/import failure may count as rejection.
                assert b"octopus_mapped_launcher.py" in result.stderr
                return
            assert result.returncode == 0, result.stderr.decode()
            rows = [json.loads(line) for line in result.stdout.splitlines()]
            reject = fault in {"wrong-uid", "wrong-gid"}
            assert rows[0]["shim_execs"] == ((1 if reject else 3) if role == "recording" else 0)
            proof = rows[1]
            assert proof["status"] == "paths_verified" and proof["role"] == role
            assert not proof["network_verified"] and not proof["execution_enabled"]
            assert m._RETAINED_ROLES[role] <= proof["paths"].keys()
            assert len(received) == (3 if role == "recording" and not reject else 0)
            assert len(denied) == (1 if reject else 0)
            print(
                json.dumps(
                    {"synthetic_namespace": proof, "protocol_requests": received}, sort_keys=True
                )
            )
        finally:
            done.set()
            for thread in threads:
                thread.join(12)
                assert not thread.is_alive()
            for listener in listeners:
                listener.close()
        assert not errors, errors


if __name__ == "__main__":
    assert sys.argv[1] == "--_kernel"
    raise SystemExit(_kernel_main(sys.argv[2], sys.argv[3], sys.argv[4]))
