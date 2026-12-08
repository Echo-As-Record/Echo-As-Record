"""No host firewall or sudo calls. Kernel case is opt-in and namespace-only."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import fresh_network as m

A = "a" * 24
B = "b" * 24
SITE = "4" * 64
RAW = f"{A}:40000:40001:40002"


@pytest.mark.parametrize(
    "raw",
    [
        "invalid",
        " " + RAW,
        RAW + ",",
        RAW + "," + RAW,
        RAW.replace("40000", "04000"),
        RAW.replace("40001", "2375"),
        RAW.replace("40001", "52329"),
        RAW.replace("40001", "40000"),
        RAW + "," + f"{B}:40003:40004:40000",
        RAW.replace("40000", "65536"),
        RAW.replace("40002", "40000;"),
        RAW.replace("40001", "45111"),
    ],
)
def test_reject_unsafe_dynamic_arguments(raw):
    with pytest.raises(m.Refused):
        m.parse_lanes(raw, m.DENY | {45111}, 3)


def test_no_count_quota_only_for_explicit_independent_approval():
    claims = [f"{i:024x}:{10000 + 3 * i}:{10001 + 3 * i}:{10002 + 3 * i}" for i in range(1800)]
    raw = ",".join(claims)
    assert len(raw) > 4096
    assert len(m.parse_lanes(raw, set(), "unlimited")) == len(claims)
    with pytest.raises(m.Refused, match="lane count"):
        m.parse_lanes(raw, set(), 8)
    with pytest.raises(m.Refused, match="overlapping"):
        m.parse_lanes(raw + "," + f"{9999:024x}:16000:16001:10000", set(), "unlimited")
    for invalid in (None, 0, 17, True, "8", "UNLIMITED"):
        with pytest.raises(m.Refused):
            m.parse_lanes("-", set(), invalid)


def test_rerun_requires_same_scope_and_boot_approval(tmp_path, monkeypatch):
    approval = tmp_path / "boot.json"
    monkeypatch.setattr(m, "APPROVAL", approval)
    rootfs = tmp_path / "rootfs"
    st = dict(
        state=str(tmp_path),
        rootfs=str(rootfs),
        excluded=sorted(m.DENY | {45111}),
        limit=8,
        site=SITE,
        others={},
        controller="controller",
        pins={},
    )
    m.match_enrollment(st, tmp_path, rootfs, {45111}, 8)
    with pytest.raises(m.Refused, match="settings changed"):
        m.match_enrollment(st, tmp_path, rootfs, {45111}, "unlimited")
    with pytest.raises(m.Refused, match="settings changed"):
        m.match_enrollment(st, tmp_path, rootfs, {45111, 45112}, 8)
    approval.write_text(json.dumps(m.enrollment(st)))
    m.match_enrollment(st, tmp_path, rootfs, {45111}, 8)
    approval.write_text(json.dumps(m.enrollment(st) | {"controller": "old"}))
    with pytest.raises(m.Refused, match="approval mismatch"):
        m.match_enrollment(st, tmp_path, rootfs, {45111}, 8)


def test_exact_role_projection_and_canonical_generation(tmp_path):
    rows = m.parse_lanes(RAW, m.DENY, 1)
    assert m.endpoints(rows) == {40000: ("storage", A), 40001: ("gateway", A)}
    assert m.parse_lanes("-", m.DENY, 1) == {}
    directories = [tmp_path / n for n in ("lanes", "other", "python", "python.new")]
    for d in directories:
        d.mkdir()
    lanes, other, p, new = directories
    assert len({m.site(lanes, p), m.site(other, p), m.site(lanes, new)}) == 3


@pytest.fixture
def registered(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "R", tmp_path)
    monkeypatch.setattr(m, "identity", lambda p: ["test-netns"])
    st = dict(
        site=SITE,
        lanes={},
        excluded=sorted(m.DENY),
        limit=4,
        pins={},
        boot=m.boot(),
        netns=m.identity(m.PROC / "1/ns/net"),
        shape="owned",
    )
    monkeypatch.setattr(m, "table_view", lambda: ("owned", {}))
    m.save(st)
    events = []
    monkeypatch.setattr(m, "check", lambda st: events.append(("check", st["lanes"].copy())))
    monkeypatch.setattr(m, "replace_ports", lambda rows: events.append(("replace", rows.copy())))
    monkeypatch.setattr(m, "check_listeners", lambda *a: events.append(("listeners", a[:2])))
    return events


def test_mutation_is_followed_by_kernel_readback(registered):
    m.dynamic("set-local", SITE, RAW)
    assert [e[0] for e in registered] == ["check", "listeners", "replace", "check"]
    assert registered[-1][1] == {A: [40000, 40001, 40002]}
    m.dynamic("gate", SITE, RAW)
    with pytest.raises(m.Refused):
        m.dynamic("gate", SITE, "-")
    with pytest.raises(m.Refused):
        m.dynamic("set-local", SITE, RAW.replace("40001", "40100"))
    assert sum(e[0] == "replace" for e in registered) == 1


def test_other_generation_cannot_alter_registered_sets(registered):
    with pytest.raises(m.Refused):
        m.dynamic("set-local", "5" * 64, RAW)
    assert not registered


def test_readback_failure_revokes_and_does_not_publish(registered, monkeypatch):
    def check(st):
        if st["lanes"]:
            raise m.Refused("drift")

    monkeypatch.setattr(m, "check", check)
    with pytest.raises(m.Refused):
        m.dynamic("set-local", SITE, RAW)
    assert registered[-1] == ("replace", {})
    assert json.loads((m.R / "active.json").read_bytes())["quarantined"] is True
    with pytest.raises(m.Refused, match="quarantined"):
        m.dynamic("gate", SITE, RAW)


@pytest.mark.parametrize(
    "listener", ['127.0.0.1:40000 users:(("python",pid=2,fd=1))', "0.0.0.0:40001", "[::]:40001"]
)
def test_new_ports_must_be_unoccupied(monkeypatch, listener):
    monkeypatch.setattr(m, "run", lambda *a: "LISTEN 0 1 " + listener)
    with pytest.raises(m.Refused):
        m.check_listeners({A: [40000, 40001, 40002]}, {}, {})


def test_foreign_unit_on_existing_port_denied(monkeypatch, tmp_path):
    monkeypatch.setattr(
        m, "run", lambda *a: 'LISTEN 0 1 127.0.0.1:40001 *:* users:(("python",pid=42,fd=1))'
    )
    monkeypatch.setattr(m, "PROC", tmp_path)
    (tmp_path / "42").mkdir()
    (tmp_path / "42/cgroup").write_text(
        "0::/user.slice/user-1000.slice/app.slice/foreign.service\n"
    )
    rows = {A: [40000, 40001, 40002]}
    with pytest.raises(m.Refused, match="unit"):
        m.check_listeners(rows, rows, {})


def test_planned_services_can_bind_then_pass_role_checks(monkeypatch, tmp_path):
    rows = {A: [40000, 40001, 40002]}
    monkeypatch.setattr(m, "run", lambda *a: "")
    m.check_listeners(rows, {}, {})  # register only while both ports are free
    monkeypatch.setattr(m, "PROC", tmp_path)
    for pid, role in [("81", "storage"), ("82", "gateway")]:
        proc = tmp_path / pid
        proc.mkdir()
        (proc / "cgroup").write_text(
            f"0::/user.slice/user-1000.slice/app.slice/ear_c32_{A}_{role}.service\n"
        )
        (proc / "status").write_text(
            "Uid: 1000 1000 1000 1000\nGid: 1000 1000 1000 1000\nNoNewPrivs: 1\n"
        )
    (tmp_path / "81/root").symlink_to("/")
    (tmp_path / "81/exe").touch()
    pinned = {"usr/bin/python3": m.identity(tmp_path / "81/exe")}
    monkeypatch.setattr(m, "hostnet", lambda proc: True)
    attest = []
    monkeypatch.setattr(m, "mapped", lambda p, s, pins: attest.append((p.name, pins)))
    monkeypatch.setattr(
        m,
        "run",
        lambda *a: "\n".join(
            f'LISTEN 0 1 127.0.0.1:{port} 0.0.0.0:* users:(("python",pid={pid},fd=5))'
            for pid, port in [(81, 40000), (82, 40001)]
        ),
    )
    m.check_listeners(rows, rows, pinned)
    assert attest == [("82", pinned)]


def test_boot_approval_omits_openings_and_stale_proof(monkeypatch, tmp_path):
    monkeypatch.setattr(m, "R", tmp_path)
    monkeypatch.setattr(m, "APPROVAL", tmp_path / "approval.json")
    monkeypatch.setattr(m, "census", lambda: None)
    monkeypatch.setattr(m, "check", lambda st: None)
    st = dict(
        state="/home/u/site",
        rootfs="/home/u/site/release/rootfs",
        pins={},
        site=SITE,
        excluded=[2375],
        limit=8,
        others="rules",
        controller="code",
        lanes={},
        netns="old",
        boot="old",
        shape="old",
    )
    m.save(st)
    m.seal_boot()
    approved = json.loads(m.APPROVAL.read_bytes())
    assert approved == m.enrollment(st)
    assert not {"boot", "lanes", "shape", "netns"} & approved.keys()
    with pytest.raises(FileExistsError):
        m.seal_boot()
    m.save(st | {"lanes": {A: [40000, 40001, 40002]}})
    with pytest.raises(m.Refused, match="seal before"):
        m.seal_boot()


def test_stale_boot_enrollment_fails_before_nft(monkeypatch, tmp_path):
    monkeypatch.setattr(m, "R", tmp_path)
    monkeypatch.setattr(m, "pins", lambda *a: {"usr": "different"})
    monkeypatch.setattr(m, "census", lambda: None)
    monkeypatch.setattr(m, "other_tables", lambda: "digest")
    monkeypatch.setattr(m, "identity", lambda p: ["test-netns"])
    monkeypatch.setattr(m, "site", lambda *a: SITE)
    monkeypatch.setattr(m, "CONTROL", Path(__file__))
    monkeypatch.setattr(m, "run", lambda *a, **kw: pytest.fail("no mutation before approval match"))
    with pytest.raises(m.Refused, match="approval mismatch"):
        m.install(tmp_path, tmp_path / "rootfs", {5432}, 8, approved={"pins": {"usr": "old"}})


def test_other_table_fingerprint_scope(monkeypatch):
    def table(family, name):
        return {"table": {"family": family, "name": name}}

    old = [table("inet", m.RETIRED), {"rule": {"family": "inet", "table": m.RETIRED}}]
    quota = {"quota": {"family": "inet", "table": "keep", "bytes": 2048}}
    counter = {"counter": {"bytes": 7, "packets": 1}}
    keep = [
        table("ip", m.RETIRED),
        table("inet", "keep"),
        quota,
        {"rule": {"family": "inet", "table": "keep", "expr": [counter]}},
    ]
    rows = [*old, *keep, table("inet", m.TABLE)]
    monkeypatch.setattr(m, "run", lambda *a: json.dumps({"nftables": rows}))
    baseline = m.other_tables(before_replacement=True)
    assert baseline != m.other_tables()
    rows[:2] = []
    assert m.other_tables() == baseline
    counter["counter"]["bytes"] += 100
    assert m.other_tables() == baseline
    quota["quota"]["bytes"] += 1
    assert m.other_tables() != baseline
    quota["quota"]["bytes"] -= 1
    rows.remove(keep[0])  # ip ear_c32_clean is unrelated, even with the same name.
    assert m.other_tables() != baseline


@pytest.mark.parametrize("value", ["", "A" * 64, "0" * 63, "0" * 65, "0" * 64 + "\n"])
def test_invalid_retirement_hash_never_reads_kernel(monkeypatch, value):
    monkeypatch.setattr(m.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected nft"))
    with pytest.raises(m.Refused, match="SHA-256"):
        m.verify_retired(value)


def test_opt_in_can_only_dispatch_independent_root_install(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "R", tmp_path)
    monkeypatch.setattr(m, "root_paths", lambda: None)
    monkeypatch.setattr(m.os, "umask", lambda mode: 0o077)
    monkeypatch.delenv("SUDO_USER", raising=False)
    calls = []
    monkeypatch.setattr(m, "install", lambda *a, **kw: calls.append(kw))
    opts = [m.REPLACE_FLAG, "a" * 64]
    base = ["/state", "/state/rootfs", "443", "8"]
    for action in ("restore", "seal-boot", "set-local", "gate", "verify-enrollment"):
        with pytest.raises(m.Refused):
            m.main([action, *base, *opts])
    for extra in ([m.REPLACE_FLAG], ["--replace-other-table", "a" * 64], [*opts, "extra"]):
        with pytest.raises(m.Refused):
            m.main(["install", *base, *extra])
    assert not calls
    m.main(["install", *base])
    m.main(["install", *base, *opts])
    assert calls == [{"replace_sha256": None}, {"replace_sha256": "a" * 64}]
    monkeypatch.setenv("SUDO_USER", "operator")
    with pytest.raises(m.Refused, match="independent root session"):
        m.main(["install", *base, *opts])
    assert len(calls) == 2


def test_retirement_uses_exact_stateless_bytes(monkeypatch):
    raw = b"table inet ear_c32_clean {\n}\n"

    def cmd(argv, **kwargs):
        assert argv == [m.NFT, "-s", "list", "table", "inet", m.RETIRED]
        assert kwargs["env"] == {"LC_ALL": "C"} and kwargs["check"]
        return SimpleNamespace(stdout=raw)

    monkeypatch.setattr(m.subprocess, "run", cmd)
    m.verify_retired(m.hashlib.sha256(raw).hexdigest())
    with pytest.raises(m.Refused, match="mismatch"):
        m.verify_retired(m.hashlib.sha256(raw.rstrip()).hexdigest())


@pytest.mark.parametrize(
    "outcome",
    [
        "ok",
        "default",
        "digest-changed",
        "pre-drift",
        "post-drift",
        "probe-failure",
        "active",
        "boot",
    ],
)
def test_install_atomic_retirement(monkeypatch, tmp_path, outcome):
    monkeypatch.setattr(m, "R", tmp_path)
    monkeypatch.setattr(m, "APPROVAL", tmp_path / "approval")
    monkeypatch.setattr(m, "CONTROL", Path(__file__))
    monkeypatch.setattr(m, "pins", lambda *a: {})
    monkeypatch.setattr(m, "identity", lambda *a: [])
    monkeypatch.setattr(m, "site", lambda *a: SITE)
    monkeypatch.setattr(m, "census", lambda *a: None)
    events = []

    def verify(h):
        assert h == "a" * 64
        if outcome == "digest-changed" and "digest" in events:
            raise m.Refused("mismatch")
        events.append("digest")

    monkeypatch.setattr(m, "verify_retired", verify)

    def other(*, before_replacement=False):
        events.append("pre" if before_replacement else "post")
        return (
            "changed"
            if (outcome == "post-drift" and not before_replacement)
            or (outcome == "pre-drift" and events.count("pre") == 2)
            else "baseline"
        )

    monkeypatch.setattr(m, "other_tables", other)

    def run(*argv, data):
        assert argv in ((m.NFT, "-c", "-f", "-"), (m.NFT, "-f", "-"))
        assert data == m.POLICY + (
            "" if outcome == "default" else "delete table inet ear_c32_clean\n"
        )
        events.append("check-batch" if "-c" in argv else "commit-batch")

    def probe():
        if outcome == "probe-failure":
            raise m.Refused("probe")

    monkeypatch.setattr(m, "run", run)
    monkeypatch.setattr(m, "table_view", lambda: ("shape", dict(storage=[], gateway=[])))
    monkeypatch.setattr(m, "probe", probe)
    monkeypatch.setattr(m, "check", lambda st: None)
    if outcome == "active":
        (tmp_path / "active.json").write_text("existing")
    if outcome == "boot":
        m.APPROVAL.touch()

    def install():
        m.install(
            tmp_path,
            tmp_path / "rootfs",
            set(),
            8,
            replace_sha256=None if outcome == "default" else "a" * 64,
        )

    if outcome in ("ok", "default"):
        install()
        receipt = json.loads((tmp_path / "active.json").read_bytes())
        assert receipt["others"] == "baseline"
        assert events.count("commit-batch") == 1
        if outcome == "ok":
            assert events == [
                "digest",
                "pre",
                "check-batch",
                "pre",
                "digest",
                "commit-batch",
                "post",
            ]
            assert receipt["replaced_ear_c32_clean_sha256"] == "a" * 64
            assert "replaced_ear_c32_clean_sha256" not in m.enrollment(receipt)
        else:
            assert "digest" not in events and "pre" not in events
    else:
        with pytest.raises(m.Refused):
            install()
        assert events.count("commit-batch") == int(outcome in ("post-drift", "probe-failure"))
        if outcome == "active":
            assert (tmp_path / "active.json").read_text() == "existing"
        else:
            assert not (tmp_path / "active.json").exists()


def test_nonnumeric_kernel_elements_fail_closed(monkeypatch):
    monkeypatch.setattr(
        m,
        "run",
        lambda *args: json.dumps(
            {
                "nftables": [
                    {"set": {"name": "storage", "elem": [{"range": [40001, 40004]}]}},
                    {"set": {"name": "gateway"}},
                ]
            }
        ),
    )
    with pytest.raises(m.Refused):
        m.table_view()


def test_denies_drift_before_register(registered, monkeypatch):
    monkeypatch.setattr(m, "table_view", lambda: ("foreign", {}))
    monkeypatch.setattr(m, "check", lambda st: (_ for _ in ()).throw(m.Refused("drift")))
    with pytest.raises(m.Refused, match="drift"):
        m.dynamic("set-local", SITE, RAW)
    assert not registered


def test_pins_reject_unrelated_state_and_symlinks(tmp_path, monkeypatch):
    monkeypatch.setattr(m.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir=str(tmp_path)))
    state = tmp_path / "generation"
    rootfs = state / "release/rootfs"
    (state / "host/lanes").mkdir(parents=True, mode=0o700)
    state.chmod(0o700)
    for part in ("usr/bin", "etc", "opt"):
        (rootfs / part).mkdir(parents=True)
    (rootfs / "usr/bin/python3").touch()
    # Simulate just the fixed C32 ownership for portable root CI runs.
    if os.getuid() != 1000 or os.getgid() != 1000:
        pytest.skip("stock host profile pins UID/GID 1000")
    assert m.pins(state, rootfs)["usr/bin/python3"] == m.identity(rootfs / "usr/bin/python3")
    with pytest.raises(m.Refused):
        m.pins(state, state.parent / "other/rootfs")
    (state / "link").symlink_to(rootfs.parent, target_is_directory=True)
    with pytest.raises(m.Refused):
        m.pins(state, state / "link/rootfs")


@pytest.mark.skipif(
    os.getenv("EAR_FRESH_NETNS_TEST") != "1", reason="opt-in local disconnected netns"
)
def test_namespace_kernel_policy():
    # Kernel integration: private user, net namespaces; no sudo, no Docker,
    # never use host nft even if unshare fails. Map host 110000 to ns UID10001.
    script = """import os,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1]);import fresh_network as m
