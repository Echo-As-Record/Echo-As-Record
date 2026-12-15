"""Synthetic protocol tests; privileged jail test only on a disposable Linux runner."""

from __future__ import annotations

import array
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from ear_adapter.recognition_decode import FFmpegDecoder

from modules.preprocessing.recording.runtime import ascend_engine, broker, build_runtime, proxy

HERE = Path(__file__).resolve().parents[1] / "runtime"


def header(*args: str) -> bytes:
    return "\0".join(args).encode("ascii")


@pytest.mark.skipif(not shutil.which("g++"), reason="requires the restricted release toolchain")
@pytest.mark.parametrize("machine", ["aarch64", "x86_64"])
def test_sealed_cpu_support(tmp_path, monkeypatch, machine):
    # Compile on the current host; only the file layout is parameterized here.
    monkeypatch.setattr(build_runtime.platform, "machine", lambda: machine)
    build_runtime.restricted_cpu_support(tmp_path)
    files = set(json.loads(build_runtime.inventory(tmp_path)))
    expected = {"torch_entropy.so"}
    if machine == "aarch64":
        expected.add("proc/cpuinfo")
        info = (tmp_path / "proc/cpuinfo").read_text()
        assert info.count("processor") == 2 and "Features" not in info
        for name in ("possible", "present"):
            path = f"sys/devices/system/cpu/{name}"
            assert (tmp_path / path).read_bytes() == b"0-1\n"
            expected.add(path)
    assert files == expected
    # Exercise the pinned c10 ABI outside the test process: failure terminates
    # the caller rather than returning a constant or a partially filled seed.
    code = """
import ctypes, sys
seed = ctypes.CDLL(sys.argv[1])._ZN3c106detail25getNonDeterministicRandomEb
seed.argtypes = [ctypes.c_bool]
seed.restype = ctypes.c_uint64
assert len({seed(False) for _ in range(8)}) == 8
if len(sys.argv) > 2:
    seed(True)
"""
    command = [sys.executable, "-IBS", "-c", code, tmp_path / "torch_entropy.so"]
    subprocess.run(command, check=True)
    assert subprocess.run([*command, "cuda"]).returncode == 125


def test_exact_recognition_and_decoder_commands(tmp_path):
    with pytest.raises(ValueError, match="CPU only"):
        build_runtime.build(tmp_path, cuda=True, restricted=True)
    d = FFmpegDecoder("/bin/ffmpeg", "/bin/ffprobe")
    for args in (d._probe_command(), d._pcm_command("aac"), d._pcm_command("alac")):
        cmd = (Path(args[0]).name, *args[1:])
        assert broker.command(header(*cmd)) == cmd
        for invalid in ((*cmd, "-y", "/tmp/output"), (*cmd[:-1], "file:foo")):
            with pytest.raises(ValueError):
                broker.command(header(*invalid))
    for args in (
        ("--check", "cpu-cpu-cpu", "--ear-stage", "ambient"),
        ("--session", "cpu-cpu-cpu", "--ear-stage", "speech", "1:32:2048"),
        (
            "--ear-placement",
            "cpu-cpu-cpu",
            "--ear-stage",
            "speech",
            "--started-at",
            "2000-01-01T00:00:00.000000Z",
            "--ended-at",
            "2000-01-01T00:00:01Z",
        ),
    ):
        assert broker.command(header("recognize", *args))[1:] == args
    for args in (
        ("ffmpeg", "-i", "fd:"),
        ("ffprobe", "-version", ""),
        ("recognize", "--check", "cuda-cpu-cpu"),
        ("recognize", "--session", "cpu-cpu-cpu", "--ear-stage", "ambient"),
        ("recognize", "--session", "cpu-cpu-cpu", "1:32:5000"),
        ("recognize", "--session", "cpu-cpu-cpu", "/tmp/a"),
        ("x" * 2049,),
        ("",),
    ):
        with pytest.raises(ValueError):
            broker.command(header(*args))


def test_reject_fd_passing_and_truncation():
    a, b = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with a, b:
        assert broker.authorized(a) == (os.getuid() == os.getgid() == 10001)
        b.sendmsg([b"E"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [b.fileno()]))])
        with pytest.raises(ValueError):
            broker.packet(a, 1)
        b.send(b"xx")
        with pytest.raises(ValueError):
            broker.packet(a, 1)
        b.close()
        with pytest.raises(ValueError):
            broker.packet(a, 1)


