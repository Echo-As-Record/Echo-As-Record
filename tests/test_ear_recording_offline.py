from __future__ import annotations

import ctypes
import hashlib
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import wave
from collections.abc import Iterator
from contextlib import closing, suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from ear_adapter.convert import FileRef
from ear_adapter.native_channels import CaptureInput
from ear_adapter.recognition_decode import FFmpegDecoder, RecognitionDecodeError
from ear_adapter.recognition_long import ChunkedRecognitionProvider
from ear_adapter.recognition_process import RecognitionProcess

TOOLS = Path(__file__).resolve().parents[1] / "tools"
SCRIPT = TOOLS / "ear_recording_offline.py"
CUDA = TOOLS / "ear_recording_offline_cuda.py"
if TYPE_CHECKING:
    import ear_recording_offline as offline
else:
    spec = importlib.util.spec_from_file_location("ear_recording_offline", SCRIPT)
    assert spec and spec.loader
    offline = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = offline
    spec.loader.exec_module(offline)

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or os.uname().machine != "x86_64", reason="Linux/x86-64 runtime"
)
START = datetime(2026, 11, 28, tzinfo=UTC)
FORWARD = r"""
import errno, fcntl, os, socket, sys
assert os.lseek(0, 0, os.SEEK_END) > 0
os.lseek(0, 0, os.SEEK_SET)
assert fcntl.fcntl(0, getattr(fcntl, "F_GET_SEALS", 1034)) == 15
assert set(os.listdir('/proc/self/fd')) == {'0', '1', '2', '3'}
assert set(os.environ) <= {'TMPDIR', 'LC_CTYPE'}
assert os.environ['TMPDIR'] == os.getcwd()
unix = socket.socket(socket.AF_UNIX)
for fn in (lambda: os.unlink(sys.argv[1]), lambda: unix.connect(sys.argv[1])):
    try:
        fn()
    except PermissionError as e:
        assert e.errno in (errno.EPERM, errno.EACCES)
    else:
        sys.exit(13)
with open('scratch', 'w') as f:
    print('temporary', file=f)
sys.stdout.buffer.write(sys.stdin.buffer.read())
"""
CHILD = """
import os, signal, sys, time
mode=sys.stdin.buffer.read().decode()
if mode == 'ok':
    os.write(1, b'ok')
    sys.exit(0)
if mode == 'partial':
    os.write(1, b'private partial response')
    sys.exit(3)
if mode == 'suicide':
    os.write(1, b'private partial response')
    os.kill(os.getpid(), signal.SIGKILL)
if mode == 'stderr':
    os.write(2, b's' * 65537)
if mode == 'stdout':
    os.write(1, b'p' * 513)
if mode == 'timed':
    time.sleep(15)
if mode.startswith('descendant'):
    child=os.fork()
    if child == 0:
        os.setsid()
        os.write(1, b'private descendant output')
        time.sleep(15)
    with open('pids', 'w') as f:
        print(os.getpid(), child, file=f)
    if mode == 'descendant_leader_exits':
        wait = time.monotonic() + 0.1
        while time.monotonic() < wait:
            time.sleep(0.01)
        sys.exit(0)
    time.sleep(15)
"""


def _eventually(check, *, timeout=5):
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def _connect(path):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(7)
    try:
        sock.connect(str(path))
    except OSError:
        sock.close()
        raise
    return sock


def _frame(op, data):
    return offline.FRAME.pack(offline.MAGIC, op, len(data)) + data


def _reply(sock):
    result = bytearray()
    while data := sock.recv(65536):
        result.extend(data)
    return result


def _rpc(path, op, data):
    with _connect(path) as sock:
        sock.sendall(_frame(op, data))
        return _reply(sock)


