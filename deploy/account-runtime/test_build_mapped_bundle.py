"""Offline packager tests + opt-in REAL release Python exec (never patch _exec).

Target opt-in: EAR_MAPPED_EXEC_ROOT=/var/tmp/ear-python-exec.XXXXXXXX pytest THIS.
That fresh private root contains source/ and bundle[.manifest.json] built from
pinned bytes. Keep host source ancestors non-group-writable; use a fresh pytest
--basetemp below that root (the builder checks disk headroom, not tmpfs capacity).
Use a PRIVATE mount namespace to give /var/tmp a protected ancestor, not chmod
on host /var/tmp and not a launcher trust exception. Fixture setup/inspection
uses sudo only for fresh synthetic files at mapped host UID/GID 110000. No API,
listeners, business recording/extraction, queues, models or GPU are invoked.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import stat
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location(
    "build_mapped_bundle", HERE / "build_mapped_bundle.py"
)
assert spec and spec.loader
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


@pytest.fixture
def build_host(monkeypatch):
    # Unit-only identity facade; never change the process/global os or exec proof.
    monkeypatch.setattr(builder, "os", SimpleNamespace(**vars(os)))
    monkeypatch.setattr(builder.os, "getuid", lambda: 1000)
    monkeypatch.setattr(builder.os, "getgid", lambda: 1000)


@pytest.mark.parametrize("field", ["getuid", "getgid"])
@pytest.mark.parametrize("wrong_id", [0, 110000])
def test_build_refuses_wrong_host_identity(build_host, tmp_path, monkeypatch, field, wrong_id):
    monkeypatch.setattr(builder.os, field, lambda: wrong_id)
    with pytest.raises(ValueError, match="build as launcher host UID/GID 1000, never root"):
        builder.build(HERE.parents[1], [], tmp_path / "bundle", "0" * 64, builder.MIB)
    assert not list(tmp_path.iterdir())


def test_current_sources_include_tools_and_catalog_not_tests():
    repo = HERE.parents[1]
    plan = builder.source_plan(repo, Path("site"))
    for package in builder.package_roots(repo):
        for src in (package / "src").glob("*/__init__.py"):
            assert plan[f"site/{src.parent.name}/__init__.py"] == src
    assert "site/tools/mvp_worker.py" in plan
    assert "opt/ear-c32/octopus_mapped_worker.py" in plan
    for name in ("existing_accounts.py", "octopus_existing_runtime.py"):
        assert plan[f"opt/ear-c32/{name}"] == HERE / name
    assert "site/ear_api/web_modules/preprocessing/recording/web/manifest.json" in plan
    assert not any("test_" in Path(key).name for key in plan)
    assert any(key.startswith("site/ear_api/static/") for key in plan)
    for source in (
        *repo.glob("modules/core/*/manifest.json"),
        repo / "modules/applications/activity_notes/activity/manifest.json",
    ):
        assert (
            plan[f"site/ear_api/internal_modules/{source.relative_to(repo / 'modules')}"] == source
        )

    for script in builder.SCRIPTS:
        tree = ast.parse((HERE / script).read_text())
        # Only these named host-only boundaries may import modules outside the
        # rootfs. Visit all other function-local imports as real runtime edges.
        host_only = (
            {"_helper_exchange", "RemoteAccounts", "assemble_existing"}
            if script == "octopus_existing_runtime.py"
            else set()
        )
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in host_only:
                node.body = []
            if (
                isinstance(node, ast.If)
                and isinstance(node.test, ast.Name)
                and node.test.id == "TYPE_CHECKING"
            ):
                node.body = []
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module.split(".")[0]]
            for name in names:
                if (HERE / (name + ".py")).is_file():
                    assert name + ".py" in builder.SCRIPTS
    hashes = builder.source_manifest(repo, plan)
    assert hashes["deploy/account-runtime/octopus_mapped_launcher.py"] == builder.digest(
        HERE / "octopus_mapped_launcher.py"
    )


def test_new_and_legacy_resource_roots_are_exclusive(tmp_path):
    module = tmp_path / "collection/synthetic"
    web = module / "web"
    web.mkdir(parents=True)
    manifest = module / "manifest.json"
    manifest.write_text('{"settings_file":"settings.json"}')
    (module / "settings.json").write_text("{}")
    (module / "not-public.json").write_text("{}")
    (module / "view.js").write_text("// sample")
    assert set(builder.extension_assets(tmp_path)) == {
        manifest,
        module / "settings.json",
        module / "view.js",
    }
    (web / "manifest.json").write_text("{}")
    with pytest.raises(ValueError, match="duplicate module manifest"):
        list(builder.extension_assets(tmp_path))


@pytest.mark.parametrize(
    "name",
    [
        "deploy/account-runtime/existing_accounts.py",
        "deploy/account-runtime/octopus_existing_runtime.py",
        "modules/core/storage/client/pyproject.toml",
        "uv.lock",
    ],
)
def test_release_input_changes_source_pin(tmp_path, name):
    repo = HERE.parents[1]
    # A minimal reviewed-source copy; use source_plan itself, not a hand-made
    # manifest that could hide a missing SCRIPTS entry.
    for name_in_snapshot in builder.source_manifest(repo, builder.source_plan(repo, Path("site"))):
        source = repo / name_in_snapshot
        target = tmp_path / source.relative_to(repo)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
    plan = builder.source_plan(tmp_path, Path("site"))
    before = builder.source_manifest(tmp_path, plan)
    target = tmp_path / name
    target.write_bytes(target.read_bytes() + b"\n# synthetic source change\n")
    after = builder.source_manifest(tmp_path, plan)
    assert {k for k in before if before[k] != after[k]} == {name}
    assert (
        hashlib.sha256(builder.encoded(before)).digest()
        != hashlib.sha256(builder.encoded(after)).digest()
    )


def distribution(root, name="synthetic", files=None):
    meta = root / f"{name}-1.0.dist-info"
    meta.mkdir(parents=True)
    (meta / "METADATA").write_text(f"Name: {name}\nVersion: 1.0\n")
    paths = files or [f"{name}.py"]
    (meta / "RECORD").write_text("".join(f"{p},,\n" for p in paths))
    for path in paths:
        target = root / path
        if ".." not in target.parts:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("# synthetic\n")


def test_record_allowlist_omits_hooks_host_refs_and_old_ear(tmp_path):
    distribution(
        tmp_path,
        files=[
            "synthetic.py",
            "escape.pth",
            "direct_url.json",
            "__pycache__/bad.pyc",
            "../../bin/entry",
        ],
    )
    distribution(tmp_path, "ear-api")
    plan, versions = builder.dependency_plan([tmp_path], Path("site"))
    assert set(plan) == {"site/synthetic.py"}
    assert versions == {"synthetic": "1.0"}


def test_dependency_symlink_rejected(tmp_path):
    distribution(tmp_path)
    (tmp_path / "synthetic.py").unlink()
    (tmp_path / "synthetic.py").symlink_to("outside.py")
    (tmp_path / "outside.py").write_text("# not in RECORD\n")
    with pytest.raises(ValueError, match="canonical regular"):
        builder.dependency_plan([tmp_path], Path("site"))


def test_wrong_python_abi_rejected(tmp_path):
    distribution(tmp_path, files=["synthetic.cpython-999-x86_64-linux-gnu.so"])
    with pytest.raises(ValueError, match="ABI mismatch"):
        builder.dependency_plan([tmp_path], Path("site"))


def test_duplicate_distribution_rejected(tmp_path):
    for name in ("one", "two"):
        distribution(tmp_path / name)
    with pytest.raises(ValueError, match="duplicate distribution"):
        builder.dependency_plan([tmp_path / "one", tmp_path / "two"], Path("site"))


def test_source_change_changes_pin(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[tool.uv.workspace]\nmembers=[]\n")
    (tmp_path / "uv.lock").write_text("version = 1\n")
    (tmp_path / "deploy/account-runtime").mkdir(parents=True)
    self = tmp_path / "deploy/account-runtime/build_mapped_bundle.py"
    self.write_text("one")
    a = builder.encoded(builder.source_manifest(tmp_path, {}))
    self.write_text("two")
    assert builder.encoded(builder.source_manifest(tmp_path, {})) != a


@pytest.mark.parametrize("kind", ["directory", "manifest", "symlink"])
def test_never_overwrites_existing_output(build_host, tmp_path, kind):
    out = tmp_path / "bundle"
    if kind == "directory":
        out.mkdir()
    elif kind == "manifest":
        out.with_name("bundle.manifest.json").write_text("keep")
    else:
        out.symlink_to("missing")
    with pytest.raises(FileExistsError):
        builder.build(HERE.parents[1], [], out, "0" * 64, builder.MIB)


def test_bad_hash_creates_nothing(build_host, tmp_path):
    with pytest.raises(ValueError, match="source hash mismatch"):
        builder.build(HERE.parents[1], [], tmp_path / "bundle", "0" * 64, builder.MIB)
    assert not (tmp_path / "bundle").exists()


@pytest.mark.parametrize("budget", [0, -1, 1025 * builder.MIB])
def test_bad_budget_creates_nothing(build_host, tmp_path, budget):
    with pytest.raises(ValueError, match="budget"):
        builder.build(HERE.parents[1], [], tmp_path / "bundle", "0" * 64, budget)
    assert not (tmp_path / "bundle").exists()


def seed(case: Path) -> None:
    """Root-only fixture creation. Never inspect or adopt an existing directory."""
    assert os.getuid() == 0
    assert case.parent.name.startswith("ear-python-exec.") and case.name.startswith("fixture-")
    case.mkdir(mode=0o700)
    os.chown(case, 1000, 1000)
    for name in ("directory", "resources", "registry", "policy", "api-config"):
        path = case / name
        path.mkdir(mode=0o700)
        os.chown(path, 110000, 110000)

    def write(path, value):
        with path.open("x") as f:
            f.write(value if isinstance(value, str) else json.dumps(value))
        path.chmod(0o600)
        os.chown(path, 110000, 110000)

    write(
        case / "directory/accounts.json",
        {
            "version": 1,
            "accounts": [
                {
                    "subject": "operator",
                    "role": "admin",
                    "state": "active",
                    "revision": 1,
                    "issued": ["0" * 64],
                    "initialization": "uninitialized",
                },
                {
                    "subject": "lane",
                    "role": "user",
                    "state": "active",
                    "revision": 1,
                    "issued": ["1" * 64],
                    "initialization": "pending",
                },
            ],
        },
    )
    write(case / "directory/accounts.json.initialized", "ear-account-directory-v1\n")
    write(
        case / "api-config/api.json",
        {
            "mode": "production",
            "accounts": [
                {
                    "storage_url": f"http://127.0.0.1:{19101 + i}",
                    "public_origin": "http://127.0.0.1:19201",
                    "bindings": [
                        {
                            "subject": f"static-{i}",
                            "role": "user",
                            "token": a * 43,
                            "storage_token": b * 43,
                        }
                    ],
                }
                for i, (a, b) in enumerate((("A", "B"), ("C", "D")))
            ],
            "account_directory_file": "/ear-c32/directory/accounts.json",
            "managed_runtime_directory": "/ear-c32/registry",
            "managed_runtime_resources_directory": "/ear-c32/resources",
            "account_module_settings_directory": "/ear-c32/policy",
            "approved_model_base_urls": ["https://model.invalid/v1"],
        },
    )


def synthetic_config():
    profile = "ear-native/0.1.0+synthetic"
    origin = "http://127.0.0.1:19001"
    return {
        "recording": {
            "spool_root": "/ear-c32/spool",
            "scratch_dir": "/ear-c32/scratch",
            "module_state_dir": "/ear-c32/worker-policy",
            "offline_isolated": True,
            "adapter_version": profile,
            "storage_url": origin,
            "storage_token": "r" * 43,
            "launcher_argv": ["/opt/ear-c32/offline/recognize"],
            "ffmpeg_path": "/opt/ear-c32/offline/ffmpeg",
            "ffprobe_path": "/opt/ear-c32/offline/ffprobe",
        },
        "extraction": {
            "module": "extraction",
            "consumer": "extraction.jobs",
            "storage_url": origin,
            "storage_token": "e" * 43,
            "gateway_url": "http://127.0.0.1:19002",
            "model": "default",
            "journal_namespace": "lane",
            "state_dir": "/ear-c32/extraction-state",
            "activity_min_duration_minutes": 1,
            "managed_recording_notes": {
                "rule_id": "01900000-0000-7000-8000-000000000001",
                "adapter_version": profile,
            },
        },
        "writer": {
            "version": 1,
            "subject": "lane",
            "storage_url": origin,
            "gateway_port": 19002,
            "storage_token": "w" * 43,
            "approved_base_urls": ["https://model.invalid/v1"],
        },
    }


def verify_manifest(root: Path, manifest: dict, *, owner=(1000, 1000)) -> None:
    assert stat.S_IMODE(root.stat().st_mode) == 0o755
    for path in (root, *root.rglob("*")):
        builder.no_acl(path)
        assert (path.lstat().st_uid, path.lstat().st_gid) == owner
        if path != root and path.is_dir():
            assert stat.S_IMODE(path.stat().st_mode) == 0o555
    actual = {str(p.relative_to(root)) for p in root.rglob("*") if not p.is_dir()}
    assert actual == set(manifest["files"])
    for name, row in manifest["files"].items():
        path = root / name
        assert (path.lstat().st_uid, path.lstat().st_gid) == owner
        if "link" in row:
            assert os.readlink(path) == row["link"]
        else:
            assert builder.digest(path) == row["sha256"]
            assert stat.S_IMODE(path.stat().st_mode) == row["mode"]
            assert not path.stat().st_mode & 0o222


@pytest.mark.skipif(
    not os.environ.get("EAR_MAPPED_EXEC_ROOT"),
    reason="opt-in actual release Python exec on isolated target",
)
def test_real_release_python_exec():
    # No monkeypatch, fake _exec, inherited import state or PYTHONPATH in launched children.
    root = Path(os.environ["EAR_MAPPED_EXEC_ROOT"])
    assert root.name.startswith("ear-python-exec.") and root.parent == Path("/var/tmp")
    assert os.getresuid() == os.getresgid() == (1000,) * 3
    sys.path.insert(0, str(HERE))
    try:
        import octopus_mapped_launcher as launcher
    finally:
        sys.path.pop(0)
    manifest = json.loads((root / "bundle.manifest.json").read_text())
    verify_manifest(root / "bundle", manifest)
    assert (
        builder.digest(HERE / "octopus_mapped_launcher.py")
        == manifest["source_files"]["deploy/account-runtime/octopus_mapped_launcher.py"]
    )
    # Assert both new scripts are present in the sealed *real* bundle and match
    # the reviewed worktree; stale bundles cannot pass the opt-in exec probe.
    for name in ("existing_accounts.py", "octopus_existing_runtime.py"):
        source_hash = builder.digest(HERE / name)
        assert manifest["source_files"][f"deploy/account-runtime/{name}"] == source_hash
        assert manifest["files"][f"opt/ear-c32/{name}"]["sha256"] == source_hash
    case = root / f"fixture-{os.getpid()}"
    subprocess.run(
        ["sudo", "-n", sys.executable, "-B", str(Path(__file__).resolve()), "--seed", str(case)],
        check=True,
    )
    names = ("directory", "resources", "registry", "policy")

    def binds(rw=(), selected=names):
        return tuple(
            launcher.DirectoryBind(
                str(case / n),
                "/ear-c32/" + n,
                launcher.InodePin.capture((case / n).stat()),
                n not in rw,
            )
            for n in selected
        )

    fixed = "/opt/ear-c32/"
    specs = (
        launcher.LaunchSpec("probe", None, (), "@probe", (), ()),
        launcher.LaunchSpec(
            "directory",
            None,
            (),
            fixed + "managed_directory_worker.py",
            ("/ear-c32/directory/accounts.json",),
            binds(("directory",), ("directory",)),
        ),
        launcher.LaunchSpec(
            "directory",
            None,
            ("readonly",),
            fixed + "managed_directory_worker.py",
            ("/ear-c32/directory/accounts.json",),
            binds((), ("directory",)),
        ),
        launcher.LaunchSpec(
            "layout",
            None,
            ("prepare",),
            fixed + "mapped_lane_layout.py",
            ("prepare", "/ear-c32/api-config/api.json"),
            binds(("resources", "registry"), (*names, "api-config")),
        ),
        launcher.LaunchSpec(
            "service_prepare",
            None,
            (),
            fixed + "octopus_mapped_worker.py",
            (),
            binds(("resources",)),
        ),
        launcher.LaunchSpec(
            "probe", None, ("worker",), fixed + "octopus_mapped_worker.py", (), binds()
        ),
    )
    net = Path("/proc/self/ns/net").stat()
    config = launcher.AssemblyConfig(
        1,
        "/usr/bin/python3",
        str(HERE / "octopus_mapped_launcher.py"),
        str(root / "bundle"),
        launcher.InodePin.capture((root / "bundle").stat(), immutable=True),
        "/usr/bin/python3",
        net.st_dev,
        net.st_ino,
        True,
        True,
        specs,
    )
    assembly = root / "assembly.json"
    assembly.write_bytes(builder.encoded(asdict(config)))
    assembly.chmod(0o600)
    receipts = []

    def run(operation, request=None, extra=(), expected_code=0):
        argv = launcher.build_argv(assembly, operation, extra_argv=extra)
        result = subprocess.run(
            argv,
            input=builder.encoded(request) if request else b"",
            capture_output=True,
            env={"PATH": "/usr/bin:/bin"},
            cwd="/",
            check=False,
        )
        assert result.returncode == expected_code, (operation, result.returncode, result.stderr)
        reply = json.loads(result.stdout) if result.stdout else None
        receipts.append(
            {"operation": operation, "extra": extra, "code": result.returncode, "reply": reply}
        )
        return reply

    assert run("probe") == {"status": "verified"}
    snapshot = run("directory", {"v": 1, "op": "snapshot"})
    assert snapshot["result"] == [
        ["operator", "active", "uninitialized"],
        ["lane", "active", "pending"],
    ]
    assert run("probe", {"version": 1, "op": "unclaimed", "subject": "lane"}, ("worker",)) == {
        "status": "unclaimed"
    }
    request = {"version": 1, "subject": "lane", "claim": "a" * 24}
    assert run("layout", request, ("prepare",)) == {"status": "prepared"}
    prepared = run(
        "service_prepare", request | {"op": "prepare", "configuration": synthetic_config()}
    )
    assert prepared["status"] == "prepared"
    for name in names:
        info = (case / name).stat()
        assert (info.st_uid, info.st_gid) == (110000, 110000)
        assert prepared["pins"][name] == [
            info.st_dev,
            info.st_ino,
            10001,
            10001,
            stat.S_IFDIR | 0o700,
        ]
        with pytest.raises(PermissionError):
            list((case / name).iterdir())
    finish = {"v": 1, "op": "finish_initialization", "subject": "lane", "ready": True}
    assert run("directory", finish, ("readonly",)) == {"v": 1, "error": "unavailable"}
    assert run("directory", finish)["result"] is True
    assert run("probe", request | {"op": "probe"}, ("worker",)) == {"status": "disabled"}
    assert run("directory", {"v": 1, "op": "runtime_status", "subject": "lane"}, ("readonly",))[
        "result"
    ] == ["active", "ready"]
    # Correct ownership but wrong inode must fail in the real launcher, before Python work.
    bad_bind = replace(
        specs[1].binds[0], pin=replace(specs[1].binds[0].pin, ino=specs[1].binds[0].pin.ino + 1)
    )
    bad = replace(config, launches=(replace(specs[1], binds=(bad_bind,)),))
    assembly.write_bytes(builder.encoded(asdict(bad)))
    assert run("directory", {"v": 1, "op": "snapshot"}, expected_code=1) is None
    assembly.write_bytes(builder.encoded(asdict(config)))
    verify_manifest(root / "bundle", manifest)
    (root / "exec-receipts.json").write_bytes(
        builder.encoded(
            {
                "kind": "actual-python-exec-not-kernel-fixture",
                "test_sha256": builder.digest(Path(__file__).resolve()),
                "fixture": str(case),
                "host_bind_pins": {b.target: asdict(b.pin) for b in specs[4].binds},
                "patched_exec": False,
                "source_sha256": manifest["source_sha256"],
                "bundle_manifest_sha256": builder.digest(root / "bundle.manifest.json"),
                "launcher_sha256": builder.digest(HERE / "octopus_mapped_launcher.py"),
                "calls": receipts,
            }
        )
    )


if __name__ == "__main__":
    assert sys.argv[1] == "--seed" and len(sys.argv) == 3
    seed(Path(sys.argv[2]))


def test_bounded_bundle_copies_and_hashes_existing_scripts(build_host, tmp_path, monkeypatch):
    """Real copier/sealing/manifest, synthetic stdlib/deps; not target exec."""
    repo = HERE.parents[1]
    site = tmp_path / "packages"
    distribution(site)
    stdlib = tmp_path / "stdlib"
    stdlib.mkdir()
    (stdlib / "synthetic_stdlib.py").write_text("# synthetic stdlib\n")
    monkeypatch.setattr(builder.sysconfig, "get_path", lambda _: str(stdlib))
    monkeypatch.setattr(builder, "elf_libraries", lambda _: None)
    source_hash = hashlib.sha256(
        builder.encoded(builder.source_manifest(repo, builder.source_plan(repo, Path("site"))))
    ).hexdigest()
    # Neither the byte limit nor the exclusive-output rule is relaxed for the
    # two additional scripts. Insufficient budget fails before creating output.
    with pytest.raises(ValueError, match="byte/file budget"):
        builder.build(repo, [site], tmp_path / "too-small", source_hash, builder.MIB)
    assert not (tmp_path / "too-small").exists()
    out = tmp_path / "bundle"
    real_run = subprocess.run

    def install_shims(argv, **kwargs):
        # Keep a real child and the copied installer's real main/writes/errors.
        # Only its private identity and this one staging directory's owner differ.
        assert argv == [
            sys.executable,
            "-I",
            "-B",
            str(out / "opt/ear-c32/octopus_mapped_offline.py"),
            "install-shims",
            str(out / "opt/ear-c32/offline"),
        ]
        assert kwargs == {"check": True, "env": {"PATH": "/usr/bin:/bin"}}
        bootstrap = """