assert os.readlink('/proc/self/ns/net') != sys.argv[2]
assert os.readlink('/proc/self/ns/user') != sys.argv[3]
m.run('/usr/sbin/ip','link','set','lo','up')
m.UID=10001
m.POLICY=m.POLICY.replace('meta skuid 110000 ', 'meta skuid 10001 ')
policy=m.POLICY
m.run(m.NFT,'add','table','ip',m.RETIRED)
m.run(m.NFT,'add','table','inet','ear_fresh_web_origin')
other=m.other_tables()
# If the retiring table disappears, the failed batch cannot leave even its CREATE behind.
try:m.run(m.NFT,'-f','-',data=policy+'delete table inet ear_c32_clean\\n')
except m.subprocess.CalledProcessError:pass
else:raise AssertionError('missing retiring table must refuse the entire batch')
tables=m.run(m.NFT,'list','tables');assert m.TABLE not in tables and m.other_tables()==other
m.run(m.NFT,'add','table','inet',m.RETIRED)
hook='{ type filter hook output priority filter + 10; policy accept; }'
m.run(m.NFT,'add','chain','inet',m.RETIRED,'output',hook)
m.run(m.NFT,'add','rule','inet',m.RETIRED,'output','meta','skuid','10001','counter','reject')
old=m.subprocess.check_output([m.NFT,'-s','list','table','inet',m.RETIRED],env={'LC_ALL':'C'})
reviewed=m.hashlib.sha256(old).hexdigest()
assert m.other_tables(before_replacement=True)==other and m.other_tables()!=other
# Exercise the real install, netlink transaction, legacy hash and packet probes; only
# substitute host pins/process attestation (namespace root has no view of host PID 1).
with m.tempfile.TemporaryDirectory() as scratch:
 m.R=Path(scratch);m.APPROVAL=m.R/'approval';m.CONTROL=Path(m.__file__)
 m.pins=lambda *a:{};m.site=lambda *a:'a'*64;m.census=lambda *a:None;m.identity=lambda *a:[]
 try:m.install(m.R,m.R/'rootfs',set(),8,replace_sha256='0'*64)
 except m.Refused:pass
 else:raise AssertionError('digest mismatch must refuse')
 m.verify_retired(reviewed);assert not (m.R/'active.json').exists()
 m.install(m.R,m.R/'rootfs',set(),8,replace_sha256=reviewed)
 assert m.json.loads((m.R/'active.json').read_bytes())['others']==m.other_tables()==other
