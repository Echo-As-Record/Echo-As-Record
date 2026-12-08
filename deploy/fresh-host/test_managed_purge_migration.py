"""Real isolated marker/filesystem/CAS paths; Docker and systemd are synthetic."""

import importlib
import io
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).parent.resolve()
sys.path.insert(0, str(HERE))
m = importlib.import_module("migrate_earlink")
cut, core, life = m.cut, m.core, m.life


def test_new_profile_genesis_uses_pinned_empty_layout_and_credential_free_projection(
    tmp_path, monkeypatch
):
    from ear_api import device_never as proof

    setup = cut.container_setup
    monkeypatch.setattr(setup, "Path", lambda name: tmp_path if name == "/new" else Path(name))
    monkeypatch.setattr(sys, "argv", ["setup.py", life.MANAGED])
    cfg = {"server": {"external_https_origin": "https://ear.example"}}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(cfg)))
    for name in ("chown", "fchown", "umask"):
        monkeypatch.setattr(os, name, lambda *a: None)
    setxattr = os.setxattr
    monkeypatch.setattr(
        os, "setxattr", lambda p, k, v: None if k.startswith("system.") else setxattr(p, k, v)
    )
    setup.main()
    mapped = tmp_path / "mapped"
    area = tmp_path / "device-exchange"
    obj = json.loads((mapped / "api-config" / proof.GENESIS).read_bytes())
    assert (
        obj == json.loads((mapped / "directory" / proof.TWIN).read_bytes())
        and obj["profile"] == life.MANAGED
    )
    assert not (mapped / "api-config" / proof.ACTIVE).exists()
    layout = area / "state/purge-layout.json"
    ex = json.loads((area / "config/exchange.json").read_bytes())
    assert ex["purge_generation"] == obj["generation"]
    assert (
        layout.read_bytes() == b'{"version":1,"generation":"' + obj["generation"].encode() + b'"}\n'
    )
    assert ex["purge_roots"] == {
        n: [p.stat().st_dev, p.stat().st_ino]
        for n, p in [
            ("state", area / "state"),
            ("materials", area / "materials"),
            ("layout", layout),
        ]
    }
    assert [p.name for p in (mapped / "layout-config").iterdir()] == ["api.json"]
    assert (mapped / "layout-config/api.json").read_bytes() == (
        mapped / "api-config/api.json"
    ).read_bytes()
    assert set((mapped / "api-run/device-module").iterdir()) == set()
    assert (
        json.loads((area / "config/worker.json").read_bytes())["bearer"]
        == json.loads((mapped / "api-config/device-socket.json").read_bytes())["bearer"]
    )


def baseline(root):
    host = root / "host"
    host.mkdir()
    (root / "mapped-release/rootfs").mkdir(parents=True)
    for k in (*core.DIRS, "layout-config", "device-rpc"):
        (root / "private/mapped" / k).mkdir(parents=True)
    (root / "private/storage-sockets").mkdir()
    gen = "a" * 64
    asm, b = cut.runtime_files.derive(
        root,
        core.DIRS,
        core.API_CONFIG,
        "f" * 64,
        dict(Id="a" * 64, Image="sha256:" + "b" * 64, Path=core.PY, Args=["serve-multiuser"]),
        {},
        {},
        generation=gen,
    )
    rec = {
        "site": {"name": "ear-synthetic", "lifecycle_profile": life.PROFILE},
        "containers": {
            "api": [b["api_container_id"], b["api_image_id"]],
            "pg": ["preserved", "pg"],
        },
        "docker": {"target": {}},
        "lock": {},
    }
    wal = {
        "receipt": rec,
        "binding": b,
        "assembly": asm,
        "admitted": asm | {"trusted_network_no_docker": True},
        "purge": {"profile": life.PROFILE, "generation": gen, "api": b["api_container_id"]},
        "old_api": rec["containers"]["api"],
        "old_generation": gen,
        "generation": "c" * 64,
        "api_image": "sha256:" + "d" * 64,
        "worker_image": "sha256:" + "e" * 64,
        "scripts": {},
        "staged": {"dirs": {}},
    }
    for p, v in [
        (root / "installed.json", rec),
        (host / "binding.json", b),
        (host / "assembly.json", asm),
        (host / "admitted-assembly.json", wal["admitted"]),
        (host / "purge-service.intent", wal["purge"]),
        (host / "purge-service.json", wal["purge"]),
        (host / m.WAL, wal),
    ]:
        core.write_new(p, v)
    return wal