@pytest.fixture
def lane(tmp_path, monkeypatch) -> Iterator:
    try:
        ctypes.CDLL("libseccomp.so.2")
    except OSError:
        pytest.skip("offline child execution needs libseccomp")
    if ctypes.CDLL(None).syscall(444, None, 0, 1) < 6:
        pytest.skip("offline child execution needs Landlock ABI 6")
    monkeypatch.setenv("EAR_STORAGE_TOKEN", "should-never-reach-audio")
    started: list[subprocess.Popen[bytes]] = []

    def launch(name: str, table: dict[int, offline.Operation], *, peer_uid: int | None = None):
        base = tmp_path / name
        base.mkdir(mode=0o700)
        transport = base / "socket"
        transport.mkdir(mode=0o700)
        if peer_uid is not None:
            transport.chmod(0o711)
        path = transport / "execution.sock"
        scratch = base / "tmp"
        scratch.mkdir(mode=0o700)
        code = (
            "import sys; from pathlib import Path; "
            f"sys.path.insert(0, {str(TOOLS)!r}); "
            "from ear_recording_offline import serve, Operation; "
            f"serve(Path({str(path)!r}), {table!r}, Path({str(scratch)!r}), peer_uid={peer_uid!r})"
        )
        process = subprocess.Popen((sys.executable, "-I", "-B", "-c", code), stderr=subprocess.PIPE)
        started.append(process)
        _eventually(lambda: path.is_socket() or process.poll() is not None)
        assert path.is_socket()
        return path, scratch

    yield launch
    for process in started:
        process.terminate()
        try:
            _, err = process.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=3)
            raise
        assert process.returncode == 0, err


def _test_rule(source=CHILD, *args, seconds: float = 3, output_cap=512):
    return offline.Operation(
        (sys.executable, "-I", "-B", "-c", source, *args), 4096, output_cap, seconds
    )


def _shims(base, decode, recognize, *, server_uid: int | None = None):
    directory = base / "shim"
    directory.mkdir(mode=0o700)
    pin = () if server_uid is None else ("--server-uid", str(server_uid))
    subprocess.run(
        (
            sys.executable,
            str(SCRIPT),
            "install-shims",
            str(directory),
            str(decode),
            str(recognize),
            *pin,
        ),
        check=True,
        timeout=3,
    )
    return directory


def _capture(raw: bytes, media_type: str) -> CaptureInput:
    return CaptureInput(
        device_id="device",
        capture_id="capture",
        record_id="record",
        group_id="group",
        started_at=START,
        ended_at=START + timedelta(seconds=2),
        media_type=media_type,
        file_ref=FileRef(
            "synthetic.m4a" if media_type == "audio/mp4" else "synthetic.wav",
            hashlib.sha256(raw).hexdigest(),
            len(raw),
        ),
    )


def _wav():
    out = io.BytesIO()
    with wave.open(out, "wb") as writer:
        writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        writer.writeframes(b"\0\0" * 32000)
    return out.getvalue()


def test_protocol_shape_matches_existing_decoder():
    decoder = FFmpegDecoder("/ffmpeg", "/ffprobe")
    assert decoder._probe_command()[1:] == offline.PROBE_ARGS
    for codec in ("aac", "alac"):
        assert offline.pcm_args(codec) == decoder._pcm_command(codec)[1:]


def test_seekable_bytes_only_and_sandbox_transport_not_mutable(tmp_path, lane):
    guessed_socket = tmp_path / "decode/socket/execution.sock"
    path, scratch = lane("decode", {offline.PROBE: _test_rule(FORWARD, str(guessed_socket))})
    shim = _shims(tmp_path, path, tmp_path / "not-used.sock")
    data = b"some bytes: no subprocess path or credentials"
    with os.fdopen(os.memfd_create("client-memfd"), "w+b") as handle:
        handle.write(data)
        handle.seek(0)
        result = subprocess.run(
            (str(shim / "ffprobe"), *offline.PROBE_ARGS),
            stdin=handle,
            capture_output=True,
            timeout=3,
        )
        assert handle.tell() == 0
    assert (result.returncode, result.stdout, result.stderr) == (0, data, b"")
    assert path.is_socket() and not list(scratch.iterdir())
    result = subprocess.run(
        (str(shim / "ffprobe"), "-i", "/etc/passwd"), capture_output=True, timeout=3
    )
    assert (result.returncode, result.stdout) == (1, b"")


