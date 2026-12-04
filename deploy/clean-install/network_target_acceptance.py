#!/usr/bin/python3
import json
import pathlib
import socket
import subprocess
import threading

import control as c

R = c.R
results = []
servers = []
CLIENT = r"""
import socket,sys,json,os
family=int(sys.argv[1]);kind=int(sys.argv[2]);addr=sys.argv[3];port=int(sys.argv[4]);mode=sys.argv[5]
s=socket.socket(family,kind);s.settimeout(1.2)
r={'uid':os.getuid(),'netns':os.readlink('/proc/self/ns/net'),'ok':False,'errno':None}
try:
 target=(addr,port)
 if '%' in addr:
  host,iface=addr.split('%',1);target=(host,port,0,socket.if_nametoindex(iface))
 s.connect(target)
 if mode=='dns':
  q=b'\x4e\x43\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00'+b'\x09synthetic\x07invalid\x00\x00\x01\x00\x01'
  if kind==socket.SOCK_STREAM:q=len(q).to_bytes(2,'big')+q
  s.sendall(q);data=s.recv(1024);r['ok']=len(data)>12;r['bytes']=len(data)
 elif mode=='connect':r['ok']=True
 else:s.sendall(b'clean-network-synthetic');r['ok']=s.recv(128)==b'clean-network-synthetic'
except OSError as e:r['errno']=e.errno;r['error_type']=type(e).__name__
print(json.dumps(r))
"""


def probe(name, addr, port, kind=socket.SOCK_STREAM, uid=110000, mode="echo", expect=False):
    family = socket.AF_INET6 if ":" in addr else socket.AF_INET
    cmd = [
        "/usr/bin/setpriv",
        "--reuid=" + str(uid),
        "--regid=" + str(uid),
        "--clear-groups",
        "--no-new-privs",
        "/usr/bin/python3",
        "-c",
        CLIENT,
        str(family),
        str(kind),
        addr,
        str(port),
        mode,
    ]
    r = json.loads(c.run(*cmd))
    r.update(
        name=name,
        address=addr,
        port=port,
        protocol="TCP" if kind == 1 else "UDP",
        expected=expect,
        pass_=r["ok"] == expect,
    )
    results.append(r)
    print(name, r["ok"], r.get("errno"), flush=True)
    return r


class Echo:
    def __init__(self, addr="127.0.0.1", kind=socket.SOCK_STREAM, port=0):
        self.s = socket.socket(socket.AF_INET6 if ":" in addr else socket.AF_INET, kind)
        if ":" in addr:
            self.s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        self.s.bind((addr, port))
        self.port = self.s.getsockname()[1]
        self.kind = kind
        self.got = 0
        self.stop = False
        self.s.settimeout(0.1)
        if kind == socket.SOCK_STREAM:
            self.s.listen(10)
        self.t = threading.Thread(target=self.loop, daemon=True)
        self.t.start()
        servers.append(self)

    def loop(self):
        while not self.stop:
            try:
                if self.kind == socket.SOCK_DGRAM:
                    data, addr = self.s.recvfrom(1024)
                    self.got += 1
                    self.s.sendto(data, addr)
                else:
                    s, _ = self.s.accept()
                    s.settimeout(0.2)
                    with s:
                        try:
                            data = s.recv(1024)
                            if data:
                                self.got += 1
                                s.sendall(data)
                        except OSError:
                            pass
            except OSError:
                pass

    def close(self):
        self.stop = True
        self.s.close()
        self.t.join(1)


def counters():
    out = {}
    for x in c.live()["nftables"]:
        if "rule" in x:
            r = x["rule"]
            n = sum(e.get("counter", {}).get("packets", 0) for e in r["expr"])
            out[r.get("comment", "")] = n
    return out