def test_exact_old_pins_and_single_new_capability(tmp_path):
    old = baseline(tmp_path)
    rec, b, asm = cut.bind_new(tmp_path, old, "9" * 64, old["generation"])
    assert (
        rec["containers"]["pg"] == old["receipt"]["containers"]["pg"]
        and b["device_purge_generation"] == old["generation"]
        and "device_never_generation" not in b
    )
    assert len(b["api_binds"]) == 8 and b["api_binds"][:7] == old["binding"]["api_binds"]
    assert (
        b["api_binds"][-1]["read_only"] is True
        and b["api_binds"][-1]["target"] == "/ear-c32/device-rpc"
    )
    for op in asm["launches"]:
        assert all(
            row["target"] not in ("/ear-c32/api-run", "/ear-c32/device-rpc")
            and not row["source"].endswith("/mapped/api-config")
            for row in op["binds"]
        )
        if op["operation"] == "layout":
            (cfg,) = (r for r in op["binds"] if r["target"] == "/ear-c32/api-config")
            assert (
                cfg["source"] == str(tmp_path / "private/mapped/layout-config") and cfg["read_only"]
            )
    old["binding"]["api_binds"][1]["inode"] += 1
    with pytest.raises(ValueError):
        cut.bind_new(tmp_path, old, "9" * 64, old["generation"])


@pytest.mark.parametrize(
    "fault",
    [
        "markers",
        "dirs",
        "candidate",
        "installed.json",
        "binding.json",
        "admitted-assembly.json",
        "purge-service.intent",
        "archive",
        "manager",
        "before-done",
    ],
)
def test_cutover_resume_never_restores_old_evidence(tmp_path, monkeypatch, fault):
    wal = baseline(tmp_path)
    host = tmp_path / "host"
    cid = "9" * 64
    data = tmp_path / "private/mapped/directory"
    (data / "ordinary-account").write_text("untouched")
    journals = host / ".lanes-purge-v1"
    journals.mkdir()
    (journals / "completed").write_text("prior-proof")
    events = []
    fired = False

    def inject(at):
        nonlocal fired
        events.append(at)
        if at == fault and not fired:
            fired = True
            raise RuntimeError("simulated process death")

    # The shared API marker helper has its own per-write crash tests. Here it accepts only
    # the two generations from the durable WAL, before any RPC capability is installed.
    monkeypatch.setattr(m, "park", lambda d, n, p: events.append("park"))
    monkeypatch.setattr(cut, "apply_scripts", lambda *a: events.append("scripts"))

    def markers(r, d, i, old, new):
        assert old == wal["old_generation"] and new == wal["generation"]
        (data / "marker").write_text(new)
        inject("markers")

    monkeypatch.setattr(cut, "migrate_markers", markers)
    monkeypatch.setattr(cut, "publish_dirs", lambda *a: inject("dirs"))

    def candidate(*a):
        assert (data / "marker").read_text() == wal["generation"]
        inject("candidate")
        return cid

    monkeypatch.setattr(m, "candidate", candidate)
    monkeypatch.setattr(life, "_pins", lambda *a: None)
    monkeypatch.setattr(cut, "verify_release", lambda *a: None)
    monkeypatch.setattr(core, "run", lambda *a: "")

    def manager(*a):
        assert not (host / "purge-service.json").exists()
        assert (
            core.read_private(tmp_path / "installed.json")["site"]["lifecycle_profile"]
            == life.MANAGED
        )
        inject("manager")

    monkeypatch.setattr(cut, "manager", manager)
    put = cut.publish
    rename = cut.rename_new

    def crash_publish(path, *args, **kw):
        if path.name == m.DONE:
            inject("before-done")
        put(path, *args, **kw)
        inject(path.name)

    def crash_rename(source, dest):
        rename(source, dest)
        if dest.name.startswith("purge-before-earlink-"):
            inject("archive")

    monkeypatch.setattr(cut, "publish", crash_publish)
    monkeypatch.setattr(cut, "rename_new", crash_rename)

    class Engine:
        def __call__(self, *a):
            assert a == ("update", "--restart=unless-stopped", cid)

        def inspect(self, _):
            return {
                "State": {"Running": False},
                "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}},
            }

    with pytest.raises(RuntimeError, match="simulated"):
        m.transfer(tmp_path, Engine(), wal)
    result = m.transfer(tmp_path, Engine(), wal)
    assert result["stage"] == "prepared-not-admitted" and result["device_enabled"] is False
    assert (data / "ordinary-account").read_text() == "untouched" and (
        journals / "completed"
    ).read_text() == "prior-proof"
    assert "device_never_generation" not in core.read_private(host / "binding.json")
    assert (data / "marker").read_text() == wal["generation"] and not (
        host / "purge-service.json"
    ).exists()
    assert core.read_private(host / m.DONE)["wal"] == cut.digest(cut.read(host / m.WAL, 0o600))
    assert not any("start" in s for s in events)