@pytest.mark.parametrize(
    "bad",
    [
        b"XXX!\x01\0\0\0\x01bad",
        _frame(99, b"bad"),
        offline.FRAME.pack(offline.MAGIC, offline.PROBE, 0),
        offline.FRAME.pack(offline.MAGIC, offline.PROBE, 4097),
        _frame(offline.PROBE, b"ok") + b"trailing data",
    ],
)
def test_malformed_request_does_not_break_lane(lane, bad):
    path, scratch = lane("decode", {offline.PROBE: _test_rule()})
    with _connect(path) as sock:
        sock.sendall(bad)
        # Kernel rejects unread excess data when the server closes.
        with suppress(ConnectionResetError):
            assert _reply(sock) in (b"", _frame(offline.FAILED, b""))
    assert _rpc(path, offline.PROBE, b"ok") == _frame(offline.OK, b"ok")
    assert not list(scratch.iterdir())


@pytest.mark.parametrize("mode", [b"suicide", b"stdout", b"stderr", b"timed"])
def test_nonzero_caps_and_hard_deadline_do_not_return_bytes(lane, mode):
    path, scratch = lane("decode", {offline.PROBE: _test_rule(seconds=1.5)})
    start = time.monotonic()
    assert _rpc(path, offline.PROBE, mode) == _frame(offline.FAILED, b"")
    elapsed = time.monotonic() - start
    assert elapsed < 4
    if mode == b"timed":
        assert elapsed >= 1.25
    assert not list(scratch.iterdir())
    assert _rpc(path, offline.PROBE, b"ok") == _frame(offline.OK, b"ok")


def _pids(scratch):
    for path in scratch.glob("*/pids"):
        try:
            ids = tuple(int(v) for v in path.read_text().split())
        except FileNotFoundError:
            continue
        if len(ids) == 2:
            return ids
    return ()


@pytest.mark.parametrize("mode", ["client_disconnect", "leader_exits", "trusted_worker_death"])
def test_orphan_cleanup(tmp_path, lane, mode):
    path, scratch = lane("decode", {offline.PROBE: _test_rule(seconds=9)})
    if mode == "trusted_worker_death":
        shim = _shims(tmp_path, path, tmp_path / "unused.sock")
        # The parent dies without killing its shim (separate session, as in FFmpegDecoder).
        parent_code = """
import os, subprocess, sys, time
with os.fdopen(os.memfd_create('client'), 'w+b') as src:
    src.write(b'descendant_alive')
    src.seek(0)
    subprocess.Popen(sys.argv[1:], stdin=src, stdout=subprocess.PIPE, start_new_session=True)
    time.sleep(15)
"""
        parent = subprocess.Popen(
            (sys.executable, "-c", parent_code, str(shim / "ffprobe"), *offline.PROBE_ARGS),
            stderr=subprocess.PIPE,
        )
        try:
            _eventually(lambda: _pids(scratch))
            ids = _pids(scratch)
        finally:
            parent.kill()
            assert parent.stderr is not None
            parent.stderr.close()
            parent.wait(timeout=2)
    else:
        with _connect(path) as sock:
            sock.sendall(
                _frame(
                    offline.PROBE,
                    b"descendant_" + (b"leader_exits" if mode == "leader_exits" else b"alive"),
                )
            )
            _eventually(lambda: _pids(scratch))
            ids = _pids(scratch)
            if mode == "leader_exits":
                assert _reply(sock) == _frame(offline.FAILED, b"")
    assert len(ids) == 2
    _eventually(lambda: all(not Path(f"/proc/{pid}").exists() for pid in ids), timeout=2)
    _eventually(lambda: not list(scratch.iterdir()))
    assert _rpc(path, offline.PROBE, b"ok") == _frame(offline.OK, b"ok")


_DEVICE_CONFIG = b'{"moss_device":"cuda","ecapa_device":"cpu","panns_device":"cpu"}'


@pytest.fixture
def device_file(tmp_path: Path) -> Path:
    directory = tmp_path / "approved"
    directory.mkdir(mode=0o700)
    path = directory / "devices.json"
    path.write_bytes(_DEVICE_CONFIG)
    path.chmod(0o600)
    return path


