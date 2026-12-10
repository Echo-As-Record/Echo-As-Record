"""Disposable remote control peer. No control path, shell or upstream address input."""

import array
import json
import socket
import struct
import sys
import time
from contextlib import ExitStack, closing


def request(data):
    sock = socket.socket(socket.AF_UNIX)
    sock.settimeout(10)
    try:
        sock.connect("/link/control.sock")
        assert struct.unpack("=iII", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[
            1:
        ] == (0, 0)
        sock.sendall(data if isinstance(data, bytes) else json.dumps(data).encode() + b"\n")
        return sock
    except BaseException:
        sock.close()
        raise


def reject(data):
    try:
        with request(data) as conn:
            assert conn.recv(8) in (b"no\n", b"")
    except (ConnectionResetError, BrokenPipeError):
        pass


def receive(conn, kind):
    data, anc, flags, _ = conn.recvmsg(1, socket.CMSG_SPACE(4), socket.MSG_CMSG_CLOEXEC)
    if data == b"n" and not anc:
        raise ConnectionRefusedError("not ready")
    assert data == kind and not flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC)
    ((level, tag, blob),) = anc
    assert (level, tag) == (socket.SOL_SOCKET, socket.SCM_RIGHTS)
    fds = array.array("i")
    fds.frombytes(blob)
    (fd,) = fds
    stream = socket.socket(fileno=fd)
    assert stream.family == socket.AF_UNIX and stream.type == socket.SOCK_STREAM
    stream.settimeout(6)
    return stream


def run():
    data = json.load(sys.stdin)
    deadline = time.monotonic() + 15
    while True:
        try:
            reject({"op": "unknown"})
            break
        except (FileNotFoundError, ConnectionRefusedError):
            if time.monotonic() > deadline:
                raise
            time.sleep(0.1)
    starts = data["starts"]
    if data["mode"] == "deny":
        # A peer in the correct group but with a different UID can connect, not authenticate.
        reject({"op": "ping"})
        reject(starts[0])
        print("PASS: foreign peer refused")
        return
    reject(b'{"op":"start","op":"gateway"}\n')
    with request({"op": "ping"}) as probe:
        assert probe.recv(3, socket.MSG_WAITALL) == b"ok\n"
    interrupted = starts.pop()
    if not interrupted["resume"]:
        # Keep the passed PG stream open and never answer. Lease EOF still has to
        # reap the service before its control listener exists, with no CAP_KILL.
        with request(interrupted) as stalled:
            assert stalled.recv(3, socket.MSG_WAITALL) == b"ok\n"
            stream = receive(stalled, b"p")
        with stream:
            stream.settimeout(9)
            with stream.makefile("rb") as pending:
                assert pending.read(43) == interrupted["grant"]["password"].encode()
                assert pending.read(1) == b""
    # No journal was created. Neither a replay nor a restart may replace the lane.
    reject(interrupted | {"resume": False})
    reject(interrupted | {"resume": True})
    command = starts[0]
    reject(command | {"path": "/forbidden"})
    reject(command | {"resume": 1})
    reject(command | {"claim": "../../"})
    reject(command | {"grant": command["grant"] | {"database": "not-account"}})
    reject(command | {"grant": command["grant"] | {"port": True}})
    reject(command | {"grant": command["grant"] | {"writer": command["grant"]["broker"]}})
    if command["resume"]:
        reject(command | {"grant": command["grant"] | {"writer": starts[1]["grant"]["writer"]}})
    else:
        reject(command | {"resume": True})
    with ExitStack() as stack:
        leases = []
        for start in starts:
            lease = stack.enter_context(request(start))
            assert lease.recv(3, socket.MSG_WAITALL) == b"ok\n"
            reject(start)
            leases.append(lease)
        for start, lease in zip(starts, leases, strict=True):
            for kind, key in ((b"p", "password"), (b"b", "broker")):
                with closing(receive(lease, kind)) as stream:
                    expected = start["grant"][key].encode()
                    with stream.makefile("rb") as inp:
                        assert inp.read(43) == expected
                    stream.sendall(expected[::-1])
        for start in starts:
            for role in ("storage", "gateway"):
                until = time.monotonic() + 10
                while True:
                    with request({"op": role, "claim": start["claim"]}) as conn:
                        # Never use recv(MSG_PEEK) on an FD-bearing packet.
                        try:
                            stream = receive(conn, b"s")
                        except ConnectionRefusedError:
                            if time.monotonic() >= until:
                                raise
                            time.sleep(0.05)
                            continue
                    with stream:
                        stream.sendall(b"read\n")
                        with stream.makefile("rb") as reply:
                            assert (
                                reply.read(128)
                                == role.encode() + b":" + start["grant"]["writer"].encode()
                            )
                    break
    print(
        "PASS: two cross-container leases, authenticated PG/broker and "
        "Storage/Gateway descriptor exchange"
    )


if __name__ == "__main__":
    run()