@pytest.mark.parametrize("bad", ["foreign-bytes", "symlink", "missing"])
def test_cas_rejects_third_state(tmp_path, bad):
    path = tmp_path / "protected"
    original = b"original"
    new = b"forward"
    if bad == "foreign-bytes":
        cut.publish(path, b"foreign")
    if bad == "symlink":
        path.symlink_to(tmp_path / "other")
    with pytest.raises((ValueError, OSError)):
        cut.publish(path, new, before=cut.digest(original))
    assert not (tmp_path / "other").exists()


@pytest.mark.parametrize(
    "bad", [None, "half-installed", "pretend-absent", "unexpected-active", "unlatched"]
)
def test_stock_and_optional_maintenance_fences(tmp_path, monkeypatch, bad):
    monkeypatch.setattr(m, "_SYSTEM_UNITS", tmp_path)

    def state(unit, user):
        optional = unit.startswith("ear-fresh-")
        result = dict(
            LoadState="not-found" if optional else "loaded",
            ActiveState="inactive",
            DropInPaths="",
            FragmentPath="" if optional else "/unit/" + unit,
            UnitFileState="" if optional else "disabled",
        )
        if unit == "ear-fresh-web-origin.service" and bad == "half-installed":
            result.update(LoadState="loaded", FragmentPath="foreign")
        if unit == "ear-fresh-web-origin.socket" and bad == "pretend-absent":
            result["FragmentPath"] = "foreign"
        if unit == "base-accounts.service" and bad == "unlatched":
            result["UnitFileState"] = "enabled"
        if unit == "base-web.socket" and bad == "unexpected-active":
            raise ValueError
        return result

    monkeypatch.setattr(m, "_state", state)
    if bad:
        with pytest.raises(ValueError):
            m.fence("base", Path("/unrelated"))
    else:
        m.fence("base", Path("/unrelated"))


@pytest.fixture
def private_web(tmp_path, monkeypatch):
    # Real, isolated files; simulate privileged ownership and the manager's read-only show.
    units = tmp_path / "system"
    root = tmp_path / "site"
    run = root / "private/mapped/api-run"
    units.mkdir()
    units.chmod(0o755)
    run.mkdir(parents=True)
    monkeypatch.setattr(m, "_SYSTEM_UNITS", units)
    assert Path("/home/aytony/ear-live-v2/private/mapped/api-run") == m._PRIVATE_RUN
    monkeypatch.setattr(m, "_PRIVATE_RUN", run)
    states = {}
    for base, endings in [
        ("base-web", (".socket", ".service")),
        ("ear-fresh-private-web", (".socket", ".service")),
        ("ear-fresh-web-origin", (".socket", ".service")),
        ("base-accounts", (".service",)),
        ("base-purge", (".timer", ".service")),
    ]:
        for suffix in endings:
            unit = base + suffix
            states[unit] = dict(
                Id=unit,
                LoadState="loaded",
                ActiveState="inactive",
                SubState="dead",
                Job="",
                NeedDaemonReload="no",
                FragmentPath=str(units / unit),
                DropInPaths="",
                UnitFileState="static"
                if suffix == ".service" and base != "base-accounts"
                else "disabled",
            )
    sock = states["ear-fresh-private-web.socket"]
    svc = states["ear-fresh-private-web.service"]
    sock.update(SocketMode="0660", SocketGroup="ear-fresh-web-hop")
    svc.update(BindReadOnlyPaths=f"{run}:/run/ear-fresh-private-target:rbind")
    for state, leaf, contents in (
        (
            sock,
            "origin-hop-group.conf",
            b"[Socket]\nSocketGroup=ear-fresh-web-hop\nSocketMode=0660\n",
        ),
        (
            svc,
            "60-live-v2.conf",
            b"[Service]\nBindReadOnlyPaths=\nBindReadOnlyPaths="
            b"/home/aytony/ear-live-v2/private/mapped/api-run:/run/ear-fresh-private-target\n",
        ),
    ):
        frag = Path(state["FragmentPath"])
        frag.write_bytes(b"synthetic base: " + frag.name.encode())
        drop = units / (frag.name + ".d") / leaf
        drop.parent.mkdir()
        drop.parent.chmod(0o755)
        drop.write_bytes(contents)
        drop.chmod(0o644)
        frag.chmod(0o644)
        state["DropInPaths"] = str(drop)
        # Synthetic base fragments only; exercise the production drop-in SHA-256 pins as-is.
        monkeypatch.setitem(
            m._PRIVATE_PINS,
            frag.suffix,
            (
                m._PRIVATE_PINS[frag.suffix][0],
                cut.digest(frag.read_bytes()),
                m._PRIVATE_PINS[frag.suffix][2],
            ),
        )

    lstat = Path.lstat
    owners = {}

    def stat_as_root(path):
        s = lstat(path)
        if path in units.parents or path.is_relative_to(units):
            fields = list(s)
            fields[4:6] = owners.get(path, (0, 0))
            if path in units.parents:
                fields[0] = m.stat.S_IFDIR | 0o755
            return os.stat_result(fields)
        return s

    monkeypatch.setattr(Path, "lstat", stat_as_root)

    def show(args, **kw):
        unit = args[-1]
        user = unit.startswith(("base-purge", "base-accounts"))
        assert args[:-2] == ["/usr/bin/systemctl", *(["--user"] if user else []), "show", "--all"]
        keys = args[-2].removeprefix("--property=").split(",")
        props = states[unit]
        return SimpleNamespace(
            returncode=0, stdout="".join(f"{k}={props[k]}\n" for k in keys if k in props)
        )

    monkeypatch.setattr(m.subprocess, "run", show)
    return root, states, sock, svc, owners


