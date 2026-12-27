#!/usr/bin/env -S python3 -ISB
"""直连 Tenon 的单槽测试进程。仅处理小型合成样本，不是通用 RPC 库。"""

import fcntl
import hashlib
import json
import os
import select as io_select
import socket
import stat
import sys
import time
from itertools import count
from typing import Any, cast

Frame = dict[str, Any]
CORE = "eupho.core.main"
SERVICE = "eupho.task_context"
INVALID_SAMPLE = (TypeError, ValueError, RecursionError)


def measure(data: bytes) -> list[str]:
    samples = json.loads(data.decode("utf-8"))
    if not isinstance(samples, list):
        raise TypeError
    values = cast(list[object], samples)
    if any(type(v) is not int for v in values):
        raise ValueError
    numbers = cast(list[int], values)
    return [f"count={len(numbers)}", f"sum={sum(numbers)}"] if numbers else []


def send(**body: Any) -> None:
    message = json.dumps({"jsonrpc": "2.0", **body}, allow_nan=False)
    sys.stdout.buffer.write(message.encode() + b"\n")
    sys.stdout.buffer.flush()


def receive() -> Frame:
    data = sys.stdin.buffer.readline(1024 * 1024 + 1)
    if not data or not data.endswith(b"\n") or len(data) > 1024 * 1024:
        raise SystemExit(1)
    message: Frame = json.loads(data)
    if message.get("jsonrpc") != "2.0":
        raise ValueError
    if message.get("method") == "tenon.shutdown":
        send(id=message["id"], result={})
        raise SystemExit(0)
    return message


def select(view: Frame) -> str | None:
    if view["service"] != SERVICE:
        raise ValueError
    for entry in view["bindings"]:
        if entry["provider"] == CORE and entry["version"].startswith("4."):
            return entry["id"]
    return None


class Interrupted(Exception):
    pass


class Peer:
    def __init__(self, view: Frame, channel: socket.socket):
        self.channel = channel
        self.binding = select(view)
        self.revision = view["revision"]
        self.ids = count(1)

    def read(self) -> Frame:
        while True:
            msg = receive()
            if msg.get("method") == "tenon.services_changed":
                view = msg["params"]
                if view["revision"] > self.revision:
                    self.revision = view["revision"]
                    self.binding = select(view)
            elif msg.get("method") == "tenon.cancel":
                raise Interrupted
            else:
                return msg

    def request(self, method: str, params: Frame) -> Frame:
        key = next(self.ids)
        self.last_id = key
        send(id=key, method=method, params=params)
        while True:
            reply = self.read()
            if "method" in reply:
                send(id=reply["id"], error={"code": -32006, "message": "busy"})
            elif reply["id"] == key:
                if "error" in reply:
                    raise Interrupted
                return reply["result"]

    def invoke(self, key: int, params: Frame) -> None:
        binding = self.binding
        args = params["arguments"]
        if (
            not binding
            or params["caller"]["module"] != CORE
            or not params["caller"]["instance"]
            or params["service"] != "eupho.processor"
            or params["version"] != "2.0"
        ):
            send(id=key, error={"code": -32602, "message": "invalid request"})
            return
        if params["method"] == "describe" and args == {}:
            send(
                id=key,
                result={
                    "inputs": [
                        {
                            "type": "sample",
                            "unformatted": True,
                            "media_types": ["application/json"],
                        }
                    ],
                    "outputs": [{"type": "measurement", "evidence": "computed"}],
                    "formats": [],
                },
            )
            return
        if params["method"] != "start" or set(args) != {"handle", "input"}:
            send(id=key, error={"code": -32602, "message": "invalid request"})
            return

        def call(method: str, args: Frame) -> Frame:
            if binding != self.binding:
                raise Interrupted
            result = self.request(
                "tenon.call",
                {
                    "binding": binding,
                    "method": method,
                    "arguments": args,
                    "timeout_ms": 5000,
                },
            )
            if binding != self.binding:
                raise Interrupted
            return result

        ctx = args["input"]
        assert isinstance(args["handle"], str) and args["handle"]
        assert set(ctx) == {
            "type",
            "format",
            "media_type",
            "started_at",
            "ended_at",
            "timezone",
            "file_size_bytes",
        }
        assert (
            ctx["type"] == "sample"
            and ctx["format"] is None
            and ctx["media_type"] == "application/json"
        )
        send(id=key, result={"accepted": True})
        auth = {"handle": args["handle"]}
        size = ctx["file_size_bytes"]
        if size > 128 * 1024:
            call(
                "reject",
                auth
                | {"reason": "input-too-large", "message": "样本不能超过 128 KiB。"},
            )
            return
        data = b""
        if size:
            ref = self.request(
                "tenon.pipe.create", {"binding": binding, "direction": "receive"}
            )
            # 单槽夹具只允许一笔在途请求。先收控制回包，再核对 FD 的请求编号。
            tag, fds, flags, _ = socket.recv_fds(
                self.channel, 8, 1, socket.MSG_CMSG_CLOEXEC
            )
            try:
                if (
                    tag != self.last_id.to_bytes(8, "big")
                    or len(fds) != 1
                    or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)
                    or not stat.S_ISFIFO(os.fstat(fds[0]).st_mode)
                    or fcntl.fcntl(fds[0], fcntl.F_GETFL) & os.O_ACCMODE != os.O_RDONLY
                ):
                    raise Interrupted
                fd = fds[0]
                os.set_inheritable(fd, False)
                os.set_blocking(fd, False)
                if call("open", auth | {"pipe_id": ref["pipe_id"]}) != {"size": size}:
                    raise Interrupted
                end = time.monotonic() + 5
                while io_select.select([fd], [], [], max(0, end - time.monotonic()))[0]:
                    chunk = os.read(fd, size + 1 - len(data))
                    if not chunk:
                        break
                    data += chunk
                    if len(data) > size:
                        raise Interrupted
                else:
                    raise Interrupted
                if len(data) != size:
                    raise Interrupted
            finally:
                for fd in fds:
                    os.close(fd)
        try:
            values = measure(data)
        except INVALID_SAMPLE:
            call(
                "reject",
                auth
                | {
                    "reason": "invalid-input",
                    "message": "仅支持 UTF-8 JSON 整数数组。",
                },
            )
            return
        rows = [
            {
                "type": "measurement",
                "evidence": "computed",
                "started_at": ctx["started_at"],
                "ended_at": None,
                "content": text,
            }
            for text in values
        ]
        for row in rows:
            if call("emit", auth | {"record": row}) != {"received": True}:
                raise Interrupted
        call(
            "complete",
            auth
            | {
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            },
        )


def main() -> None:
    init = receive()
    params = init["params"]
    if (
        init["method"] != "tenon.initialize"
        or params["protocol"] != "1.0"
        or params["module"] != {"id": "lab.sample.main", "version": "1.0.0"}
    ):
        raise ValueError
    (view,) = params["dependencies"]
    assert params["pipe"]["version"] == "1.0"
    channel = socket.socket(fileno=params["pipe"]["fd"])
    channel.set_inheritable(False)
    channel.settimeout(5)
    peer = Peer(view, channel)
    send(id=init["id"], result={})
    peer.request("tenon.ready", {})
    while True:
        try:
            message = peer.read()
            if message.get("method") == "tenon.invoke":
                peer.invoke(message["id"], message["params"])
        except Interrupted:
            # 不将旧任务转交给重启后的实例，不重放已经发出的调用。
            continue


if __name__ == "__main__":
    main()
