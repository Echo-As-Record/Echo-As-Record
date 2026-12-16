"""Unprivileged endpoints. Neither receives broker credentials or a listening socket."""

from __future__ import annotations

import importlib
import os
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CANN = "/usr/local/Ascend/cann-9.0.0"


def packages() -> None:
    # Do not mix host torch_npu with the bundled CPU torch, torchaudio or
    # numerical ABI. No site initialization, user paths or executable .pth files.
    host = "/usr/local/python3.12.13/lib/python3.12/site-packages"
    filtered = Path.cwd() / "packages"
    filtered.mkdir()
    exclude = (
        "torch",
        "functorch",
        "numpy",
        "scipy",
        "sympy",
        "mpmath",
        "networkx",
        "triton",
        "PIL",
        "pillow",
    )
    for item in (ROOT / "packages").iterdir():
        if not item.name.startswith(exclude):
            (filtered / item.name).symlink_to(item)
    sys.path.extend(
        [
            str(filtered),
            host,
            CANN + "/python/site-packages",
            CANN + "/opp/built-in/op_impl/ai_core/tbe",
        ]
    )


def run(control: socket.socket, cpu: socket.socket) -> None:
    packages()
    runtime = importlib.import_module("ascend_engine")
    recognize = importlib.import_module("recognize")
    engine = runtime.Engine(cpu, on_warm=lambda: control.sendall(b"W"))
    while True:
        # Only the broker owns the other endpoint; a fresh pipe pair for each
        # request means there can be no buffered bytes from another recording.
        header, fds, flags, _ = socket.recv_fds(control, 2048, 2)
        if not header:
            return
        if len(fds) != 2 or flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC):
            raise ValueError
        argv = tuple(header.decode("ascii").split("\0"))
        code = 0
        with os.fdopen(fds[0], "rb") as source, os.fdopen(fds[1], "wb") as output:
            try:
                runtime.handle(argv, source, output, engine)
            except runtime.ChannelError:
                raise
            except recognize.Incomplete:
                code = 3
            except recognize.InferenceFailure:
                code = 4
            except Exception:
                code = 2
        del header, fds, argv, source, output
        control.sendall(bytes([code]))


def main() -> None:
    if not (sys.flags.isolated and sys.flags.no_site and os.getuid() and not os.getgroups()):
        raise RuntimeError
    sys.path.insert(0, str(ROOT))
    # Save only the duplex CPU channel; native diagnostics go to the sink.
    channel = os.dup(1)
    os.dup2(2, 1)
    if sys.argv[1:] == ["--cpu"]:
        with os.fdopen(channel, "wb") as out:
            importlib.import_module("ascend_engine").cpu_main(sys.stdin.buffer, out)
    elif sys.argv[1:] == ["--npu"]:
        with socket.socket(fileno=os.dup(0)) as control, socket.socket(fileno=channel) as cpu:
            os.dup2(2, 0)
            run(control, cpu)
    else:
        raise ValueError


if __name__ == "__main__":
    main()