def test_decoder_bytes_are_sealed_and_seekable():
    a, b = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with a, b, os.fdopen(os.memfd_create("test", os.MFD_ALLOW_SEALING), "w+b", buffering=0) as f:
        b.send(b"Dsynthetic")
        b.send(b"E")
        broker.stage(a, f.fileno(), time.monotonic() + 2, False)
        assert f.read() == b"synthetic"
        f.seek(2)
        assert f.read() == b"nthetic"
        with pytest.raises(PermissionError):
            f.write(b"stop")
        with pytest.raises(TimeoutError):
            broker.stage(a, f.fileno(), 0, False)


def fake_execute(jail, scratch, uid, argv, source, output, parent):
    os.dup2(source, 0)
    os.dup2(output, 1)
    os.closerange(3, 1 << 20)
    os.execv(
        sys.executable,
        [
            sys.executable,
            "-IBS",
            "-c",
            "import sys\nfor line in sys.stdin.buffer:\n"
            " sys.stdout.buffer.write(line);sys.stdout.buffer.flush()",
        ],
    )


def test_duplex_pipelined_client(tmp_path, monkeypatch):
    monkeypatch.setattr(broker, "execute", fake_execute)
    monkeypatch.setattr(os, "chown", lambda *args: None)
    (tmp_path / "work").mkdir()
    a, b = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with a, b, tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as out:
        data = b"a" * 800000 + b"\n" + b"b" * 800000 + b"\n"
        source.write(data)
        source.seek(0)
        client = subprocess.Popen(
            [
                sys.executable,
                "-IBS",
                "-c",
                'import socket,runpy,sys;sys.exit(runpy.run_path(sys.argv[1])["relay"]('
                'socket.socket(fileno=int(sys.argv[2])),["recognize","--session","cpu-cpu-cpu"]))',
                proxy.__file__,
                str(b.fileno()),
            ],
            stdin=source,
            stdout=out,
            pass_fds=(b.fileno(),),
        )
        b.close()
        try:
            broker.run(a, tmp_path, 400000)
            assert client.wait(5) == 0
            out.seek(0)
            assert out.read() == data
        finally:
            client.kill()
            client.wait()
    assert not any((tmp_path / "work").iterdir())


@pytest.mark.skipif(not shutil.which("gcc"), reason="requires a native C compiler")
def test_exact_restricted_thread_flags(tmp_path):
    # An older filter makes every clone harmless. The newer production filter's
    # EPERM takes precedence over EAGAIN only for a denied combination.
    source = r"""
#define EAR_CHROOT_CPU
#define main jail_entry
#include "isolate.c"
#undef main
static int check(unsigned long flags, int error) {
    return syscall(SYS_clone, flags, 0, 0, 0, 0) == -1 && errno == error;
}
int main(int argc, char **argv) {
    struct sock_filter guard[] = {
        LOAD(nr), BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, SYS_clone, 0, 1),
        BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_ERRNO|EAGAIN),
        BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_ALLOW)
    };
    struct sock_fprog p = {.len = 4, .filter = guard};
    REQUIRE(!prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0));
    REQUIRE(!prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &p));
    int decoder = argc > 1;
    restrict_calls(0, decoder);
    REQUIRE(check(0x3d0f00, EAGAIN));
    REQUIRE(check(0x7d0f00, decoder ? EAGAIN : EPERM));
    for (int bit = 0; bit < 64; bit++) {
        if ((1UL << bit) == CLONE_DETACHED) continue;
        REQUIRE(check(0x3d0f00 ^ (1UL << bit), EPERM));
        REQUIRE(check(0x7d0f00 ^ (1UL << bit), EPERM));
    }
    REQUIRE(check(SIGCHLD, EPERM));
    REQUIRE(syscall(SYS_clone3, NULL, 0) == -1 && errno == ENOSYS);
    return 0;
}
"""
    test = tmp_path / "threads"
    subprocess.run(
        ["gcc", "-O2", "-I", HERE, "-xc", "-", "-o", test], input=source.encode(), check=True
    )
    for args in ([], ["decoder"]):
        subprocess.run([test, *args], timeout=5, check=True)


