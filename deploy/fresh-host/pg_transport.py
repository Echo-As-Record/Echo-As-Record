"""Expose this generation's private PostgreSQL socket only at a pinned loopback port."""

import json
import os
import socket
import stat
from pathlib import Path


def _select_port(excluded):
    for _ in range(32):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        if port not in excluded:
            return port
    raise ValueError("no available non-reserved private PG port")


def ensure(root, receipt, docker, core):
    site = receipt["site"]
    name = site["name"] + "-postgres"
    pg = receipt["containers"]["pg"][0]
    uds = root / "private/pg/run/.s.PGSQL.5432"
    core.require(
        uds == uds.resolve(strict=True)
        and stat.S_ISSOCK(uds.stat().st_mode)
        and uds.stat().st_uid == 100069,
        "unexpected private PG socket",
    )
    profile = root / "host/pg-transport.json"
    units = Path.home() / ".config/systemd/user"
    units.mkdir(mode=0o700, parents=True, exist_ok=True)
    core.require(
        units == units.resolve()
        and units.stat().st_uid == os.getuid()
        and not units.stat().st_mode & 0o022,
        "untrusted user unit directory",
    )

    def systemctl(*a):
        return core.run(["systemctl", "--user", *a])

    if not profile.exists():
        for ext in (".socket", ".service"):
            core.require(
                not os.path.lexists(units / (name + ext)) and core.user_unit_absent(name + ext),
                "unit name collision",
            )
        port = _select_port(site["reserved_ports"])
        core.write_new(profile, {"version": 1, "port": port, "pg": pg})
        new = True
    else:
        cfg = core.read_private(profile)
        port = cfg["port"]
        new = False
        core.require(
            cfg == {"version": 1, "port": port, "pg": pg}
            and type(port) is int
            and 1024 <= port <= 65535,
            "unexpected PG transport identity",
        )
    # Home and state path validated by the entry point; no user-provided unit lines.
    core.require(
        all(ch.isascii() and (ch.isalnum() or ch in "/-_.") for ch in str(uds)),
        "unsupported unit path",
    )
    proxy = Path("/usr/lib/systemd/systemd-socket-proxyd")
    core.require(proxy.is_file() and os.access(proxy, os.X_OK), "missing systemd-socket-proxyd")
    texts = {
        ".socket": (
            "[Unit]\nDescription=Private Ear database transport\n[Socket]\n"
            f"ListenStream=127.0.0.1:{port}\nNoDelay=true\n[Install]\nWantedBy=sockets.target\n"
        ),
        ".service": (
            "[Unit]\nDescription=Private Ear PostgreSQL Unix relay\n[Service]\n"
            f"ExecStart={proxy} {uds}\nNoNewPrivileges=true\nRestrictAddressFamilies=AF_UNIX\n"
            "PrivateNetwork=true\nPrivateTmp=true\nProtectSystem=strict\n"
            "ProtectHome=read-only\nUMask=0077\n"
        ),
    }
    for ext, text in texts.items():
        p = units / (name + ext)
        if new:
            with p.open("x") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
        else:
            core.require(
                p == p.resolve(strict=True) and p.read_text() == text,
                "unit drift; refusing rewrite",
            )
    if new:
        systemctl("daemon-reload")
        systemctl("enable", "--now", name + ".socket")
    for ext in texts:
        core.require(
            systemctl("show", "--property=FragmentPath", "--value", name + ext)
            == str(units / (name + ext))
            and not systemctl("show", "--property=DropInPaths", "--value", name + ext),
            "unexpected active unit or drop-in",
        )
    core.require(
        systemctl("is-active", name + ".socket") == "active", "private PG transport inactive"
    )
    # Read secret only into process memory/stdin, and prove the peer is our SCRAM cluster.
    password = docker("exec", pg, "sh", "-ec", "cat /run/pg-password")
    sql = "select system_identifier::text from pg_control_system()"
    cluster = docker(
        "exec",
        pg,
        "sh",
        "-ec",
        'export PGPASSWORD="$(cat /run/pg-password)"; exec psql -w -XAt -U postgres -c "$1"',
        "sh",
        sql,
    )
    core.require(cluster.isascii() and cluster.isdigit(), "invalid database identity")
    probe = """import sys,json,psycopg
port,expected,secret=json.load(sys.stdin)
def connect(password):
 return psycopg.connect(host='127.0.0.1',port=port,dbname='postgres',user='postgres',
  password=password,sslmode='disable',connect_timeout=3)
with connect(secret) as c:
 if c.execute('select system_identifier::text from pg_control_system()').fetchone()!=(expected,):
  raise SystemExit(2)
try: connect('wrong-credential-for-ear-probe')
except psycopg.OperationalError as e:
 if 'password authentication failed' not in str(e):raise SystemExit(3)
else:raise SystemExit(4)
"""
    core.run(
        [root / "mapped-release/rootfs/usr/bin/python3", "-IB", "-c", probe],
        data=json.dumps([port, cluster, password]),
    )
    return {"loopback_port": port, "system_identifier": cluster}
