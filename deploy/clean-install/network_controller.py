#!/usr/bin/python3
"""Root-owned clean-only network control; never reads key/credential files."""

import argparse
import datetime
import fcntl
import hashlib
import ipaddress
import json
import os
import pathlib
import re
import socket
import subprocess
import sys

R = pathlib.Path("/var/lib/ear-c32-clean-network")
C = pathlib.Path("/home/aytony/ear-c32-clean")
TABLE = "ear_c32_clean"


def run(*a, input=None):
    return subprocess.run(a, input=input, text=True, check=True, capture_output=True).stdout


def sha(p):
    return hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()


def save(name, x):
    p = R / name
    t = p.with_suffix(p.suffix + ".tmp")
    t.write_text(json.dumps(x, indent=2) + "\n")
    t.chmod(0o600)
    t.replace(p)


def census():
    rows = []
    host = os.readlink("/proc/1/ns/net")
    for p in pathlib.Path("/proc").glob("[0-9]*"):
        try:
            s = dict(
                line.split(":", 1)
                for line in (p / "status").read_text().splitlines()
                if ":" in line
            )
            if "110000" not in s["Uid"].split():
                continue
            rows.append(
                dict(
                    pid=int(p.name),
                    name=s["Name"].strip(),
                    uid=s["Uid"].split(),
                    netns=os.readlink(p / "ns/net"),
                    hostnet=os.readlink(p / "ns/net") == host,
                    root=os.readlink(p / "root"),
                    cgroup=(p / "cgroup").read_text().strip(),
                    caps=s["CapEff"].strip(),
                    nnp=s.get("NoNewPrivs", "").strip(),
                )
            )
        except (FileNotFoundError, ProcessLookupError):
            pass
    return rows


def assert_host():
    assert os.geteuid() == 0, "requires sudo -n/root"
    assert os.stat("/proc/self/ns/net").st_ino == os.stat("/proc/1/ns/net").st_ino, "not host netns"
    assert os.uname().nodename == "vm-octopus", "wrong host"


def config():
    x = json.loads((C / "host/inventory.json").read_text())["inventory"]
    a = json.loads((C / "host/assembly.json").read_text())
    assert x["api_host_uid"] == 110000
    auth = json.loads((R / "providers.json").read_text())
    assert (
        x["approved_model_base_urls"]
        == auth["approved_base_urls"]
        == ["https://synthetic.invalid:19443/v1", "https://newapi.server.aytony.cn/v1"]
    ), "provider authorization changed"
    assert (
        auth["fixture_ports"] == [19443]
        and auth["upstream_host"] == "newapi.server.aytony.cn"
        and auth["upstream_port"] == 443
    )
    resolved = sorted(
        {v[4][0] for v in socket.getaddrinfo(auth["upstream_host"], 443, type=socket.SOCK_STREAM)}
    )
    assert resolved == auth["upstream_addresses"], (
        "provider DNS changed; review/retest required, no automatic grants"
    )
    assert (
        a["network_ino"] == os.stat("/proc/1/ns/net").st_ino
        and a["network_dev"] == os.stat("/proc/1/ns/net").st_dev
    )
    return dict(
        host_uid=110000,
        netns_inode=a["network_ino"],
        providers=x["approved_model_base_urls"],
        max_lanes=x["max_lanes"],
        storage_socket_root=x["storage_socket_root"],
        provider_authorization_sha256=sha(R / "providers.json"),
    )


def normalize(x, omit_elements=False):
    if isinstance(x, list):
        return [
            normalize(v, omit_elements) for v in x if not (isinstance(v, dict) and "metainfo" in v)
        ]
    if isinstance(x, dict):
        return {
            k: ({} if k == "counter" else normalize(v, omit_elements))
            for k, v in x.items()
            if k not in ("handle", "packets", "bytes") and not (omit_elements and k == "elem")
        }
    return x


def live():
    return json.loads(run("/usr/sbin/nft", "-j", "list", "table", "inet", TABLE))


def ports(x):
    out = {}
    for row in x["nftables"]:
        if "set" in row and row["set"]["name"] in ("storage_ports", "gateway_ports"):
            s = row["set"]
            out[s["name"]] = sorted(s.get("elem", []))
    return out


def provider_sets(x):
    return {
        r["set"]["name"]: sorted(r["set"].get("elem", []))
        for r in x["nftables"]
        if "set" in r and r["set"]["name"] not in ("storage_ports", "gateway_ports")
    }


def expected_provider_sets():
    a = json.loads((R / "providers.json").read_text())
    return {
        "fixture_ports": [19443],
        "upstream4": sorted(
            x for x in a["upstream_addresses"] if ipaddress.ip_address(x).version == 4
        ),
        "upstream6": sorted(
            x for x in a["upstream_addresses"] if ipaddress.ip_address(x).version == 6
        ),
    }