_FIXTURE = r"""
#define _GNU_SOURCE
#include <unistd.h>
#include <stdio.h>
#include <sys/socket.h>
#include <sys/prctl.h>
#include <fcntl.h>
#include <string.h>
#include <errno.h>
#include <signal.h>
#include <pthread.h>
#include <sys/stat.h>
#include <stdint.h>
#include <stdlib.h>
static void *ok(void *value) { return value; }
int main(int argc, char **argv) {
  uid_t id=getuid();
  if(id<400000 || id>=500000 || id!=getgid() || getgroups(0,NULL)!=0) return 1;
  struct stat st;
  if(!stat("/proc",&st) || !stat("/etc/passwd",&st) || !stat("/run",&st)) return 2;
  if(open("/entry",O_WRONLY)>=0 || open("/.write",O_CREAT|O_WRONLY,0600)>=0) return 3;
  if(setuid(0)!=-1 || socket(AF_UNIX,SOCK_STREAM,0)!=-1 || socket(AF_INET,SOCK_STREAM,0)!=-1 ||
     socket(AF_INET6,SOCK_STREAM,0)!=-1 || fork()!=-1 || kill(getpid(),0)!=-1) return 4;
  if(open("scratch",O_CREAT|O_WRONLY,0600)<0) return 5;
  pthread_t t; if(pthread_create(&t,NULL,ok,NULL)||pthread_join(t,NULL)) return 6;
  if(!strcmp(argv[0],"/bin/ffprobe")) {
    if(lseek(0,-1,SEEK_END)!=2 || getchar()!='c' || write(0,"x",1)!=-1) return 7;
    puts("seekable");return 0;
  }
  if(argc>3&&!strcmp(argv[3],"--session")) {
    printf("%u\n",id);fflush(stdout);
    char line[32];while(fgets(line,sizeof(line),stdin)){fputs(line,stdout);fflush(stdout);}
  }
  return 0;
}
"""


@pytest.mark.skipif(
    os.getenv("EAR_TEST_RESTRICTED_BROKER") != "1", reason="requires disposable root runner"
)
def test_root_broker(tmp_path):
    assert os.getuid() == 0
    with tempfile.TemporaryDirectory(prefix="ear-test-", dir="/opt") as name:
        base = Path(name)
        base.chmod(0o755)
        jail = base / "recording-jail"
        (jail / "work").mkdir(parents=True)
        (jail / "bin").mkdir()
        (jail / "python/bin").mkdir(parents=True)
        subprocess.run(
            ["gcc", "-static", "-O2", "-DEAR_CHROOT_CPU", HERE / "isolate.c", "-o", jail / "entry"],
            check=True,
        )
        subprocess.run(
            ["gcc", "-static", "-pthread", "-xc", "-", "-o", jail / "python/bin/python3.12"],
            input=_FIXTURE.encode(),
            check=True,
        )
        shutil.copy2(jail / "python/bin/python3.12", jail / "bin/ffprobe")
        (jail / "recognize.py").write_text("# synthetic")
        root = base / "runtimes/recording_upload"
        root.mkdir(parents=True)
        (root / "jail.json").write_bytes(build_runtime.inventory(jail))
        (jail / "work").chmod(0o711)
        shutil.copy2(HERE / "broker.py", root / "broker.py")
        endpoint = base / "socket"
        script = (
            'import sys,runpy,pathlib; main=runpy.run_path(sys.argv.pop())["main"];'
            'main.__globals__["ENDPOINT"]=pathlib.Path(sys.argv.pop());main()'
        )
        server = subprocess.Popen(
            [sys.executable, "-IBS", "-c", script, endpoint, root / "broker.py"]
        )
        try:
            deadline = time.monotonic() + 10
            while not endpoint.exists() or endpoint.stat().st_mode & 0o777 != 0o660:
                assert time.monotonic() < deadline and server.poll() is None
                time.sleep(0.01)
            # The root test driver must itself be refused. Clients use the real numeric UID.
            with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as peer:
                peer.settimeout(2)
                peer.connect(str(endpoint))
                assert not peer.recv(16)

            def connect():
                # Establish credentials at connect time, then restore only the trusted test driver.
                peer = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                peer.settimeout(5)
                os.setegid(10001)
                os.seteuid(10001)
                try:
                    peer.connect(str(endpoint))
                finally:
                    os.seteuid(0)
                    os.setegid(0)
                return peer

            with connect() as a, connect() as b:
                for peer in (a, b):
                    peer.send(header("recognize", "--session", "cpu-cpu-cpu"))
                uid_a = int(a.recv(32)[1:])
                uid_b = int(b.recv(32)[1:])
                assert uid_a != uid_b
                a.send(b"Dhello\n")
                assert a.recv(32) == b"Dhello\n"
                a.send(b"E")
                assert a.recv(32) == b"X\x00"
                b.close()
            with connect() as peer:
                peer.send(header(*broker._PROBE.split()))
                peer.send(b"Dabc")
                peer.send(b"E")
                assert peer.recv(64) == b"Dseekable\n" and peer.recv(64) == b"X\x00"
            deadline = time.monotonic() + 3
            while any((jail / "work").iterdir()):
                assert time.monotonic() < deadline
                time.sleep(0.01)
        finally:
            server.terminate()
            assert server.wait(10) == 0
        assert not endpoint.exists()


