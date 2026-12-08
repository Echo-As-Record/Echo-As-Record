"""Same-site retirement: synthetic receipts and policy probes, never mutate a real host."""

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import fresh_network as m


@pytest.fixture
def handoff(tmp_path, monkeypatch):
    s = tmp_path / "site"
    root = s / "mapped-release/rootfs"
    lanes = s / "host/lanes"
    appr = tmp_path / "approval"
    active = tmp_path / "active.json"
    ctl = tmp_path / "control"
    ctl.write_text("new")
    monkeypatch.setattr(m, "R", tmp_path)
    monkeypatch.setattr(m, "APPROVAL", appr)
    monkeypatch.setattr(m, "CONTROL", ctl)
    paths = [str(s), str(lanes), str(root)]
    old = dict(
        state=str(s),
        rootfs=str(root),
        pins={k: [1, n] for n, k in enumerate(paths)},
        site="old",
        excluded=sorted(m.DENY | {40000}),
        limit=8,
        others="other",
        shape="fixed",
        controller=m.DEV69_CONTROLLER,
        boot="boot",
        netns=[2, 2],
        lanes={},
    )

    def seal(st):
        appr.write_text(json.dumps(m.enrollment(st)))
        active.write_text(json.dumps(st))
        return sha(appr), sha(active)

    def sha(p):
        return hashlib.sha256(p.read_bytes()).hexdigest()

    def reviewed(p, digest):
        m.require(sha(p) == digest, "predecessor receipt changed")
        return json.loads(p.read_bytes())

    seal(old)
    monkeypatch.setattr(m, "_reviewed_receipt", reviewed)
    monkeypatch.setattr(m, "boot", lambda: "boot")
    monkeypatch.setattr(m, "identity", lambda _: [2, 2])
    monkeypatch.setattr(m, "pins", lambda *_: {k: [3, n] for n, k in enumerate(paths)})
    monkeypatch.setattr(m, "site", lambda *_: "new")
    monkeypatch.setattr(m, "other_tables", lambda: "other")
    monkeypatch.setattr(m, "table_view", lambda: ("fixed", {"storage": [], "gateway": []}))
    events = []
    monkeypatch.setattr(m, "census", lambda: events.append("empty"))
    monkeypatch.setattr(m, "probe", lambda: events.append("probe"))
    monkeypatch.setattr(m, "check", lambda st: events.append(("check", dict(st))))
    return s, root, old, seal, events


def test_fresh_empty_handoff_retains_kernel_policy_and_explicit_exclusions(handoff):
    s, root, old, seal, events = handoff
    m.handoff_empty(s, root, {40000, 40001}, *seal(old))
    st = json.loads((m.R / "active.json").read_bytes())
    assert st["lanes"] == {} and st["limit"] == m.UNLIMITED and st["site"] == "new"
    assert st["shape"] == old["shape"] and st["others"] == old["others"]
    assert events[:3] == ["empty", "probe", "empty"] and events[-1] == ("check", st)
    assert m.enrollment(st) == json.loads(m.APPROVAL.read_bytes())


@pytest.mark.parametrize(
    "drift",
    [
        "ports",
        "active",
        "controller",
        "quarantine",
        "exclusions",
        "boot",
        "rules",
        "parsed",
        "same-inode",
        "site",
        "census",
    ],
)
def test_drift_never_publishes_success(handoff, monkeypatch, drift):
    s, root, old, seal, events = handoff
    ports = {40000}
    if drift == "active":
        old["lanes"] = {"a" * 24: [44000, 44001, 44002]}
    if drift == "controller":
        old["controller"] = "bad"
    if drift == "quarantine":
        old["quarantined"] = True
    if drift == "exclusions":
        ports = set()
    if drift == "boot":
        old["boot"] = "oldboot"
    if drift == "rules":
        monkeypatch.setattr(m, "other_tables", lambda: "changed")
    if drift == "ports":
        monkeypatch.setattr(m, "table_view", lambda: ("fixed", {"storage": [40000], "gateway": []}))
    if drift == "same-inode":
        monkeypatch.setattr(m, "pins", lambda *_: old["pins"])
    if drift == "site":
        monkeypatch.setattr(m, "site", lambda *_: "old")
    if drift == "census":
        monkeypatch.setattr(m, "census", lambda: m.require(False, "mapped UID already active"))
    hashes = seal(old)
    before = m.APPROVAL.read_bytes(), (m.R / "active.json").read_bytes()
    if drift == "parsed":
        hashes = ("0" * 64, hashes[1])
    with pytest.raises(m.Refused):
        m.handoff_empty(s, root, ports, *hashes)
    assert (
        m.APPROVAL.read_bytes(),
        (m.R / "active.json").read_bytes(),
    ) == before and "probe" not in events


