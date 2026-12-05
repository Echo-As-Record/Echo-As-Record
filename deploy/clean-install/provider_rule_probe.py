#!/usr/bin/python3
"""Actual nft packet matching in a NEW disconnected network namespace.
The original authorized IPs/rules stay exact. ens18 is a dummy device here;
no upstream connection or packet can escape this namespace. Counters prove
permit/deny selection, NOT provider availability or TLS success.
"""

import ipaddress
import json
import pathlib
import subprocess

R = pathlib.Path("/var/lib/ear-c32-clean-network")


def run(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout


run("/usr/sbin/ip", "link", "set", "lo", "up")
run("/usr/sbin/ip", "link", "add", "ens18", "type", "dummy")
run("/usr/sbin/ip", "link", "set", "ens18", "up")
run("/usr/sbin/ip", "addr", "add", "192.0.2.2/32", "dev", "ens18")
run("/usr/sbin/ip", "-6", "addr", "add", "2001:db8:aaaa::2/64", "dev", "ens18", "nodad")
run("/usr/sbin/nft", "-f", str(R / "policy.nft"))
addresses = json.loads((R / "providers.json").read_text())["upstream_addresses"]
for address in [*addresses, "198.51.100.1"]:
    version = ipaddress.ip_address(address).version
    run(
        "/usr/sbin/ip",
        "-" + str(version),
        "route",
        "add",
        address + ("/32" if version == 4 else "/128"),
        "dev",
        "ens18",
    )


def counters():
    values = json.loads(run("/usr/sbin/nft", "-j", "list", "table", "inet", "ear_c32_clean"))
    return {
        r["rule"].get("comment", ""): sum(
            e.get("counter", {}).get("packets", 0) for e in r["rule"]["expr"]
        )
        for r in values["nftables"]
        if "rule" in r
    }


code = """import socket,sys
s=socket.socket(socket.AF_INET6 if ':' in sys.argv[1] else socket.AF_INET);s.settimeout(.25)
try:s.connect((sys.argv[1],int(sys.argv[2])))
except OSError:pass
s.close()
"""
results = []
for name, port, addrs, expected in [
    ("approved upstream exact 443 rule", 443, addresses, "approved upstream"),
    ("approved upstream other port denied", 444, addresses, "deny other TCP"),
    ("unapproved HTTPS denied in isolated namespace", 443, ["198.51.100.1"], "deny other TCP"),
]:
    ok = True
    for address in addrs:
        before = counters()
        run(
            "/usr/bin/setpriv",
            "--reuid=110000",
            "--regid=110000",
            "--clear-groups",
            "--no-new-privs",
            "/usr/bin/python3",
            "-c",
            code,
            address,
            str(port),
        )
        after = counters()
        ok &= any(after[k] > before[k] for k in after if expected in k)
    results.append(
        {
            "name": name,
            "pass_": bool(ok),
            "scope": (
                "actual packet counter in disconnected dummy-interface namespace; "
                "no external request"
            ),
        }
    )
print(json.dumps(results))