def test_cpulist_parsing_and_slot_pinning(monkeypatch):
    assert ascend_engine._parse_cpulist("96-99, 104, 108-109") == {96, 97, 98, 99, 104, 108, 109}
    assert ascend_engine._parse_cpulist("") == set()
    pinned: list[set[int]] = []
    monkeypatch.setattr(ascend_engine, "_dcmi_local_cpus", lambda: set(range(96, 120)))
    monkeypatch.setattr(ascend_engine.os, "sched_getaffinity", lambda _: set(range(0, 192)))
    monkeypatch.setattr(ascend_engine.os, "sched_setaffinity", lambda _, cpus: pinned.append(cpus))
    for slot in range(6):
        monkeypatch.setenv("EAR_WORKER_SLOT", str(slot))
        ascend_engine._pin_npu_worker_cpus(4)
    assert pinned == [set(range(96 + 4 * i, 96 + 4 * (i + 1))) for i in range(6)]
    assert len(set().union(*pinned)) == 24


def test_decoder_slot_gate_bounds_concurrency():
    gate = os.memfd_create("test-gate", os.MFD_CLOEXEC)
    try:
        os.ftruncate(gate, broker.MAX_DECODERS)
        holders: list[subprocess.Popen[bytes]] = []
        code = (
            "import fcntl,os,sys,time;"
            "fd=int(sys.argv[1]);idx=int(sys.argv[2]);"
            "fcntl.lockf(fd,fcntl.LOCK_EX|fcntl.LOCK_NB,1,idx,os.SEEK_SET);"
            "sys.stdout.write('ok\\n');sys.stdout.flush();time.sleep(5)"
        )
        for idx in range(broker.MAX_DECODERS):
            proc = subprocess.Popen(
                [sys.executable, "-IBS", "-c", code, str(gate), str(idx)],
                stdout=subprocess.PIPE,
                pass_fds=(gate,),
            )
            assert proc.stdout is not None and proc.stdout.readline() == b"ok\n"
            holders.append(proc)
        try:
            with pytest.raises(TimeoutError):
                broker._acquire_decoder_slot(gate, time.monotonic() + 0.08)
            holders[0].kill()
            holders[0].wait(2)
            slot = broker._acquire_decoder_slot(gate, time.monotonic() + 1.0)
            assert slot == 0
            broker._release_decoder_slot(gate, slot)
        finally:
            for proc in holders:
                proc.kill()
                proc.wait(2)
    finally:
        os.close(gate)


_FAKE_POOL_WORKER = r"""
import os, socket, sys, time
role = sys.argv[1]
if role == "cpu":
    while os.read(0, 4096):
        pass
    sys.exit(0)
ctrl = socket.socket(fileno=0)
cpu_peer = os.dup(1)
while True:
    hdr, fds, _, _ = socket.recv_fds(ctrl, 2048, 2)
    if not hdr:
        break
    argv = hdr.decode("ascii").split("\0")
    r_fd, w_fd = fds
    payload = b""
    while chunk := os.read(r_fd, 4096):
        payload += chunk
    os.close(r_fd)
    if argv[1] != "--check":
        if payload == b"slow":
            time.sleep(0.35)
        elif payload == b"hang":
            time.sleep(5.0)
        os.write(w_fd, f"{os.getpid()}:{argv[2]}:{payload.decode()}".encode())
    os.close(w_fd)
    ctrl.sendall(b"\x00")
os.close(cpu_peer)
"""