@pytest.fixture
def once(handoff, tmp_path, monkeypatch):
    state, root, old, seal_old, events = handoff
    permitfile = tmp_path / "handoff.json"
    monkeypatch.setattr(m, "PERMIT", permitfile)
    monkeypatch.setattr(m, "HANDOFF_STATE", state)
    monkeypatch.setattr(m, "_sudo_admin", lambda: None)
    monkeypatch.setattr(m.time, "time", lambda: 1700000005)
    monkeypatch.setattr(m.socket, "gethostname", lambda: "vm-octopus")
    monkeypatch.setattr(m, "site", lambda *_: "3" * 64)

    # Only fixture owner/path metadata is substituted. Consumption is a real
    # exclusive link, unlink and parent fsync, using local temporary files.
    def bound(path, owner, limit, *, private=False):
        b = path.read_bytes()
        assert 0 < len(b) <= limit
        return b

    monkeypatch.setattr(m, "_bound_bytes", bound)
    root.mkdir(parents=True)
    rel = root.parent
    manifest = rel / "rootfs.manifest.json"
    manifest.write_text('{"fixture":true}')

    def sha(p):
        return hashlib.sha256(p.read_bytes()).hexdigest()

    sig = rel / "sealed.json"
    sig.write_text(json.dumps({"manifest": sha(manifest)}))
    api = ["4" * 64, "sha256:" + "5" * 64]
    (state / "host").mkdir()
    (state / "installed.json").write_text(
        json.dumps(
            {
                "site": {"root": str(state), "lifecycle_profile": "account-purge-v1"},
                "containers": {"api": api},
            }
        )
    )
    (state / "host/binding.json").write_text(
        json.dumps(
            {
                "lifecycle_profile": "account-purge-v1",
                "version": 2,
                "installation_mode": "fresh",
                "api_container_id": api[0],
                "api_image_id": api[1],
            }
        )
    )
    old_sha, active_sha = seal_old(old)
    p = {
        "version": 1,
        "action": "handoff-empty-dev69",
        "host": "vm-octopus",
        "boot_id": "boot",
        "issued_at": 1700000000,
        "expires_at": 1700000300,
        "state": str(state),
        "rootfs": str(root),
        "new_site": "3" * 64,
        "excluded": sorted(m.DENY | {40000, 40001}),
        "controller_sha256": sha(m.CONTROL),
        "manifest_sha256": sha(manifest),
        "seal_sha256": sha(sig),
        "sealed_approval_sha256": old_sha,
        "empty_active_sha256": active_sha,
        "api_container_id": api[0],
        "api_image_id": api[1],
    }
    return permitfile, p, events


def test_approved_once_burns_before_any_probe_and_no_replay(once, monkeypatch):
    permit, row, events = once
    permit.write_text(json.dumps(row))
    consumed = permit.with_suffix(".json.consumed")

    def probe():
        assert not permit.exists() and json.loads(consumed.read_text()) == row
        events.append("probe")

    monkeypatch.setattr(m, "probe", probe)
    m.approved_handoff_once()
    assert (
        events.count("probe") == 1 and json.loads(m.APPROVAL.read_text())["site"] == row["new_site"]
    )
    permit.write_text(json.dumps(row))
    with pytest.raises(FileExistsError):
        m.approved_handoff_once()
    assert events.count("probe") == 1


@pytest.mark.parametrize(
    "key,value",
    [
        ("extra", {}),
        ("version", True),
        ("host", "other"),
        ("boot_id", "stale"),
        ("state", "/another"),
        ("rootfs", "/wrong"),
        ("issued_at", 1700000006),
        ("expires_at", 1700000005),
        ("expires_at", 1700000301),
        ("new_site", "8" * 64),
        ("controller_sha256", "6" * 64),
        ("manifest_sha256", "6" * 64),
        ("seal_sha256", "6" * 64),
        ("sealed_approval_sha256", "6" * 64),
        ("empty_active_sha256", "6" * 64),
        ("api_image_id", "sha256:" + "6" * 64),
        ("api_container_id", "6" * 64),
        ("excluded", [22]),
        ("excluded", sorted(m.DENY)),
    ],
)
def test_wrong_permit_never_probes_or_reissues(once, key, value):
    p, row, events = once
    before = m.APPROVAL.read_bytes(), (m.R / "active.json").read_bytes()
    p.write_text(json.dumps(row | {key: value}))
    with pytest.raises(m.Refused):
        m.approved_handoff_once()
    assert not p.exists() and p.with_suffix(".json.consumed").exists() and "probe" not in events
    assert before == (m.APPROVAL.read_bytes(), (m.R / "active.json").read_bytes())