def test_operator_render_is_a_snapshot_not_a_runtime_or_api_ack(device_file, monkeypatch, capsys):
    stock = offline.operations("recognize", "synthetic")
    monkeypatch.setattr(
        offline, "_container_policy", lambda *_a, **_kw: pytest.fail("not a server")
    )
    monkeypatch.setattr(offline, "serve", lambda *_a, **_kw: pytest.fail("not a server"))
    assert offline.main(["render-recognize", str(device_file), "--model-profile", "synthetic"]) == 0
    result = capsys.readouterr()
    assert not result.err
    snapshot = json.loads(result.out)
    assert snapshot == {
        "devices": json.loads(_DEVICE_CONFIG),
        "server_argv": [
            "recognize",
            "--model-profile",
            "synthetic",
            "--model-devices",
            "cuda",
            "cpu",
            "cpu",
        ],
    }

    # The container receives the frozen values, never a config path or file mount.
    device_file.unlink()
    checked = []
    monkeypatch.setattr(offline, "_container_policy", lambda lane, **_kw: checked.append(lane))

    def fake_serve(path, table, scratch, *, peer_uid):
        assert checked == ["recognize"]
        assert (path, table, scratch, peer_uid) == (offline.SOCKET, stock, offline.SCRATCH, None)
        assert table[offline.RECOGNIZE].argv[3:8] == (
            str(CUDA),
            "--offline-isolated",
            "--device",
            "cuda",
            "--model-profile",
        )

    monkeypatch.setattr(offline, "serve", fake_serve)
    assert offline.main(["server", *snapshot["server_argv"]]) == 0


def test_task_placement_selects_fixed_server_worker_before_inference(monkeypatch):
    seen = []
    monkeypatch.setattr(offline, "_container_policy", lambda *_a, **_kw: None)
    monkeypatch.setattr(offline, "serve", lambda _path, table, *_a, **_kw: seen.append(table))
    assert (
        offline.main(["server", "recognize", "--model-profile", "synthetic", "--task-placements"])
        == 0
    )
    table = seen.pop()
    for placement, opcode in offline.TASK_PROFILES.items():
        argv = table[opcode].argv
        assert argv[argv.index("--device") + 1] == placement.split("-")[0]
        assert argv[3] == str(CUDA)
    assert table[offline.TASK_PROFILES["cuda-cpu-cpu"]] == table[offline.RECOGNIZE]
    assert offline.main(["server", "decode", "--task-placements"]) == offline.FAILED
    assert not seen


@pytest.mark.parametrize("devices", list(product(("cpu", "cuda"), repeat=3)))
def test_device_tuples_approved_as_a_whole(device_file, devices, monkeypatch, capsys):
    keys = ("moss_device", "ecapa_device", "panns_device")
    device_file.write_text(json.dumps(dict(zip(keys, devices, strict=True))))
    monkeypatch.setattr(
        offline, "_container_policy", lambda *_a, **_kw: pytest.fail("must not run")
    )
    if devices == ("cuda", "cpu", "cpu"):
        assert offline.operations("recognize", "synthetic", devices) == offline.operations(
            "recognize", "synthetic"
        )
        return
    for argv in (
        ["render-recognize", str(device_file), "--model-profile", "synthetic"],
        ["server", "recognize", "--model-profile", "synthetic", "--model-devices", *devices],
    ):
        assert offline.main(argv) == offline.FAILED
        result = capsys.readouterr()
        assert not result.out
        assert result.err == "offline recognition devices unavailable: needs validation\n"


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\xff",
        b'["cuda","cpu","cpu"]',
        b'{"moss_device":"cuda"}',
        _DEVICE_CONFIG.replace(b'"cuda"', b'"CUDA"'),
        _DEVICE_CONFIG.replace(b'"cuda"', b"0"),
        _DEVICE_CONFIG[:-1] + b',"moss_device":"cuda"}',
        _DEVICE_CONFIG[:-1] + b',"enabled":true}',
        _DEVICE_CONFIG + b" " * 512,
    ],
)
def test_invalid_device_config_never_renders(device_file, data, capsys):
    device_file.write_bytes(data)
    assert offline.main(["render-recognize", str(device_file), "--model-profile", "synthetic"]) == 1
    result = capsys.readouterr()
    assert not result.out
    assert result.err == "offline audio request rejected\n"