def _fake_pool_execute(jail, scratch, uid, argv, source, output, parent, **_kwargs):
    os.dup2(source, 0)
    os.dup2(output, 1)
    os.closerange(3, 1 << 16)
    role = "ascend" if argv == ("ascend",) else "cpu"
    os.execv(sys.executable, [sys.executable, "-IBS", "-c", _FAKE_POOL_WORKER, role])


def test_dispatch_multiplexes_npu_and_ambient_pools_and_isolates_disconnects(tmp_path, monkeypatch):
    import threading

    monkeypatch.setattr(broker, "execute", _fake_pool_execute)
    monkeypatch.setattr(os, "chown", lambda *args: None)
    monkeypatch.setattr(broker, "NPU_WORKERS", 2)
    monkeypatch.setattr(broker, "AMBIENT_WORKERS", 2)
    monkeypatch.setattr(broker, "RESERVED_SLOTS", 4)
    (tmp_path / "work").mkdir()
    queue_client, queue_server = socket.socketpair(type=socket.SOCK_SEQPACKET)
    manager_pid = os.fork()
    if not manager_pid:
        try:
            queue_client.close()
            broker.dispatch(queue_server, tmp_path)
        finally:
            os._exit(0)
    queue_server.close()
    send_lock = threading.Lock()

    def submit(hdr: bytes, data: bytes, *, drop_early: bool = False) -> str:
        r_in, w_in = os.pipe()
        r_out, w_out = os.pipe()
        status, notify = socket.socketpair(type=socket.SOCK_SEQPACKET)
        with status:
            with notify, send_lock:
                socket.send_fds(queue_client, [hdr], [r_in, w_out, notify.fileno()])
            os.close(r_in)
            os.close(w_out)
            os.write(w_in, data)
            os.close(w_in)
            if drop_early:
                os.close(r_out)
                return ""
            out = b""
            while part := os.read(r_out, 4096):
                out += part
            os.close(r_out)
            status.settimeout(5)
            assert broker.packet(status, 1) == b"\0"
            return out.decode()

    npu_hdr = header(
        "recognize",
        "--ear-placement",
        "npu-cpu-cpu",
        "--ear-stage",
        "speech",
        "--started-at",
        "2026-01-01T00:00:00Z",
        "--ended-at",
        "2026-01-01T00:00:01Z",
    )
    amb_hdr = header(
        "recognize",
        "--ear-placement",
        "cpu-cpu-cpu",
        "--ear-stage",
        "ambient",
        "--started-at",
        "2026-01-01T00:00:00Z",
        "--ended-at",
        "2026-01-01T00:00:01Z",
    )
    try:
        # Warm slot 0 first so subsequent timing measures steady-state pool concurrency.
        assert submit(npu_hdr, b"w1").endswith(":npu-cpu-cpu:w1")
        results: list[str] = []
        t0 = time.monotonic()
        threads = [
            threading.Thread(target=lambda i=i: results.append(submit(npu_hdr, b"slow")))
            for i in range(2)
        ]
        for t in threads:
            t.start()
        time.sleep(0.05)
        # Ambient runs on its own pool without waiting for the two 0.35s NPU tasks!
        t_amb = time.monotonic()
        amb_out = submit(amb_hdr, b"fast_amb")
        amb_elapsed = time.monotonic() - t_amb
        for t in threads:
            t.join(5)
        npu_elapsed = time.monotonic() - t0
        assert amb_out.endswith(":cpu-cpu-cpu:fast_amb")
        assert amb_elapsed < 0.25
        assert len(results) == 2 and len({r.split(":")[0] for r in results}) == 2
        assert npu_elapsed < 0.65

        # Active disconnect retires only the hung slot; sibling slot and respawn continue working.
        submit(npu_hdr, b"hang", drop_early=True)
        assert submit(npu_hdr, b"survivor").endswith(":npu-cpu-cpu:survivor")
        assert submit(npu_hdr, b"recovered").endswith(":npu-cpu-cpu:recovered")
    finally:
        queue_client.close()
        _, wait_status = os.waitpid(manager_pid, 0)
    assert os.waitstatus_to_exitcode(wait_status) == 0
    assert not any((tmp_path / "work").iterdir())