def check_fixture_listener():
    a = json.loads((R / "providers.json").read_text())
    script = pathlib.Path(a["fixture_script"])
    assert sha(script) == a["fixture_script_sha256"], "fixture source drift"
    checked = []
    for line in run("/usr/bin/ss", "-lntpH").splitlines():
        endpoint = line.split()[3]
        if int(endpoint.rsplit(":", 1)[1]) != 19443:
            continue
        assert endpoint == "127.0.0.1:19443", "fixture must bind exact loopback"
        ids = [int(v) for v in re.findall(r"pid=(\d+)", line)]
        assert len(ids) == 1, "fixture owner ambiguous"
        pid = ids[0]
        p = pathlib.Path("/proc") / str(pid)
        status = dict(
            line.split(":", 1) for line in (p / "status").read_text().splitlines() if ":" in line
        )
        assert status["Uid"].split() == status["Gid"].split() == ["1000"] * 4
        argv = (p / "cmdline").read_bytes().split(b"\0")
        argv = [v.decode() for v in argv if v]
        assert argv[1:] == [
            str(script),
            "serve",
            "--root",
            a["fixture_root"],
            "--port",
            "19443",
            "--seconds",
            "900",
        ], "non-fixture process on fixture port"
        state = json.loads((pathlib.Path(a["fixture_root"]) / "listener.json").read_text())
        assert state["pid"] == pid and state["start_ticks"] == (p / "stat").read_text().split()[21]
        checked.append({"pid": pid, "port": 19443, "address": "127.0.0.1"})
    return checked


def nonclean():
    x = json.loads(run("/usr/sbin/nft", "-j", "list", "ruleset"))
    x["nftables"] = [
        r
        for r in x["nftables"]
        if not any(
            isinstance(v, dict)
            and (v.get("table") == TABLE or (k == "table" and v.get("name") == TABLE))
            for k, v in r.items()
        )
    ]
    return normalize(x)


def mapped_process(pid):
    # The reviewed launcher builds a private tmpfs root, not a chroot(rootfs).
    # Prove mounted content by inode and exact current-release executable, never
    # accept a /tmp name, command-line string, or UID alone as ownership evidence.
    try:
        p = pathlib.Path("/proc") / str(pid)
        a = json.loads((C / "host/assembly.json").read_text())
        base = pathlib.Path(a["rootfs"])
        assert (
            base.parent.parent == C
            and base.parent.name.startswith("release-")
            and base.name == "rootfs"
        )

        def identity(path):
            st = path.stat()
            return st.st_dev, st.st_ino, st.st_uid, st.st_gid, st.st_mode

        root = p / "root"
        assert identity(root) != identity(pathlib.Path("/"))
        assert all(identity(root / n) == identity(base / n) for n in ("usr", "opt", "etc"))
        assert identity(p / "exe") == identity(base / "usr/bin/python3")
        status = dict(
            line.split(":", 1) for line in (p / "status").read_text().splitlines() if ":" in line
        )
        assert status["Uid"].split() == status["Gid"].split() == ["110000"] * 4
        assert not status["Groups"].split() and status["NoNewPrivs"].strip() == "1"
        assert all(
            int(status[k], 16) == 0 for k in ("CapEff", "CapPrm", "CapBnd", "CapAmb", "CapInh")
        )
        assert os.readlink(p / "ns/net") == os.readlink("/proc/1/ns/net")
        assert os.readlink(p / "ns/pid") != os.readlink("/proc/1/ns/pid")
        assert os.readlink(p / "ns/user") != os.readlink("/proc/1/ns/user")
        for name in ("uid_map", "gid_map"):
            assert [
                list(map(int, line.split())) for line in (p / name).read_text().splitlines()
            ] == [
                [0, 1000, 1],
                [1, 100000, 65536],
            ]
        return True
    except (AssertionError, OSError, ValueError, KeyError):
        return False


def identity_host_storage(pid):
    try:
        p = pathlib.Path("/proc") / str(pid)
        base = pathlib.Path(json.loads((C / "host/assembly.json").read_text())["rootfs"])
        s = dict(
            line.split(":", 1) for line in (p / "status").read_text().splitlines() if ":" in line
        )
        x = (p / "exe").stat()
        y = (base / "usr/bin/python3").stat()
        return (
            s["Uid"].split() == s["Gid"].split() == ["1000"] * 4
            and (x.st_dev, x.st_ino) == (y.st_dev, y.st_ino)
            and s["NoNewPrivs"].strip() == "1"
        )
    except (OSError, ValueError, KeyError):
        return False