def test_render_rejects_untrusted_device_files(device_file):
    alias = device_file.with_name("alias")
    alias.symlink_to(device_file)
    parent_alias = device_file.parent.with_name("alias")
    parent_alias.symlink_to(device_file.parent, target_is_directory=True)
    fifo = device_file.with_name("pipe")
    os.mkfifo(fifo, 0o600)
    for path in (
        alias,
        parent_alias / device_file.name,
        fifo,
        device_file.name,
        alias / "../devices.json",
    ):
        assert offline.main(["render-recognize", str(path), "--model-profile", "synthetic"]) == 1
    alias.unlink()
    os.link(device_file, alias)
    assert offline.main(["render-recognize", str(device_file), "--model-profile", "synthetic"]) == 1
    alias.unlink()
    device_file.chmod(0o644)
    assert offline.main(["render-recognize", str(device_file), "--model-profile", "synthetic"]) == 1
    device_file.chmod(0o600)
    device_file.parent.chmod(0o755)
    assert offline.main(["render-recognize", str(device_file), "--model-profile", "synthetic"]) == 1


def test_device_arguments_not_accepted_on_decode_or_client_and_no_duplicates(monkeypatch):
    monkeypatch.setattr(
        offline, "_container_policy", lambda *_a, **_kw: pytest.fail("must not run")
    )
    args = ["--model-devices", "cuda", "cpu", "cpu"]
    assert offline.main(["server", "decode", *args]) == 1
    assert offline.main(["server", "recognize", "--model-profile", "synthetic", *args, *args]) == 1
    assert offline.main(["client", "/unused.sock", "recognize", *args]) == 1


@pytest.mark.parametrize("devices", [None, ("cuda", "cpu", "cpu")], ids=["stock", "opt-in"])
def test_wav_round_trip_through_existing_recognition_and_real_silent_worker(
    tmp_path, lane, devices
):
    rule = offline.operations("recognize", "synthetic", devices)[offline.RECOGNIZE]
    assert str(CUDA) in rule.argv
    path, scratch = lane("recognize", {offline.RECOGNIZE: rule})
    shims = _shims(tmp_path, tmp_path / "unused.sock", path)
    raw = _wav()
    capture = _capture(raw, "audio/wav")
    never = "/unused/no-ffmpeg-for-wav"
    provider = ChunkedRecognitionProvider(
        RecognitionProcess((str(shims / "recognize"),)),
        FFmpegDecoder(never, never),
        scratch_dir=str(tmp_path),
    )
    stream = io.BytesIO(raw)
    result = provider.asr(stream, capture)
    assert result.status == "complete" and not result.segments
    stream.seek(0)
    assert provider.ambient(stream, capture) == ()
    assert not list(scratch.iterdir())


def _binaries():
    binaries = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if any(binary is None for binary in binaries):
        pytest.skip("FFmpeg and ffprobe with fd: support required")
    for binary in binaries:
        assert binary
        protocols = subprocess.check_output(
            (binary, "-protocols"), stderr=subprocess.DEVNULL, timeout=4
        )
        if b"fd" not in protocols.split():
            pytest.skip("FFmpeg and ffprobe with fd: support required")
    return binaries


@pytest.mark.parametrize("codec", ["aac", "alac"])
def test_real_m4a_round_trip_with_existing_decoder(tmp_path, lane, codec):
    ffmpeg, ffprobe = _binaries()
    table = offline.operations("decode", None)
    for op, rule in table.items():
        table[op] = replace(
            rule, argv=(str(ffprobe if op == offline.PROBE else ffmpeg), *rule.argv[1:])
        )
    path, scratch = lane("decode", table)
    shims = _shims(tmp_path, path, tmp_path / "unused.sock")
    m4a = tmp_path / "synthetic.m4a"
    subprocess.run(
        (
            str(ffmpeg),
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=16000:duration=2",
            "-c:a",
            codec,
            "-movflags",
            "+faststart",
            str(m4a),
        ),
        timeout=10,
        check=True,
    )
    raw = m4a.read_bytes()
    decoder = FFmpegDecoder(str(shims / "ffmpeg"), str(shims / "ffprobe"))
    cap = _capture(raw, "audio/mp4")
    decoded = decoder.decode(io.BytesIO(raw), cap)
    with wave.open(io.BytesIO(decoded)) as decoded_wav:
        assert decoded_wav.getparams()[:4] == (1, 2, 16000, 32000)
        assert any(decoded_wav.readframes(32000))
    with io.BytesIO(raw) as orig, io.BytesIO() as pcm:
        assert decoder._long_pcm(
            orig,
            pcm,
            media_type="audio/mp4",
            size=len(raw),
            span=None,
            deadline=time.monotonic() + 10,
            scratch_dir=str(tmp_path),
        ) == (32000, codec)
        assert pcm.getvalue() == decoded[44:]
    with pytest.raises(RecognitionDecodeError):
        decoder.decode(io.BytesIO(raw[:-1]), cap)
    assert not list(scratch.iterdir())