import importlib.util, os, sys
from pathlib import Path
from types import SimpleNamespace
spec = importlib.util.spec_from_file_location("release_offline", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
directory = Path(sys.argv[3])
class ReleasePath(type(directory)):
    def lstat(self):
        info = super().lstat()
        assert self == directory and info.st_uid == os.geteuid()
        values = list(info)
        values[4] = 1000
        return os.stat_result(values)
module.Path = ReleasePath
module.os = SimpleNamespace(**vars(os))
module.os.geteuid = lambda: 1000
raise SystemExit(module.main(sys.argv[2:]))
"""
        return real_run([*argv[:3], "-c", bootstrap, *argv[3:]], **kwargs)

    monkeypatch.setattr(builder, "subprocess", SimpleNamespace(run=install_shims))
    manifest = builder.build(repo, [site], out, source_hash, 64 * builder.MIB)
    assert manifest["bytes"] <= 64 * builder.MIB
    assert len(manifest["files"]) <= 20000
    # Unit files really belong to the test process; the opt-in exec proof keeps
    # verify_manifest's strict host-1000 default and receives no identity patch.
    verify_manifest(out, manifest, owner=(os.geteuid(), os.getegid()))
    for name in ("existing_accounts.py", "octopus_existing_runtime.py", "account_model_policy.py"):
        source = f"deploy/account-runtime/{name}"
        destination = f"opt/ear-c32/{name}"
        expected = builder.digest(HERE / name)
        assert manifest["source_files"][source] == expected
        assert manifest["input_files"][destination] == expected
        assert manifest["files"][destination]["sha256"] == expected
        assert (out / destination).read_bytes() == (HERE / name).read_bytes()


def test_release_hash_also_covers_host_runtime_backend_and_fresh_installer():
    repo = HERE.parents[1]
    hashes = builder.source_manifest(repo, builder.source_plan(repo, Path("site")))
    for name in ("octopus_mapped_runtime.py", "octopus_mapped_backend.py", "managed_runtime.py"):
        assert hashes["deploy/account-runtime/" + name] == builder.digest(HERE / name)
    for name in ("prepare.py", "refresh.py"):
        assert hashes["deploy/clean-install/" + name] == builder.digest(
            repo / "deploy/clean-install" / name
        )