def test_reviewed_dropins_and_stock_modes(private_web):
    root, states, sock, svc, _ = private_web
    m.fence("base", root)
    for v in (sock, svc):
        p = Path(v["DropInPaths"])
        p.rename(root / p.name)
        v["DropInPaths"] = ""
    m.fence("base", Path("/unrelated"))  # No live-v2 path requirement for the stock topology.
    for v in states.values():
        if v["Id"].startswith("ear-fresh-"):
            v.update(LoadState="not-found", FragmentPath="", UnitFileState="")
    m.fence("base", Path("/unrelated"))


@pytest.mark.parametrize(
    "fault",
    [
        "wrong-state",
        "redirected-run",
        "extra-unloaded-drop",
        "hidden-absent-drop",
        "unreported-drop",
        "extra-directive",
        "missing-reset",
        "fragment-drift",
        "wrong-mode",
        "owner",
        "group",
        "hardlink",
        "directory-owner",
        "writable-dir",
        "symlink",
        "symlink-dir",
    ],
)
def test_pinned_fence_refuses_disk_drift(private_web, fault):
    root, _, sock, svc, owners = private_web
    drop = Path(svc["DropInPaths"])
    if fault == "wrong-state":
        root = root.with_name("other")
    elif fault == "redirected-run":
        p = root / "private/mapped/api-run"
        p.rename(p.with_name("elsewhere"))
        p.symlink_to(p.with_name("elsewhere"))
    elif fault == "extra-unloaded-drop":
        (drop.parent / "extra.conf").touch()
    elif fault == "extra-directive":
        drop.write_bytes(drop.read_bytes() + b"BindPaths=/etc\n")
    elif fault == "missing-reset":
        drop.write_bytes(drop.read_bytes().replace(b"BindReadOnlyPaths=\n", b""))
    elif fault == "fragment-drift":
        Path(sock["FragmentPath"]).write_text("foreign")
    elif fault == "wrong-mode":
        drop.chmod(0o664)
    elif fault in ("owner", "group", "directory-owner"):
        owners[drop.parent if fault == "directory-owner" else drop] = (
            (0, 1000) if fault == "group" else (1000, 0)
        )
    elif fault == "writable-dir":
        drop.parent.chmod(0o777)
    elif fault == "hardlink":
        os.link(drop, root / "other")
    elif fault in ("symlink", "symlink-dir"):
        p = drop if fault == "symlink" else drop.parent
        dest = root / "replacement"
        p.rename(dest)
        p.symlink_to(dest)
    elif fault == "hidden-absent-drop":
        for s in (sock, svc):
            s.update(LoadState="not-found", FragmentPath="", UnitFileState="")
    elif fault == "unreported-drop":
        svc["DropInPaths"] = sock["DropInPaths"] = ""
    with pytest.raises((ValueError, OSError)):
        m.fence("base", root)