@pytest.mark.parametrize(
    "op, expected", [(offline.PROBE, offline.FAILED), (offline.RECOGNIZE, offline.PARTIAL)]
)
def test_partial_exit_never_returns_model_or_decoder_bytes(lane, op, expected):
    source = "import os; os.write(1, b'do not publish'); raise SystemExit(3)"
    path, scratch = lane("partial", {op: _test_rule(source)})
    # WAV bodies are >=44 bytes; the fake does not import a model or need real samples.
    data = b"a" * 44
    with _connect(path) as sock:
        header = offline.FRAME.pack(offline.MAGIC, op, len(data))
        timestamps = b"2026-11-28T00:00:00.000000Z2026-11-28T00:00:02.000000Z"
        sock.sendall(header + (timestamps if op == offline.RECOGNIZE else b"") + data)
        assert _reply(sock) == _frame(expected, b"")
    assert not list(scratch.iterdir())


def test_timestamp_rejection_then_reuse(lane):
    path, scratch = lane("recognize", {offline.RECOGNIZE: _test_rule("print('not run')")})
    header = offline.FRAME.pack(offline.MAGIC, offline.RECOGNIZE, 44)
    with _connect(path) as sock:
        sock.sendall(header + b"/" * offline.TIME_BYTES + b"x" * 44)
        with suppress(ConnectionResetError):
            assert _reply(sock) == _frame(offline.FAILED, b"")
    with _connect(path) as sock:
        sock.sendall(header + b"2026-11-28T00:00:00.000000Z2026-11-28T00:00:02.000000Z" + b"x" * 44)
        assert _reply(sock) == _frame(offline.OK, b"not run\n")
    assert not list(scratch.iterdir())


def test_mount_policy_rejects_unexpected_mounts_and_writable_assets():
    def mount(path, flags="ro", fstype="bind"):
        return f"1 1 0:0 / {path} {flags} - {fstype} none rw\n"

    transport = mount("/run/ear-offline", "rw") + mount("/tmp", "rw,nosuid,nodev,noexec", "tmpfs")
    offline._mount_policy(transport, "decode")
    with pytest.raises(offline.Rejected):
        offline._mount_policy(transport + mount("/run/secrets"), "decode")
    with pytest.raises(offline.Rejected):
        offline._mount_policy(transport.replace("nodev,", ""), "decode")
    gpu = "".join(mount(path, "rw") for path in offline._GPU)
    assets = "".join(mount(path) for path in offline._RO_MODELS)
    offline._mount_policy(transport + gpu + assets, "recognize")
    with pytest.raises(offline.Rejected):
        offline._mount_policy(
            transport + gpu + assets.replace(" /source ro ", " /source rw "), "recognize"
        )


def test_listener_does_not_replace_live_socket_or_regular_file(tmp_path):
    path = tmp_path / "execution.sock"
    tmp_path.chmod(0o700)
    path.write_text("keep")
    with pytest.raises(offline.Rejected), offline._listener(path):
        pytest.fail("must not bind over a regular file")
    assert path.read_text() == "keep"
    path.unlink()
    with offline._listener(path):
        with pytest.raises(BlockingIOError), offline._listener(path):
            pytest.fail("must not replace a live lane")
        assert path.is_socket()
    assert not path.exists()


def test_peer_check_uses_kernel_credentials():
    first, second = socket.socketpair()
    with closing(first), closing(second):
        offline._peer(first, None)
        offline._peer(first, os.geteuid())
        with pytest.raises(offline.Rejected):
            offline._peer(first, os.geteuid() + 1)