def check_listeners(allowed):
    checked = []
    for line in run("/usr/bin/ss", "-lntpH").splitlines():
        endpoint = line.split()[3]
        port = int(endpoint.rsplit(":", 1)[1])
        if port not in allowed:
            continue
        assert endpoint == "127.0.0.1:" + str(port), "allowed port bound beyond exact loopback"
        ids = [int(v) for v in re.findall(r"pid=(\d+)", line)]
        assert ids, "cannot attest allowed listener owner"
        for pid in ids:
            root = os.readlink("/proc/" + str(pid) + "/root")
            exe = os.readlink("/proc/" + str(pid) + "/exe")
            assert mapped_process(pid) or (
                root == "/" and exe.startswith(str(C / "release-")) and identity_host_storage(pid)
            ), "allowed port occupied by non-clean process (including Docker)"
        checked.append(dict(port=port, pids=ids, address="127.0.0.1"))
    return checked


def verify(quiet=False, testing=False):
    assert_host()
    cfg = config()
    st = json.loads((R / "state.json").read_text())
    assert cfg == st["network_config"], "network config changed"
    assert sha(R / "policy.nft") == st["policy_sha256"], "policy file changed"
    x = live()
    assert normalize(x, True) == json.loads((R / "structure.json").read_text()), (
        "live rule structure drift"
    )
    assert ports(x) == st["ports"], "live port set drift"
    assert provider_sets(x) == expected_provider_sets(), "live provider set drift"
    assert nonclean() == json.loads((R / "nonclean.before.json").read_text()), (
        "other host tables changed"
    )
    assert sha("/etc/resolv.conf") == st["resolv_sha256"], "resolver changed"
    rows = census()
    unknown = [r for r in rows if r["hostnet"] and not mapped_process(r["pid"])]
    assert not unknown, "unrelated/unattested host UID110000 process present"
    result = dict(
        schema="ear-clean-network-proof/v1",
        verified_at=datetime.datetime.now(datetime.UTC).isoformat(),
        boot_id=pathlib.Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        host="vm-octopus",
        host_netns=os.readlink("/proc/1/ns/net"),
        selector="host namespace output AND socket uid 110000",
        table="inet " + TABLE,
        network_config=cfg,
        ports=st["ports"],
        policy_sha256=st["policy_sha256"],
        structure_sha256=sha(R / "structure.json"),
        live_rules_sha256=hashlib.sha256(
            json.dumps(normalize(x), sort_keys=True).encode()
        ).hexdigest(),
        assembly_sha256=sha(C / "host/assembly.json"),
        source_manifest_sha256=sha(
            pathlib.Path(json.loads((C / "host/assembly.json").read_text())["rootfs"]).parent
            / "source-manifest.json"
        ),
        uid_census=rows,
        approved_resolvers=["192.168.1.1:53 TCP/UDP ens18", "[fe80::1%ens18]:53 TCP/UDP"],
        provider_addresses=expected_provider_sets(),
        provider_note=(
            "fixture exact loopback19443; approved DNS addresses TCP443 only; "
            "no upstream model requests"
        ),
        other_tables_unchanged=True,
        resolver_unchanged=True,
        default_policy_unchanged=True,
        persistent_boot_install=False,
        scope="OS policy live; not full runtime acceptance",
        integration=(
            "Run verifier before startup and after each exact-port "
            "registration; deployer must enforce this gate; do not trust stale"
            " receipt"
        ),
    )
    result["listeners"] = (
        []
        if testing
        else check_listeners(st["ports"]["storage_ports"] + st["ports"]["gateway_ports"])
    )
    result["fixture_listeners"] = [] if testing else check_fixture_listener()
    result["control_sha256"] = sha(R / "control.py")
    result["backup_sha256"] = sha(R / "before.nft")
    result["tests"] = None
    if (R / "tests.json").exists():
        tests = json.loads((R / "tests.json").read_text())
        result["tests"] = {
            "sha256": sha(R / "tests.json"),
            "all_pass": tests["all_pass"],
            "count": len(tests["results"]),
            "expected_count": tests.get("expected_count"),
            "boot_id": tests.get("boot_id"),
            "verified_at": tests.get("verified_at"),
        }
    result["temporary_test_view"] = testing
    save("proof.json", result)
    if not quiet:
        print(json.dumps(result, indent=2))
    return result


def parse_ports(v):
    a = sorted(set(int(z) for z in v.split(",") if z))
    assert all(
        1024 <= p <= 65535 and p not in (2375, 2376, 18100, 18186, 19443, 31415, 52329, 52330)
        for p in a
    ), "forbidden endpoint"
    assert len(a) <= config()["max_lanes"], "too many ports"
    return a