@pytest.mark.parametrize(
    ("unit", "key", "value"),
    [
        ("socket", "DropInPaths", ""),
        ("service", "DropInPaths", ""),
        ("service", "LoadState", "not-found"),
        ("service", "DropInPaths", "/run/foreign.d/60-live-v2.conf"),
        ("socket", "FragmentPath", "/tmp/ear-fresh-private-web.socket"),
        ("service", "Id", "foreign.service"),
        ("socket", "DropInPaths", "{drop} /other.conf"),
        ("base-web.socket", "DropInPaths", "{drop}"),
        ("ear-fresh-web-origin.socket", "DropInPaths", "{drop}"),
        ("base-purge.service", "DropInPaths", "{drop}"),
        ("service", "BindReadOnlyPaths", "/other:/run/ear-fresh-private-target:rbind"),
        ("socket", "SocketGroup", "other"),
        ("socket", "SocketMode", "0666"),
        ("service", "NeedDaemonReload", "yes"),
        ("base-purge.service", "Job", "17"),
        ("socket", "Job", None),
        ("socket", "ActiveState", "active"),
        ("service", "SubState", "stop-sigterm"),
        ("socket", "UnitFileState", "enabled-runtime"),
        ("service", "UnitFileState", "enabled"),
        ("service", "UnitFileState", "linked"),
    ],
)
def test_pinned_fence_refuses_manager_drift(private_web, unit, key, value):
    root, states, sock, _, _ = private_web
    props = states["ear-fresh-private-web." + unit if unit in ("socket", "service") else unit]
    if value is None:
        del props[key]
    else:
        props[key] = value.format(drop=sock["DropInPaths"])
    with pytest.raises(ValueError):
        m.fence("base", root)


@pytest.mark.parametrize("real_cli", [False, True])
def test_worker_scope_refuses_stopped_or_misbound_worker_without_starting(
    tmp_path, monkeypatch, real_cli
):
    scope = importlib.import_module("v2_purge_scope")
    root = tmp_path / "site"
    monkeypatch.setenv("HOME", str(tmp_path))
    name = "ear-" + m.hashlib.sha256(os.fsencode(root)).hexdigest()[:12]
    network = "1" * 64
    cid = "2" * 64
    image = "sha256:" + "3" * 64
    # Mock map ownership only; use real, private temp-dir paths and inode identities.
    mounts = {
        "/exchange/" + k: (root / "private" / src, rw)
        for k, src, rw in [
            ("config", "device-exchange/config", False),
            ("state", "device-exchange/state", True),
            ("materials", "device-exchange/materials", True),
            ("directory", "mapped/directory", False),
            ("rpc", "mapped/device-rpc", True),
        ]
    }
    for p, _ in mounts.values():
        p.mkdir(parents=True, mode=0o700)
    pin = dict(
        id=cid,
        image=image,
        network=network,
        generation=name,
        name=name + "-device-" + image[7:23],
        mount_pins={k: [p.stat().st_dev, p.stat().st_ino] for k, (p, _) in mounts.items()},
    )
    monkeypatch.setattr(scope, "read_document", lambda *_: pin)
    v = {
        ".Id": cid,
        ".Image": image,
        ".Name": "/" + pin["name"],
        ".Path": core.PY,
        ".Args": cut.rt.WORK,
        ".Config.User": "10001:10001",
        ".Config.Labels": {"ear.device.generation": name},
        ".HostConfig.NetworkMode": network,
        ".HostConfig.Privileged": False,
        ".HostConfig.ReadonlyRootfs": True,
        ".HostConfig.CapDrop": ["ALL"],
        ".HostConfig.CapAdd": None,
        ".HostConfig.PortBindings": {},
        ".HostConfig.PublishAllPorts": False,
        ".HostConfig.Devices": [],
        ".HostConfig.GroupAdd": None,
        ".HostConfig.SecurityOpt": ["no-new-privileges:true"],
        ".NetworkSettings.Networks": {name + "-device": {"NetworkID": network}},
        ".Mounts": [
            dict(Destination=k, Source=str(p), Type="bind", RW=rw, Propagation="rprivate")
            for k, (p, rw) in mounts.items()
        ],
        ".State.Running": True,
        ".State.StartedAt": "now",
        ".State.Paused": False,
        ".State.Restarting": False,
        ".State.Dead": False,
        ".HostConfig.PidMode": "",
    }

    def docker(*a):
        assert a[:3] == ("inspect", "--type=container", "--format") and a[-1] == cid
        if real_cli:
            return _docker_template(a, v)
        return SimpleNamespace(
            returncode=0, stdout="\n".join(json.dumps(v[line[7:-2]]) for line in a[3].splitlines())
        )

    orig = Path.lstat

    def lstat(p):
        st = orig(p)
        if p in [x[0] for x in mounts.values()]:
            return SimpleNamespace(
                st_uid=110000, st_gid=110000, st_dev=st.st_dev, st_ino=st.st_ino, st_mode=st.st_mode
            )
        return st

    monkeypatch.setattr(Path, "lstat", lstat)
    view = SimpleNamespace(
        binding=SimpleNamespace(
            resource_root=root / "private/mapped/resources",
            lifecycle_profile=life.MANAGED,
            version=2,
        ),
        docker_target=lambda: SimpleNamespace(fresh=True),
        _docker=docker,
    )
    assert scope.worker_scope(view) == (cid, "now")
    for key, value in [
        (".State.Running", False),
        (".HostConfig.NetworkMode", "host"),
        (".Config.User", "0:0"),
        (".HostConfig.GroupAdd", ["root"]),
    ]:
        prev = v[key]
        v[key] = value
        with pytest.raises(scope.UnknownOutcome):
            scope.worker_scope(view)
        v[key] = prev
    v[".Mounts"][-1]["RW"] = False
    with pytest.raises(scope.UnknownOutcome):
        scope.worker_scope(view)


