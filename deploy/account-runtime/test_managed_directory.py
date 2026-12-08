"""Subprocess compatibility with the real owner-private account store."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic
from unittest.mock import Mock

import pytest
from ear_api.account_directory import AccountDirectory
from ear_api.upstream import GatewayError

_DEPLOY = Path(__file__).resolve().parent
sys.path.insert(0, str(_DEPLOY))
try:
    import managed_directory_client as client_module
    import provision_local
    from managed_directory_client import Lifecycle, ManagedDirectoryClient
    from managed_directory_worker import REPLY_LIMIT, REQUEST_LIMIT, frame
finally:
    sys.path.pop(0)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux private directory helper")


def _helper(path):
    return (sys.executable, "-I", "-B", str(_DEPLOY / "managed_directory_worker.py"), str(path))


def _raw(argv, data):
    result = subprocess.run(argv, input=data, capture_output=True, env={}, cwd="/", timeout=8)
    assert result.returncode == 0 and result.stderr == b""
    return result.stdout


@pytest.fixture
def fixture_store(tmp_path):
    root = tmp_path / "registry"
    root.mkdir(mode=0o700)
    path = root / "accounts.json"
    store = AccountDirectory(path)
    admin = store.bootstrap(subject="admin").credential
    return path, store, admin, ManagedDirectoryClient(_helper(path))


def _pending(store, admin, subject):
    bearer = store.create(admin, subject=subject).credential
    assert store.request_initialization(bearer) == "pending"
    return bearer


def _error(exc, status, code):
    assert (exc.value.status, exc.value.code, str(exc.value)) == (status, code, code)
    assert exc.value.__context__ is None


def test_round_trip_projects_only_lifecycle_and_updates_api_store(fixture_store):
    path, store, admin, client = fixture_store
    member = _pending(store, admin, "member")
    stopped = _pending(store, admin, "stopped")
    blocked = _pending(store, admin, "blocked")
    store.disable(admin, subject="stopped", expected_revision=1)
    store.create(admin, subject="removed")
    store.remove(admin, subject="removed", expected_revision=1)
    assert client.snapshot() == (
        Lifecycle("admin", "active", "uninitialized"),
        Lifecycle("member", "active", "pending"),
        Lifecycle("stopped", "disabled", "pending"),
        Lifecycle("blocked", "active", "pending"),
        Lifecycle("removed", "removed", "uninitialized"),
    )
    assert _raw(_helper(path), frame({"v": 1, "op": "snapshot"})) == (
        b'{"v":1,"op":"snapshot","result":[["admin","active","uninitialized"],'
        b'["member","active","pending"],["stopped","disabled","pending"],'
        b'["blocked","active","pending"],["removed","removed","uninitialized"]]}\n'
    )
    assert client.pending_initializations() == ("member", "blocked")
    assert client.runtime_status("member") == ("active", "pending")
    with pytest.raises(GatewayError) as exc:
        client.runtime_status("absent")
    _error(exc, 404, "account_not_found")
    assert not client.finish_initialization("absent", ready=True)
    assert not client.finish_initialization("stopped", ready=True)
    assert not client.finish_initialization("admin", ready=True)
    assert not client.finish_initialization("removed", ready=True)
    assert client.finish_initialization("member", ready=True)
    assert not client.finish_initialization("member", ready=False)
    assert client.finish_initialization("blocked", ready=False)
    assert not client.finish_initialization("blocked", ready=True)
    assert store.initialization(member) == "ready"
    assert store.initialization(blocked) == "blocked"
    assert store.authenticate(admin).revision == store.authenticate(member).revision == 1
    with pytest.raises(GatewayError):
        store.authenticate(stopped)
    assert client.pending_initializations() == ()
    assert (path.stat().st_mode & 0o7777) == 0o600
    assert path.stat().st_uid == os.geteuid()


@pytest.mark.parametrize(
    "failure",
    [
        "directory-mode",
        "file-mode",
        "marker-mode",
        "missing-marker",
        "missing-file",
        "invalid-marker",
        "corrupt",
        "symlink",
        "hard-link",
        "fifo",
        "directory-symlink",
    ],
)
def test_private_store_failures_do_not_create_or_repair(fixture_store, failure):
    path, store, admin, _ = fixture_store
    _pending(store, admin, "member")
    marker = path.with_suffix(".json.initialized")
    if failure == "directory-mode":
        path.parent.chmod(0o750)
    elif failure == "file-mode":
        path.chmod(0o640)
    elif failure == "marker-mode":
        marker.chmod(0o640)
    elif failure == "missing-marker":
        marker.unlink()
    elif failure == "missing-file":
        path.unlink()
    elif failure == "invalid-marker":
        marker.write_bytes(b"invalid marker")
    elif failure == "corrupt":
        path.write_bytes(b"corrupt store")
    elif failure == "symlink":
        original = path.rename(path.with_name("original"))
        path.symlink_to(original)
    elif failure == "hard-link":
        os.link(path, path.with_name("alias"))
    elif failure == "fifo":
        path.unlink()
        os.mkfifo(path, 0o600)
    else:
        alias = path.parent.with_name("alias")
        alias.symlink_to(path.parent, target_is_directory=True)
        path = alias / path.name
    before = {p.name: p.lstat() for p in path.parent.iterdir()}
    client = ManagedDirectoryClient(_helper(path))
    with pytest.raises(GatewayError) as exc:
        client.snapshot()
    _error(exc, 503, "account_directory_unavailable")
    with pytest.raises(GatewayError) as exc:
        client.finish_initialization("member", ready=True)
    _error(exc, 503, "account_directory_unavailable")
    after = {p.name: p.lstat() for p in path.parent.iterdir()}
    assert before.keys() == after.keys()
    for name in before:
        assert (before[name].st_ino, before[name].st_mtime_ns) == (
            after[name].st_ino,
            after[name].st_mtime_ns,
        )


def test_multipage_projections_and_mixed_generation_rejection(fixture_store):
    import hashlib

    from ear_api.directory_pages import PAGE_ROWS
    from ear_api.directory_probe import probe_listing

    path, store, admin, client = fixture_store
    # Build a large synthetic legacy-format file. Every digest, logical and
    # physical name is unique. Even the compact pending list exceeds one frame.
    doc = json.loads(path.read_bytes())
    for i in range(1100):
        subject = f"u{i:031}"
        bound = i < 350
        doc["accounts"].append(
            {
                "subject": subject,
                "state": "active",
                "role": "user",
                "initialization": "ready" if bound else "pending",
                "revision": 1,
                "issued": [hashlib.sha256(subject.encode()).hexdigest()],
            }
        )
        if bound:
            doc.setdefault("slots", []).append(
                {
                    "physical": f"earslot_{i:024x}",
                    "phase": "bound",
                    "owner": subject,
                    "bound_proof": "a" * 64,
                }
            )
    path.write_text(json.dumps(doc))
    for op, expected in (
        ("snapshot", store.runtime_snapshot()),
        ("pending_initializations", store.pending_initializations()),
        ("slot_bindings", store.slot_bindings()),
    ):
        first = client._call(op)
        assert len(first["rows"]) == PAGE_ROWS
        assert first["total"] == len(expected)
        if op == "snapshot":
            assert list(client.snapshot()) == expected
            assert json.loads(json.dumps(probe_listing(path, op)["result"])) == first
            cursor = f"{PAGE_ROWS}.{first['digest']}"
            continued = json.loads(json.dumps(probe_listing(path, f"{op}:{cursor}")["result"]))
            assert continued == client._call(op, cursor=cursor)
        else:
            assert getattr(client, op)() == expected
    cursor = f"{PAGE_ROWS}.{client._call('snapshot')['digest']}"
    store.create(admin, subject="later")
    assert probe_listing(path, f"snapshot:{cursor}")["result"] == {"changed": True}
    assert client._call("snapshot", cursor=cursor) == {"changed": True}
    from unittest.mock import patch

    original = client._call

    def raced(op, **args):
        part = original(op, **args)
        if not args:
            store.create(admin, subject="concurrent")
        return part

    with patch.object(client, "_call", raced), pytest.raises(client_module.ProjectionChanged):
        client.snapshot()


def test_api_and_helper_share_real_flock_and_only_one_cas_wins(fixture_store):
    path, store, admin, client = fixture_store
    member = _pending(store, admin, "member")
    with store._file.locked(write=False):
        assert client.runtime_status("member") == ("active", "pending")
        with pytest.raises(GatewayError) as exc:
            client.finish_initialization("member", ready=True)
        _error(exc, 503, "account_directory_unavailable")
    assert store.initialization(member) == "pending"
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(GatewayError) as exc:
            client.runtime_status("member")
        _error(exc, 503, "account_directory_unavailable")
    finally:
        os.close(fd)
    with ThreadPoolExecutor(max_workers=2) as pool:
        ready = pool.submit(client.finish_initialization, "member", ready=True)
        blocked = pool.submit(client.finish_initialization, "member", ready=False)
        assert ready.result() != blocked.result()
    assert store.initialization(member) == ("ready" if ready.result() else "blocked")


def test_rejected_requests_do_not_echo_or_mutate(fixture_store):
    path, store, admin, client = fixture_store
    _pending(store, admin, "member")
    before = path.read_bytes()
    for raw in (
        b'{"v":1,"op":"bootstrap","subject":"member"}\n',
        b'{"v":1,"op":"finish_initialization","subject":"member","ready":true,"token":"fixture"}\n',
        b'{"v":1,"op":"finish_initialization","subject":"member","ready":1}\n',
        b'{"v":1,"op":"finish_initialization","subject":"../member","ready":true}\n',
        b'{"v":1,"v":1,"op":"snapshot"}\n',
        b'{"v":true,"op":"snapshot"}\n',
        b'{"v":2,"op":"snapshot"}\n',
        b'{"v":1,"op":"snapshot"}',
        b'{"v":1,"op":"snapshot"}\n{}\n',
        b"x" * (REQUEST_LIMIT + 1),
    ):
        assert _raw(_helper(path), raw) == b'{"v":1,"error":"invalid"}\n'
    with pytest.raises(GatewayError) as exc:
        client.finish_initialization("member", ready=1)  # type: ignore[arg-type]
    _error(exc, 422, "invalid_input")
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "reply",
    [
        b'{"v":1,"op":"runtime_status","result":["active","pending"]}\n',
        b'{"v":1,"op":"finish_initialization","result":1}\n',
        b'{"v":1,"op":"finish_initialization","result":true,"digest":"fixture"}\n',
        b'{"v":1,"op":"finish_initialization","result":true,"result":false}\n',
        b'{"v":true,"op":"finish_initialization","result":true}\n',
        b'{"v":1,"op":"finish_initialization","result":true}\n{}\n',
        b"x" * (REPLY_LIMIT + 1),
    ],
)
def test_client_rejects_wrong_or_excess_reply(reply):
    cmd = f"import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write({reply!r})"
    client = ManagedDirectoryClient((sys.executable, "-I", "-B", "-c", cmd))
    with pytest.raises(GatewayError) as exc:
        client.finish_initialization("member", ready=True)
    _error(exc, 503, "account_directory_unavailable")


def test_client_requires_exit_success_even_after_valid_reply(monkeypatch):
    valid = b'{"v":1,"op":"finish_initialization","result":true}\n'
    monkeypatch.setattr(client_module, "_TIMEOUT", 0.5)
    for tail in ("sys.exit(1)", "time.sleep(30)"):
        cmd = (
            f"import os, sys, time; sys.stdin.buffer.read(); os.write(1, {valid!r}); "
            f"os.close(1); {tail}"
        )
        client = ManagedDirectoryClient((sys.executable, "-I", "-B", "-c", cmd))
        start = monotonic()
        with pytest.raises(GatewayError) as exc:
            client.finish_initialization("member", ready=True)
        _error(exc, 503, "account_directory_unavailable")
        assert monotonic() - start < 3


def test_lost_ack_is_unknown_until_fresh_readback(fixture_store):
    path, store, admin, client = fixture_store
    _pending(store, admin, "member")
    argv = _helper(path)
    cmd = (
        f"import os; os.dup2(os.open(os.devnull, os.O_WRONLY), 1); os.execv({argv[0]!r}, {argv!r})"
    )
    silent = ManagedDirectoryClient((sys.executable, "-I", "-B", "-c", cmd))
    with pytest.raises(GatewayError) as exc:
        silent.finish_initialization("member", ready=True)
    _error(exc, 503, "account_directory_unavailable")
    assert client.runtime_status("member") == ("active", "ready")


def test_system_docker_argv_is_fixed_and_networkless(tmp_path, monkeypatch):
    socket = tmp_path / "fixture.sock"
    file = tmp_path / "registry" / "accounts.json"
    image = "sha256:" + "a" * 64
    monkeypatch.setenv("DOCKER_HOST", "tcp://example.invalid:2375")
    launch = ManagedDirectoryClient.for_docker(socket=socket, image_id=image, account_file=file)
    argv = launch._argv
    assert argv[:7] == (
        "/usr/bin/docker",
        "--config",
        "/proc/self/fd",
        "--host",
        f"unix://{socket}",
        "run",
        "--rm",
    )
    assert {
        "--network=none",
        "--read-only",
        "--no-healthcheck",
        "--user=10001:10001",
        "--pull=never",
        "--log-driver=none",
        "--cap-drop=ALL",
    } <= set(argv)
    assert argv.count("--mount") == 2
    assert f"type=bind,src={file.parent},dst=/managed-directory,bind-propagation=rprivate" in argv
    assert argv[-5:] == (
        image,
        "-I",
        "-B",
        "/managed_directory_worker.py",
        "/managed-directory/accounts.json",
    )
    for bad_socket, bad_image, bad_file in (
        (Path("relative"), image, file),
        (socket, "ear-api:latest", file),
        (socket, image, tmp_path / "a,readonly=false" / "accounts.json"),
    ):
        with pytest.raises(ValueError):
            ManagedDirectoryClient.for_docker(
                socket=bad_socket, image_id=bad_image, account_file=bad_file
            )


@pytest.fixture
def octopus_target(tmp_path, monkeypatch):
    client, socket = tmp_path / "fixed-docker", tmp_path / "fixed.sock"
    target = provision_local._DockerTarget("octopus-rootless", socket, "0:0", (1,), client, (2,))
    resolve = Mock(return_value=target)
    check = Mock()
    monkeypatch.setattr(provision_local, "_broker_target", resolve)
    monkeypatch.setattr(provision_local, "_check_octopus_target", check)
    return target, resolve, check


def test_octopus_docker_uses_validated_target_and_empty_environment(
    tmp_path, monkeypatch, fixture_store, octopus_target
):
    target, resolve, check = octopus_target
    for name in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG"):
        monkeypatch.setenv(name, "/untrusted")
    path, _, _, _ = fixture_store
    launch = ManagedDirectoryClient.for_docker(
        mode="octopus-rootless", image_id="sha256:" + "a" * 64, account_file=path
    )
    resolve.assert_called_once_with("octopus-rootless")
    assert launch._argv[:7] == (
        str(target.client),
        "--config",
        "/proc/self/fd",
        "--host",
        f"unix://{target.socket}",
        "run",
        "--rm",
    )
    default = ManagedDirectoryClient.for_docker(
        socket=tmp_path / "system.sock", image_id="sha256:" + "a" * 64, account_file=path
    )
    assert launch._argv[5:] == default._argv[5:]
    popen = subprocess.Popen

    def start(argv, **kwargs):
        assert argv == launch._argv
        assert kwargs["cwd"] == "/" and kwargs["env"] == {}
        check.assert_called_once_with(target)
        return popen(_helper(path), **kwargs)

    monkeypatch.setattr(subprocess, "Popen", start)
    assert launch.snapshot() == (Lifecycle("admin", "active", "uninitialized"),)
    assert check.call_count == 2
    check.assert_called_with(target)


def test_docker_rejects_untrusted_target_selection(tmp_path, octopus_target):
    _, resolve, _ = octopus_target
    opts = {"image_id": "sha256:" + "a" * 64, "account_file": tmp_path / "accounts.json"}
    for override in (
        {},
        {"mode": "octopus-rootless", "socket": tmp_path / "override.sock"},
        {"mode": "rootless-nats-test", "socket": tmp_path / "override.sock"},
        {"mode": "octopus-rootless", "image_id": "ear-api:latest"},
    ):
        with pytest.raises(ValueError):
            ManagedDirectoryClient.for_docker(**(opts | override))
    resolve.assert_not_called()
    resolve.side_effect = RuntimeError("invalid target")
    with pytest.raises(RuntimeError, match="invalid target"):
        ManagedDirectoryClient.for_docker(mode="octopus-rootless", **opts)


@pytest.mark.parametrize("changed_before_run", [True, False])
def test_octopus_target_change_fails_closed(
    tmp_path, monkeypatch, octopus_target, changed_before_run
):
    target, _, check = octopus_target
    launch = ManagedDirectoryClient.for_docker(
        mode="octopus-rootless",
        image_id="sha256:" + "a" * 64,
        account_file=tmp_path / "accounts.json",
    )
    change = RuntimeError("pinned Octopus Docker client or socket changed")
    check.side_effect = [change] if changed_before_run else [None, change]
    exchange = Mock(return_value=frame({"v": 1, "op": "finish_initialization", "result": True}))
    monkeypatch.setattr(launch, "_exchange", exchange)
    with pytest.raises(GatewayError) as exc:
        launch.finish_initialization("member", ready=True)
    _error(exc, 503, "account_directory_unavailable")
    check.assert_called_with(target)
    if changed_before_run:
        exchange.assert_not_called()
    else:
        exchange.assert_called_once()


def _api_directory_mount(source):
    return ",".join(
        (
            "type=bind",
            f"src={source}",
            "dst=/api-directory",
            "bind-propagation=rprivate",
        )
    )


@pytest.mark.parametrize("source", ["/fixture/registry", Path("/fixture/registry with spaces")])
def test_api_directory_mount_preserves_exact_argument(source):
    destination = "/api-directory"
    assert _api_directory_mount(source) == (
        f"type=bind,src={source},dst={destination},bind-propagation=rprivate"
    )


def test_live_octopus_lifecycle(tmp_path):
    """Opt in on vm-octopus with the reviewed, preloaded local API image ID."""
    image = os.environ.get("EAR_C32_OCTOPUS_DIRECTORY_IMAGE")
    if not image:
        pytest.skip("set EAR_C32_OCTOPUS_DIRECTORY_IMAGE on vm-octopus")
    root = tmp_path / "registry"
    launch = ManagedDirectoryClient.for_docker(
        mode="octopus-rootless", image_id=image, account_file=root / "accounts.json"
    )
    docker = launch._argv[:5]

    def command(*args):
        return subprocess.run(
            (*docker, *args), check=True, capture_output=True, cwd="/", env={}, timeout=20
        ).stdout

    assert command("info", "--format", "{{.DefaultRuntime}}").strip() == b"runc"
    assert command("image", "inspect", image, "--format", "{{json .Config.Volumes}}").strip() in (
        b"null",
        b"{}",
    )

    def sibling(source, *, mapped, code):
        user = "10001:10001" if mapped else "0:0"
        caps = () if mapped else ("--cap-add=CHOWN", "--cap-add=DAC_OVERRIDE")
        return command(
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            "--ipc=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--no-healthcheck",
            "--log-driver=none",
            f"--user={user}",
            *caps,
            "--mount",
            _api_directory_mount(source),
            "--entrypoint=/app/.venv/bin/python",
            image,
            "-I",
            "-B",
            "-c",
            code,
        )

    def api(code):
        return sibling(
            root,
            mapped=True,
            code=(
                "import json, os\n"
                "from pathlib import Path\n"
                "from ear_api.account_directory import AccountDirectory\n"
                "os.umask(0o077)\n"
                "root = Path('/api-directory')\n"
                "store = AccountDirectory(root / 'accounts.json')\n" + code
            ),
        )

    try:
        sibling(
            tmp_path,
            mapped=False,
            code=(
                "import os; path = '/api-directory/registry'; "
                "os.mkdir(path, 0o700); os.chown(path, 10001, 10001)"
            ),
        )
        identity = json.loads(
            api(
                "info = root.stat()\n"
                "assert (os.geteuid(), os.getegid(), info.st_uid, info.st_gid) == (10001,) * 4\n"
                "assert info.st_mode & 0o7777 == 0o700\n"
                "admin = store.bootstrap(subject='admin').credential\n"
                "for subject in ('member', 'stopped'):\n"
                "    bearer = store.create(admin, subject=subject).credential\n"
                "    assert store.request_initialization(bearer) == 'pending'\n"
                "store.disable(admin, subject='stopped', expected_revision=1)\n"
                "print(json.dumps([info.st_dev, info.st_ino]))\n"
            )
        )
        host_info = root.stat()
        assert identity == [host_info.st_dev, host_info.st_ino]
        with pytest.raises(PermissionError):
            (root / "accounts.json").stat()
        assert launch.snapshot() == (
            Lifecycle("admin", "active", "uninitialized"),
            Lifecycle("member", "active", "pending"),
            Lifecycle("stopped", "disabled", "pending"),
        )
        assert launch.pending_initializations() == ("member",)
        assert launch.runtime_status("member") == ("active", "pending")
        assert not launch.finish_initialization("stopped", ready=True)
        assert launch.finish_initialization("member", ready=True)
        assert not launch.finish_initialization("member", ready=False)
        assert launch.runtime_status("member") == ("active", "ready")
        assert launch.pending_initializations() == ()
        assert (
            api(
                "assert store.runtime_status('member') == ('active', 'ready')\n"
                "assert store.runtime_status('stopped') == ('disabled', 'pending')\n"
                "assert (root / 'accounts.json').stat().st_mode & 0o7777 == 0o600\n"
                "assert (root / 'accounts.json.initialized').stat().st_mode & 0o7777 == 0o600\n"
            )
            == b""
        )
    finally:
        if root.exists():
            sibling(
                tmp_path,
                mapped=False,
                code="import shutil; shutil.rmtree('/api-directory/registry')",
            )