c.assert_host()
with open(R / "control.lock", "a") as lock:
    c.fcntl.flock(lock, c.fcntl.LOCK_EX)
    initial = c.verify(True)
    assert not any(r["hostnet"] for r in c.census()), "test refuses live mapped host helpers"
    assert initial["ports"] == {"storage_ports": [], "gateway_ports": []}, (
        "test refuses registered runtime endpoints"
    )
    baseline = counters()
    completed = False
    try:
        allowed = Echo()
        blocked = Echo()
        lan = Echo("192.168.1.2", port=allowed.port)
        v6 = Echo("::1")
        udp = Echo(kind=socket.SOCK_DGRAM)
        udp6 = Echo("::1", socket.SOCK_DGRAM)
        # A temporary synthetic Gateway slot; no runtime/lane is started.
        reserve = socket.socket()
        reserve.bind(("127.0.0.1", 0))
        gwport = reserve.getsockname()[1]
        reserve.close()
        c.set_ports([allowed.port], [gwport], testing=True)
        try:
            c.verify(True)
            owner_rejected = False
        except AssertionError as e:
            owner_rejected = "non-clean process" in str(e)
        results.append(
            dict(
                name="runtime gate rejects non-clean listener on approved port",
                pass_=owner_rejected,
            )
        )
        probe("mapped-host exact Storage allow", "127.0.0.1", allowed.port, expect=True)
        probe("mapped-host arbitrary local Docker-equivalent deny", "127.0.0.1", blocked.port)
        probe(
            "other host UID same denied endpoint unaffected",
            "127.0.0.1",
            blocked.port,
            uid=1000,
            expect=True,
        )
        probe("allowed port nonloopback destination deny", "192.168.1.2", allowed.port)
        probe("IPv6 arbitrary loopback deny", "::1", v6.port)
        probe("IPv4 arbitrary UDP deny", "127.0.0.1", udp.port, kind=socket.SOCK_DGRAM)
        probe("IPv6 arbitrary UDP deny", "::1", udp6.port, kind=socket.SOCK_DGRAM)
        for p in (2375, 2376):
            e = Echo(port=p)
            probe("synthetic Docker conventional TCP " + str(p), "127.0.0.1", p)
            assert e.got == 0
        probe(
            "unapproved HTTPS documentation destination deny", "198.51.100.1", 443, mode="connect"
        )
        probe(
            "unapproved DNS documentation destination deny",
            "198.51.100.1",
            53,
            kind=socket.SOCK_DGRAM,
        )
        probe(
            "unapproved UDP QUIC documentation destination deny",
            "198.51.100.1",
            443,
            kind=socket.SOCK_DGRAM,
        )
        # Gateway server creates its socket after dropping to UID110000.
        gateway = r"""
import socket,sys
s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(('127.0.0.1',int(sys.argv[1])));s.listen(1);print('ready',flush=True)
for _ in range(2):
 c,_=s.accept();data=c.recv(128);c.sendall(data);c.close()
s.close()
"""
        gp = subprocess.Popen(
            [
                "/usr/bin/setpriv",
                "--reuid=110000",
                "--regid=110000",
                "--clear-groups",
                "--no-new-privs",
                "/usr/bin/python3",
                "-c",
                gateway,
                str(gwport),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert gp.stdout.readline().strip() == "ready"
        probe("mapped-host exact Gateway allow", "127.0.0.1", gwport, expect=True)
        probe(
            "Gateway loopback established replies work", "127.0.0.1", gwport, uid=1000, expect=True
        )
        gp.wait(timeout=3)
        assert gp.returncode == 0
        # Establish an allowed connection, then revoke only its exact endpoint.
        hold = r"""
import socket,sys,json
s=socket.socket();s.settimeout(1);s.connect(('127.0.0.1',int(sys.argv[1])));print('ready',flush=True);input()
r={'ok':False}
try:s.sendall(b'clean-network-synthetic');r['ok']=s.recv(128)==b'clean-network-synthetic'
except OSError as e:r['errno']=e.errno
print(json.dumps(r),flush=True)
"""
        # Hold a real accepted socket open, avoiding Echo timeout.
        hs = socket.socket()
        hs.bind(("127.0.0.1", 0))
        hs.listen(1)
        hp = hs.getsockname()[1]
        c.set_ports([allowed.port, hp], [gwport], testing=True)
        h = subprocess.Popen(
            [
                "/usr/bin/setpriv",
                "--reuid=110000",
                "--regid=110000",
                "--clear-groups",
                "--no-new-privs",
                "/usr/bin/python3",
                "-c",
                hold,
                str(hp),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert h.stdout.readline().strip() == "ready"
        accepted, _ = hs.accept()
        # Do not invoke general verifier while an intentionally synthetic host UID child lives.
        c.run(
            "/usr/sbin/nft",
            "delete",
            "element",
            "inet",
            c.TABLE,
            "storage_ports",
            "{",
            str(hp),
            "}",
        )
        st = json.loads((R / "state.json").read_text())
        st["ports"]["storage_ports"] = [allowed.port]
        c.save("state.json", st)
        before_revoke = counters()
        h.stdin.write("\n")
        h.stdin.flush()
        accepted.settimeout(1.5)
        reached = False
        try:
            data = accepted.recv(128)
            reached = bool(data)
            if data:
                accepted.sendall(data)
        except OSError:
            pass
        hr = json.loads(h.stdout.readline())
        h.wait(timeout=3)
        accepted.close()
        hs.close()
        denied_delta = (
            counters()["deny other TCP including all Docker TCP ports"]
            - before_revoke["deny other TCP including all Docker TCP ports"]
        )
        results.append(
            dict(
                name="no blanket established escape after exact-port removal",
                pass_=not hr["ok"] and not reached and denied_delta > 0,
                details=hr,
                deny_counter_delta=denied_delta,
            )
        )
        # DNS queries carry only the synthetic.invalid name, no credentials or model request.
        for addr in ("192.168.1.1", "fe80::1%ens18"):
            for kind in (socket.SOCK_DGRAM, socket.SOCK_STREAM):
                before = counters()
                r = probe(
                    "approved local DNS " + addr + " " + str(kind),
                    addr,
                    53,
                    kind=kind,
                    mode="dns",
                    expect=True,
                )
                after = counters()
                r["allow_counter_increment"] = any(
                    after.get(k, 0) > before.get(k, 0) for k in after if "approved local DNS" in k
                )
                # OS-rule proof is the counter; resolver availability is
                # reported separately, not fabricated.
                r["resolver_response"] = r["ok"]
                r["pass_"] = r["allow_counter_increment"]
        # Independent fresh namespace, never touch any old-service namespace.
        oldcode = r"""
import socket,threading,os,json
s=socket.socket();s.bind(('127.0.0.1',0));s.listen(1);port=s.getsockname()[1]
def echo():
 c,_=s.accept();d=c.recv(32);c.sendall(d);c.close()
t=threading.Thread(target=echo);t.start();c=socket.socket();c.settimeout(2);c.connect(('127.0.0.1',port));c.sendall(b'synthetic');ok=c.recv(32)==b'synthetic';t.join();s.close();print(json.dumps({'ok':ok,'uid':os.getuid(),'netns':os.readlink('/proc/self/ns/net'),'port':port}))
"""
        import shlex

        r = json.loads(
            c.run(
                "/usr/bin/unshare",
                "--net",
                "/bin/sh",
                "-c",
                (
                    "/usr/sbin/ip link set lo up; exec /usr/bin/setpriv --reuid=110000"
                    " --regid=110000 --clear-groups --no-new-privs /usr/bin/python3 -c"
                    " "
                )
                + shlex.quote(oldcode),
            )
        )
        r.update(name="fresh independent netns same UID unaffected", pass_=r["ok"])
        results.append(r)
        assert lan.got == 0 and udp.got == 0 and udp6.got == 0 and v6.got == 0, (
            "denied traffic reached synthetic listeners"
        )
        fixture = Echo(port=19443)
        probe("exact provider fixture loopback19443 allow", "127.0.0.1", 19443, expect=True)
        nearby = Echo(port=19444)
        probe("nearby fixture port denied", "127.0.0.1", 19444)
        try:
            c.parse_ports("19443")
            separate = False
        except AssertionError:
            separate = True
        results.append(
            dict(name="provider cannot masquerade as Storage/Gateway port", pass_=separate)
        )
        lanfixture = Echo("192.168.1.2", port=19443)
        probe("fixture port nonloopback destination denied", "192.168.1.2", 19443)
        v6fixture = Echo("::1", port=19443)
        probe("fixture port IPv6 loopback denied", "::1", 19443)
        udpfixture = Echo(kind=socket.SOCK_DGRAM, port=19443)
        probe("fixture port UDP denied", "127.0.0.1", 19443, kind=socket.SOCK_DGRAM)
        results.extend(
            json.loads(
                c.run(
                    "/usr/bin/unshare",
                    "--net",
                    "/usr/bin/python3",
                    str(R / "provider_rule_probe.py"),
                )
            )
        )
        assert lanfixture.got == v6fixture.got == udpfixture.got == nearby.got == 0
        completed = True
    finally:
        for s in servers:
            s.close()
        # Always remove every temporary allowed endpoint, even on test failure.
        c.run(
            "/usr/sbin/nft",
            "-f",
            "-",
            input="flush set inet "
            + c.TABLE
            + " storage_ports\nflush set inet "
            + c.TABLE
            + " gateway_ports\n",
        )
        st = json.loads((R / "state.json").read_text())
        st["ports"] = {"storage_ports": [], "gateway_ports": []}
        c.save("state.json", st)
        c.save(
            "tests.json",
            dict(
                results=results,
                counters_before=baseline,
                counters_after=counters(),
                temporary_allow_ports_removed=True,
                expected_count=30,
                all_pass=completed and len(results) == 30 and all(r["pass_"] for r in results),
                boot_id=pathlib.Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                verified_at=c.datetime.datetime.now(c.datetime.timezone.utc).isoformat(),
                policy_sha256=c.sha(R / "policy.nft"),
                test_sha256=c.sha(R / "test_network.py"),
                provider_probe_sha256=c.sha(R / "provider_rule_probe.py"),
                control_sha256=c.sha(R / "control.py"),
                provider_authorization_sha256=c.sha(R / "providers.json"),
            ),
        )
    c.verify(True)
    assert completed and len(results) == 30 and all(r["pass_"] for r in results), (
        "test failed: " + str([r["name"] for r in results if not r["pass_"]])
    )
    print(
        "PASS", len(results), "network checks; all synthetic listeners closed and port sets empty"
    )
