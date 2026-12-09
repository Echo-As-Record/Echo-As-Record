"""Foreground Linux supervisor for the private, owner-only portable control plane."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import os
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
from pathlib import Path

PORT = 18186
APP = "ear-portable"


def private_root(base: Path, leaf: str, *, create: bool) -> Path:
    root = base / APP / leaf
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("absolute XDG paths without '..' required")
    for path in (*reversed(root.parents), root):
        try:
            s = path.lstat()
        except FileNotFoundError:
            if not create:
                raise
            path.mkdir(mode=0o700, exist_ok=True)
            s = path.lstat()
        # A root-owned sticky tmp is safe as an ancestor of a private user directory.
        if (
            not stat.S_ISDIR(s.st_mode)
            or s.st_uid not in (0, os.getuid())
            or (s.st_mode & 0o022 and not (s.st_uid == 0 and s.st_mode & stat.S_ISVTX))
        ):
            raise ValueError("untrusted XDG directory")
        if path in (root, root.parent) and (
            s.st_uid != os.getuid() or stat.S_IMODE(s.st_mode) != 0o700
        ):
            raise ValueError("portable directories must be private (0700)")
    return root


def layout(env, *, create):
    home = Path(env["HOME"])
    return tuple(
        private_root(Path(env.get(key) or home / default), leaf, create=create)
        for key, default, leaf in (
            ("XDG_DATA_HOME", ".local/share", "data"),
            ("XDG_CONFIG_HOME", ".config", "config"),
            ("XDG_STATE_HOME", ".local/state", "handoff"),
        )
    )


def control_address(data):
    # Linux abstract UDS: no stale PID/socket files, length independent of XDG paths.
    st = data.stat()
    identity = f"{os.getuid()}:{st.st_dev}:{st.st_ino}".encode("ascii")
    return "\0ear-portable-v1-" + hashlib.sha256(identity).hexdigest()


def peer_is_user(conn):
    size = struct.calcsize("3i")
    _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))
    return uid == os.getuid()


def command(data, action):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as conn:
        conn.settimeout(50)
        conn.connect(control_address(data))
        if not peer_is_user(conn):
            raise ValueError("not this user's service")
        conn.sendall(action.encode("ascii"))
        result = conn.recv(32)
        if result not in (b"listening", b"starting", b"stopped"):
            raise ValueError("service did not confirm command")
        print(result.decode("ascii"))


def serve_control(listener, server, done):
    while not done.is_set():
        try:
            conn, _ = listener.accept()
        except TimeoutError:
            continue
        with conn, contextlib.suppress(OSError):
            conn.settimeout(1)
            if not peer_is_user(conn):
                continue
            request = conn.recv(32)
            if request == b"status":
                conn.sendall(b"listening" if server.started else b"starting")
            elif request == b"stop":
                server.should_exit = True
                if done.wait(48):
                    conn.sendall(b"stopped")


def run(paths, port, external_origin):
    import uvicorn

    bundle = Path(__file__).resolve().parent
    sys.path[:0] = [str(bundle / "control"), str(bundle)]
    from cluster import open_cluster
    from portable.control import WebServer, activate

    data, config, handoff = paths
    # The API itself runs in this foreground process: no PID-file signalling, no orphan.
    with (
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as web,
        socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as control,
    ):
        # Kernel-enforced singleton for this data inode; bootstrap owns its own file locks.
        control.bind(control_address(data))
        web.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        web.bind(("127.0.0.1", port))
        web.listen(128)
        cfg = config / "api.json"
        owner = handoff / "owner.json"
        subprocess.run(
            [
                sys.executable,
                "-IBm",
                "ear_api.portable_bootstrap",
                "--data",
                str(data),
                "--config",
                str(cfg),
                "--handoff",
                str(owner),
                "--port",
                str(port),
            ],
            check=True,
            stdin=subprocess.DEVNULL,
        )
        done = threading.Event()
        thread = None
        try:
            with activate(
                bundle, data, cfg, open_cluster, compose=False, external_origin=external_origin
            ) as (app, watch):
                server = WebServer(
                    uvicorn.Config(
                        app,
                        access_log=False,
                        log_level="warning",
                        proxy_headers=False,
                        ws="none",
                        timeout_graceful_shutdown=35,
                    )
                )
                control.listen(4)
                control.settimeout(0.25)
                thread = threading.Thread(
                    target=serve_control, args=(control, server, done), daemon=True
                )
                thread.start()
                with watch(server):
                    print(
                        f"Private Web/API: http://127.0.0.1:{port}/  |  owner handoff: {owner}",
                        flush=True,
                    )
                    server.run(sockets=[web])
                    if not server.started:
                        raise ValueError("service did not start")
        finally:
            web.close()
            done.set()
            if thread is not None:
                thread.join(2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("run", "stop", "status"), default="run", nargs="?")
    parser.add_argument(
        "--port", type=int, default=PORT, help="loopback port (first run and restart)"
    )
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or sys.platform != "linux" or os.getuid() == 0:
        parser.error("requires non-root Linux user and a valid port")
    os.umask(0o077)
    # Do not inherit deployment selectors, proxy settings, tokens or Python paths.
    env = {
        k: os.environ[k]
        for k in ("HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME")
        if k in os.environ
    }
    external_origin = os.environ.get("EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN") or None
    os.environ.clear()
    os.environ.update(env)
    try:
        if args.action == "run":
            run(layout(env, create=True), args.port, external_origin)
        else:
            data = private_root(
                Path(env.get("XDG_DATA_HOME") or Path(env["HOME"]) / ".local/share"),
                "data",
                create=False,
            )
            command(data, args.action)
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.CalledProcessError) as exc:
        # No credential/config/error body from bootstrap or the application.
        trace = exc.__traceback__
        while trace and trace.tb_next:
            trace = trace.tb_next
        line = trace.tb_lineno if trace else 0
        stage = Path(trace.tb_frame.f_code.co_filename).name if trace else "unknown"
        print(
            f"portable {args.action} failed ({type(exc).__name__} at {stage}:{line}); "
            "no state was reset",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    raise SystemExit(main())