def test_expired_during_empty_probe_never_seals(once, monkeypatch):
    p, row, _ = once
    before = m.APPROVAL.read_bytes(), (m.R / "active.json").read_bytes()
    p.write_text(json.dumps(row))
    monkeypatch.setattr(m, "probe", lambda: monkeypatch.setattr(m.time, "time", lambda: 1700000301))
    with pytest.raises(m.Refused, match="expired"):
        m.approved_handoff_once()
    assert before == (m.APPROVAL.read_bytes(), (m.R / "active.json").read_bytes())
    assert not p.exists()


def test_malformed_permit_consumed_before_validation(once):
    p, _, events = once
    p.write_bytes(b'{"invalid":1,"invalid":2}')
    with pytest.raises(m.Refused, match="duplicate"):
        m.approved_handoff_once()
    assert not p.exists() and "probe" not in events


def test_sudo_metadata_and_login_scope(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(m, "PROC", tmp_path)
    here = tmp_path / "self"
    here.mkdir()
    (here / "loginuid").write_text("1000")
    cgroup = here / "cgroup"
    cgroup.write_text("0::/user.slice/user-1000.slice/session-754.scope\n")
    monkeypatch.setattr(
        m,
        "os",
        SimpleNamespace(
            getuid=lambda: 0,
            geteuid=lambda: 0,
            getgid=lambda: 0,
            getegid=lambda: 0,
            environ={
                "SUDO_UID": "1000",
                "SUDO_GID": "1000",
                "SUDO_USER": "fixture-admin",
                "SUDO_COMMAND": str(m.CONTROL) + " approved-handoff-once",
            },
        ),
    )
    monkeypatch.setattr(m.pwd, "getpwuid", lambda _: SimpleNamespace(pw_name="fixture-admin"))
    m._sudo_admin()
    cgroup.write_text("0::/user.slice/user-1000.slice/user@1000.service/app.slice/account.service")
    with pytest.raises(m.Refused):
        m._sudo_admin()
    cgroup.write_text("0::/user.slice/user-1000.slice/session-754.scope")
    m.os.environ["SUDO_COMMAND"] = str(m.CONTROL) + " gate approved-handoff-once"
    with pytest.raises(m.Refused):
        m._sudo_admin()


@pytest.mark.parametrize("kind", ["ok", "mode", "hardlink", "symlink", "oversize", "fifo", "owner"])
def test_bounded_descriptor_checks_real_file(tmp_path, monkeypatch, kind):
    # Exercise the true no-follow read at an ordinary fixture UID. Only the root
    # of the path walk is a temporary directory (not /root or an unsafe /tmp ancestor).
    import os
    from types import SimpleNamespace

    path = tmp_path / "permit"
    path.write_bytes(b"{ }")
    path.chmod(0o600)
    if kind == "mode":
        path.chmod(0o644)
    if kind == "hardlink":
        os.link(path, tmp_path / "other")
    if kind == "symlink":
        link = tmp_path / "link"
        link.symlink_to(path)
        path = link
    if kind == "fifo":
        path = tmp_path / "fifo"
        os.mkfifo(path)
    # Keep the production ancestor requirements: change the leading synthetic
    # path only by safely skipping the independently owned /tmp parents in this fixture.
    real_fstat = os.fstat
    parents = {(p.stat().st_dev, p.stat().st_ino) for p in tmp_path.parents}

    def fstat(fd):
        i = real_fstat(fd)
        if (i.st_dev, i.st_ino) in parents:
            return SimpleNamespace(st_uid=0, st_mode=0o40755)
        return i

    monkeypatch.setattr(m.os, "fstat", fstat)
    if kind == "ok":
        assert m._bound_bytes(path, os.getuid(), 16, private=True) == b"{ }"
    else:
        with pytest.raises((m.Refused, OSError)):
            m._bound_bytes(
                path,
                os.getuid() + int(kind == "owner"),
                1 if kind == "oversize" else 16,
                private=True,
            )


def test_new_dispatch_takes_no_arguments_no_default_guard_change(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "R", tmp_path)
    monkeypatch.setattr(m, "root_paths", lambda: None)
    monkeypatch.setattr(m.os, "umask", lambda _: 0o077)
    monkeypatch.setenv("SUDO_USER", "fixture")
    calls = []
    monkeypatch.setattr(m, "approved_handoff_once", lambda: calls.append(1))
    m.main(["approved-handoff-once"])
    for wrong in (
        ["approved-handoff-once", "/other"],
        ["handoff-empty-dev69", "/s", "/r", "443", "a" * 64, "b" * 64],
        ["install", "/s", "/r", "443", "8"],
        ["restore"],
        ["gate", "approved-handoff-once", "-"],
    ):
        with pytest.raises(m.Refused):
            m.main(wrong)
    assert calls == [1]