def test_split_listener_requires_exact_parent_and_lock_modes(tmp_path):
    path = tmp_path / "execution.sock"
    for mode in (0o700, 0o755, 0o733, 0o1711):
        tmp_path.chmod(mode)
        with pytest.raises(offline.Rejected), offline._listener(path, split_uid=True):
            pytest.fail("invalid split-UID transport directory accepted")
    tmp_path.chmod(0o711)
    with pytest.raises(offline.Rejected), offline._listener(path):
        pytest.fail("split permissions without opt-in")
    lock = path.with_suffix(".lock")
    lock.touch()
    lock.chmod(0o644)
    with pytest.raises(offline.Rejected), offline._listener(path, split_uid=True):
        pytest.fail("lock must be owner only")
    lock.chmod(0o600)
    with offline._listener(path, split_uid=True):
        assert path.stat().st_mode & 0o777 == 0o622
        assert lock.stat().st_mode & 0o777 == 0o600
    assert not path.exists()


def test_split_mount_policy_rejects_unsafe_writable_transport():
    prefix = "2 1 0:1 /private/decode /run/ear-offline rw,nosuid,nodev"
    suffix = " - tmpfs tmpfs rw\n"
    scratch = "3 1 0:2 / /tmp rw,nosuid,nodev,noexec - tmpfs tmpfs rw\n"
    valid = prefix + suffix
    offline._mount_policy(valid + scratch, "decode", split_uid=True)
    for bad in (
        valid.replace("/private/decode", "/"),
        valid.replace("rw,nosuid,nodev", "ro,nosuid,nodev"),
        valid.replace(",nodev", ""),
        valid.replace("tmpfs tmpfs", "fuse.fusefs fake"),
        prefix + " shared:17" + suffix,
        prefix + " master:17" + suffix,
        valid + valid,
        valid + valid.replace("/run/ear-offline ", "/run/ear-offline/execution.sock "),
    ):
        with pytest.raises(offline.Rejected):
            offline._mount_policy(bad + scratch, "decode", split_uid=True)


def test_split_server_drops_wrong_uid_without_waiting_for_a_header(lane):
    if os.geteuid() == 10001:
        pytest.skip("runner has the allowed split client UID")
    path, scratch = lane("peer", {offline.PROBE: _test_rule()}, peer_uid=10001)
    assert path.stat().st_mode & 0o777 == 0o622
    for _ in range(2):
        with _connect(path) as sock:
            # Never send so a server reading the header would wait three seconds.
            sock.settimeout(1)
            assert sock.recv(1) == b""
    assert not list(scratch.iterdir())


def test_client_does_not_send_to_wrong_server(tmp_path):
    path = tmp_path / "execution.sock"
    shims = _shims(tmp_path, path, tmp_path / "unused.sock", server_uid=0)
    assert "client --server-uid 0" in (shims / "ffprobe").read_text()
    assert "client --server-uid 0" in (shims / "ffmpeg").read_text()
    assert "client --server-uid 0" in (shims / "recognize").read_text()

    if os.geteuid() == 0:
        pytest.skip("root runner cannot model a wrong server UID without changing identity")
    with (
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
        os.fdopen(os.memfd_create("client-memfd"), "w+b") as src,
    ):
        listener.bind(str(path))
        listener.listen(1)
        listener.settimeout(2)
        src.write(b"no request bytes may be sent")
        src.seek(0)
        proc = subprocess.run(
            (str(shims / "ffprobe"), *offline.PROBE_ARGS),
            stdin=src,
            capture_output=True,
            timeout=3,
        )
        assert proc.returncode == offline.FAILED and not proc.stdout
        conn, _ = listener.accept()
        with conn:
            conn.settimeout(1)
            assert conn.recv(1) == b""


def test_peer_flags_have_no_wildcard_or_uid_list(tmp_path):
    assert offline.main(["client", "--server-uid", "10001", "/unused.sock", "ffprobe"]) == 1
    for value in ("0", "65534", "10001,10002", "-1"):
        with pytest.raises(SystemExit, match="2"):
            offline.main(["server", "decode", "--peer-uid", value])
    with pytest.raises(SystemExit, match="2"):
        offline.main(
            [
                "install-shims",
                str(tmp_path),
                "/d.sock",
                "/r.sock",
                "--server-uid",
                "1",
            ]
        )