shape,empty=m.table_view(); assert empty=={'storage':[],'gateway':[]}
m.probe();assert m.table_view()==(shape,empty)
rows={'a'*24:[40111,40112,40113]};m.replace_ports(rows)
assert m.table_view()==(shape,{'storage':[40111],'gateway':[40112]}); assert other==m.other_tables()
try:m.run(m.NFT,'-f','-',data=policy)
except m.subprocess.CalledProcessError:pass
else:raise AssertionError('must refuse existing table')
m.replace_ports({})
m.run(m.NFT,'add','table','inet','retained')
hook='{ type filter hook output priority filter; policy accept; }'
m.run(m.NFT,'add','chain','inet','retained','output',hook)
m.run(m.NFT,'add','rule','inet','retained','output','meta','skuid','10001','reject')
changed=m.other_tables();assert changed!=other
try:m.probe()
except m.subprocess.CalledProcessError:pass
else:raise AssertionError('retained deny must block live positive probe')
assert m.table_view()==(shape,empty) and m.other_tables()==changed
"""
    subprocess.run(
        [
            "/usr/bin/unshare",
            "--user",
            "--map-auto",
            "--map-root-user",
            "--net",
            "--",
            "/usr/bin/python3",
            "-I",
            "-B",
            "-c",
            script,
            str(Path(__file__).parent.resolve()),
            os.readlink("/proc/self/ns/net"),
            os.readlink("/proc/self/ns/user"),
        ],
        check=True,
        timeout=25,
    )