def _docker_template(args, values):
    # Exercise the real client/Go template on a local synthetic inspect response. Never
    # open the host's Docker socket, run a container or contact a network listener.
    import http.server
    import shutil
    import socketserver
    import subprocess
    import tempfile
    import threading

    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("optional Docker client unavailable")
    obj = {}
    for key, value in values.items():
        names = key[1:].split(".")
        parent = obj
        for n in names[:-1]:
            parent = parent.setdefault(n, {})
        parent[names[-1]] = value

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.endswith("/containers/" + values[".Id"] + "/json"):
                data = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(404)

        def log_message(self, format, *args):
            pass

    with tempfile.TemporaryDirectory(prefix="ear-inspect-", dir="/var/tmp") as tmp:
        sock = tmp + "/s"
        with socketserver.UnixStreamServer(sock, Handler) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            thread.start()
            try:
                out = subprocess.run(
                    [docker, "--config", tmp, "--host", "unix://" + sock, *args],
                    env={"PATH": "/usr/bin:/bin", "HOME": tmp, "DOCKER_API_VERSION": "1.44"},
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                assert out.returncode == 0, out.stderr
                return out
            finally:
                server.shutdown()
                thread.join()


@pytest.mark.parametrize("fault", [None, "wrong-hash", "extra-secret", "hardlink", "wrong-pin"])
def test_projection_checks_live_content_against_api_digest(tmp_path, monkeypatch, fault):
    scope = importlib.import_module("v2_purge_scope")
    root = tmp_path / "projection"
    root.mkdir(mode=0o700)
    path = root / "api.json"
    path.write_bytes(b'{"approved":true}')
    path.chmod(0o600)
    expected = cut.digest(path.read_bytes())
    i = root.stat()
    if fault == "extra-secret":
        (root / "bearer.json").write_text("synthetic")
    if fault == "hardlink":
        os.link(path, tmp_path / "alias")
    if fault == "wrong-hash":
        expected = "f" * 64
    monkeypatch.setattr(
        sys, "argv", ["-c", expected, str(i.st_dev), str(i.st_ino + int(fault == "wrong-pin"))]
    )
    monkeypatch.setattr(os, "statvfs", lambda _: SimpleNamespace(f_flag=os.ST_RDONLY))
    # Replace only the UID and fixed bind address to run the actual probe as this test UID.
    code = compile(
        scope._PROJECTION.replace("Path('/projection')", f"Path({str(root)!r})").replace(
            "10001", str(os.getuid())
        ),
        "fresh-projection-probe",
        "exec",
    )
    if fault:
        with pytest.raises(AssertionError):
            exec(code, {})
    else:
        exec(code, {})
