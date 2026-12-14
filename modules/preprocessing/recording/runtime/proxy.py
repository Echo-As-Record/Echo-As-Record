"""Unprivileged byte relay. The fixed broker validates every command independently."""

from __future__ import annotations

import importlib
import os
import select
import socket
import struct
import sys

BLOCK = 32768


def relay(peer: socket.socket, command: list[str]) -> int:
    header = b"\0".join(arg.encode("ascii") for arg in command)
    if not 1 <= len(header) <= 2048 or peer.send(header) != len(header):
        return 125
    # stdin is either a pipe or a regular seekable file. A session can have two
    # requests in flight, so do not wait for EOF before draining stdout.
    pending = b""
    ended = False
    peer.setblocking(False)
    while True:
        poll = select.poll()
        poll.register(peer, select.POLLIN | (select.POLLOUT if pending else 0))
        if not pending and not ended:
            poll.register(0, select.POLLIN)
        for fd, events in poll.poll():
            if fd == 0:
                data = os.read(0, BLOCK)
                ended = not data
                pending = b"D" + data if data else b"E"
                continue
            if events & (select.POLLIN | select.POLLHUP | select.POLLERR):
                reply = peer.recv(BLOCK + 2)
                if len(reply) == 2 and reply[:1] == b"X":
                    return reply[1]
                if reply[:1] != b"D" or not 1 < len(reply) <= BLOCK + 1:
                    return 125
                view = memoryview(reply)[1:]
                while view:
                    view = view[os.write(1, view) :]
            if pending and events & select.POLLOUT:
                if peer.send(pending) != len(pending):
                    return 125
                pending = b""


def main() -> int:
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as peer:
        peer.settimeout(5)
        profile = importlib.import_module("ear_instance").installed()
        peer.connect(str(profile.media / "broker.sock"))
        _, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != 0:
            return 125
        return relay(peer, sys.argv[1:])


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError):
        sys.exit(125)