def set_ports(s, g, testing=False):
    s = sorted(set(s))
    g = sorted(set(g))
    verify(True, testing=testing)
    assert not (set(s) & set(g)), "roles overlap"
    prior = json.loads((R / "state.json").read_text())["ports"]
    if prior == {"storage_ports": s, "gateway_ports": g}:
        return
    # Existing approved clean listeners remain valid; only NEW ports must be free.
    if not testing:
        newports = (set(s) | set(g)) - (set(prior["storage_ports"]) | set(prior["gateway_ports"]))
        text = run("/usr/bin/ss", "-lntpH")
        for line in text.splitlines():
            cols = line.split()
            port = int(cols[3].rsplit(":", 1)[1])
            if port in newports:
                raise AssertionError(
                    "register exact ports BEFORE starting listeners; occupied port " + str(port)
                )
    commands = []
    for name, values in [("storage_ports", s), ("gateway_ports", g)]:
        commands.append("flush set inet " + TABLE + " " + name)
        if values:
            commands.append(
                "add element inet "
                + TABLE
                + " "
                + name
                + " { "
                + ", ".join(map(str, values))
                + " }"
            )
    run("/usr/sbin/nft", "-f", "-", input="\n".join(commands) + "\n")
    st = json.loads((R / "state.json").read_text())
    st["ports"] = {"storage_ports": s, "gateway_ports": g}
    save("state.json", st)
    # Verify before synthetic UID children are started.
    verify(True, testing=testing)


def install():
    assert_host()
    cfg = config()
    found = (
        subprocess.run(
            ["/usr/sbin/nft", "list", "table", "inet", TABLE], capture_output=True
        ).returncode
        == 0
    )
    if found:
        verify(True)
        print("already installed; exact structure verified")
        return
    assert not any(r["hostnet"] for r in census()), "UID110000 already in host namespace"
    save("uid-census.before.json", census())
    save("nonclean.before.json", nonclean())
    run("/usr/sbin/nft", "-c", "-f", str(R / "policy.nft"))
    run("/usr/sbin/nft", "-f", str(R / "policy.nft"))
    save("structure.json", normalize(live(), True))
    save(
        "state.json",
        dict(
            network_config=cfg,
            ports={"storage_ports": [], "gateway_ports": []},
            policy_sha256=sha(R / "policy.nft"),
            resolv_sha256=sha("/etc/resolv.conf"),
        ),
    )
    verify(True)
    print(
        "installed clean-only table; exact local sets empty; exact "
        "provider sets installed; MUST run full current-boot acceptance"
    )


def rollback():
    assert_host()
    if subprocess.run(
        ["/usr/sbin/nft", "list", "table", "inet", TABLE], capture_output=True
    ).returncode:
        print("already absent")
        return
    assert not any(r["hostnet"] for r in census()), (
        "refuse rollback while mapped host processes live"
    )
    assert normalize(live(), True) == json.loads((R / "structure.json").read_text()), (
        "foreign table drift; manual review required"
    )
    run("/usr/sbin/nft", "delete", "table", "inet", TABLE)
    assert nonclean() == json.loads((R / "nonclean.before.json").read_text())
    print("removed only inet ear_c32_clean; other tables preserved")


if __name__ == "__main__":
    os.umask(0o077)
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["install", "verify", "gate", "set-local", "rollback"])
    p.add_argument("--storage", default="")
    p.add_argument("--gateway", default="")
    a = p.parse_args()
    try:
        assert_host()
        with open(R / "control.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if a.action == "install":
                install()
            elif a.action == "verify":
                verify()
            elif a.action == "gate":
                result = verify(True)
                tests = json.loads((R / "tests.json").read_text())
                assert (
                    tests["all_pass"] and len(tests["results"]) == tests["expected_count"] == 30
                ), "complete synthetic proof required"
                assert tests["test_sha256"] == sha(R / "test_network.py") and tests[
                    "provider_probe_sha256"
                ] == sha(R / "provider_rule_probe.py"), "test source drift"
                assert tests["control_sha256"] == sha(R / "control.py") and tests[
                    "provider_authorization_sha256"
                ] == sha(R / "providers.json"), "controller/provider proof drift"
                assert (
                    tests["boot_id"] == result["boot_id"]
                    and tests["policy_sha256"] == result["policy_sha256"]
                ), "stale proof; rerun synthetic acceptance before any helpers"
                assert result["ports"] == {
                    "storage_ports": parse_ports(a.storage),
                    "gateway_ports": parse_ports(a.gateway),
                }, "caller expected port set mismatch"
                print(json.dumps(result, indent=2))
            elif a.action == "set-local":
                set_ports(parse_ports(a.storage), parse_ports(a.gateway))
                print("exact local sets registered; re-run verify after deployment")
            else:
                rollback()
    except Exception as e:
        print("FAIL CLOSED: " + str(e), file=sys.stderr)
        sys.exit(1)
