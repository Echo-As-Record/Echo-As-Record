"""In-container proof with two active clients, private grants and real scoped abstract UDS."""

import json
import os
import secrets
from contextlib import ExitStack

from backend import (
    POOL,
    allocate_service,
    authenticated_read,
    check_supervisor,
    connect_service,
    grant_listener,
    install_lane,
    require_peer,
    spawn_service,
    verify_lane,
)


def _rejected(error, action, *args):
    try:
        action(*args)
    except error:
        return
    raise AssertionError("unexpected service admission")


def _expect(channel, pid, uid, expected):
    packet = authenticated_read(channel, pid, uid)
    if packet != expected:
        # Never forward untrusted packets, paths or credentials to the test runner.
        if packet.startswith(b"error:"):
            import re

            if re.fullmatch(rb"error:[A-Za-z]+:[0-9]+:(None|[0-9]+)", packet):
                raise RuntimeError(packet.decode("ascii"))
        raise AssertionError("unexpected probe response")


def exercise(check_status):
    check_supervisor()
    assert not any(POOL.iterdir())
    os.environ["AMBIENT_TEST"] = "do-not-inherit"
    a, b = allocate_service(), allocate_service()
    assert a != b
    peers = {a: b, b: a}
    markers = {uid: secrets.token_bytes(32) for uid in peers}
    names = {uid: "ear-" + secrets.token_hex(16) for uid in peers}
    listeners = {}
    with ExitStack() as stack:
        for uid, peer in peers.items():
            _rejected(FileNotFoundError, spawn_service, uid)
            payload = json.dumps(
                {
                    "uid": uid,
                    "marker": markers[uid].hex(),
                    "foreign": peer,
                    "abstract": names[uid],
                    "foreign_abstract": names[peer],
                }
            ).encode()
            install_lane(uid, payload)
            verify_lane(uid, payload)
            _rejected(PermissionError, verify_lane, uid, b"another binding")
            _rejected(FileExistsError, install_lane, uid, payload)
            _rejected(ValueError, grant_listener, uid, "../untrusted")
            for name in (".s.PGSQL.5432", "broker.sock"):
                sock = stack.enter_context(grant_listener(uid, name))
                sock.settimeout(10)
                listeners[uid, name] = sock
        # Retain both isolated listeners until every cross-account check has run.
        # Repeat to verify a clean restart recovers the same SQLite files and grants.
        for _ in range(2):
            workers = {uid: spawn_service(uid) for uid in peers}
            for uid, (pid, channel) in workers.items():
                channel.settimeout(10)
                _expect(channel, pid, uid, b"listening")
                check_status(pid, uid)
                _rejected(ValueError, spawn_service, uid)
            for _, channel in workers.values():
                channel.sendall(b"check")
            for (uid, _name), sock in listeners.items():
                conn, _ = sock.accept()
                with conn:
                    conn.settimeout(3)
                    pid = workers[uid][0]
                    _rejected(PermissionError, require_peer, conn, pid, peers[uid])
                    require_peer(conn, pid, uid)
                    with conn.makefile("rb") as request:
                        assert request.read(32) == markers[uid]
                    conn.sendall(markers[uid][::-1])
            for uid, (pid, channel) in workers.items():
                _expect(channel, pid, uid, b"isolated")
                _rejected(ValueError, connect_service, uid, pid, "../worker.py")
                for role in ("storage", "gateway"):
                    _rejected(
                        PermissionError,
                        connect_service,
                        uid,
                        workers[peers[uid]][0],
                        role + ".sock",
                    )
                    with connect_service(uid, pid, role + ".sock") as conn:
                        conn.sendall(b"R")
                        with conn.makefile("rb") as reply:
                            assert reply.read(64) == role.encode() + b":" + markers[uid]
                check_status(pid, uid)
            for uid, (pid, channel) in workers.items():
                with connect_service(uid, pid, "control.sock") as conn:
                    conn.sendall(b"X")
                    with conn.makefile("rb") as reply:
                        assert reply.read(16) == b"ok"
                channel.close()
                assert os.waitpid(pid, 0) == (pid, 0)
    print(
        "PASS: two asyncio services; isolated abstract and pathname UDS; "
        "SQLite, threads and restart"
    )
