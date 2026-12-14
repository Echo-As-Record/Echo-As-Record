"""Offline broker boundaries: no accelerator, host packages, root or credentials needed."""

from __future__ import annotations

import json
import os
import queue
import select
import socket
import threading
from contextlib import ExitStack

import pytest

from modules.preprocessing.recording.runtime import broker, build_runtime

NPU = b"recognize\0--session\0npu-cpu-cpu\0--ear-stage\0speech"


def test_only_sealed_ascend_release_accepts_npu(monkeypatch, tmp_path):
    with pytest.raises(ValueError):
        broker.command(NPU)
    assert broker.command(NPU, npu=True)[2] == "npu-cpu-cpu"
    for invalid in (
        NPU.replace(b"speech", b"ambient"),
        NPU.replace(b"npu", b"cuda"),
        NPU.replace(b"npu-cpu", b"cpu-npu"),
        NPU + b"\0/dev/davinci0",
        b"features\0--cpu",
        b"ascend",
        b"recognize\0--check\0npu-cpu-cpu\0--ear-stage\0ambient",
    ):
        with pytest.raises(ValueError):
            broker.command(invalid, npu=True)
    monkeypatch.setattr(build_runtime.platform, "machine", lambda: "aarch64")
    for cuda, restricted in ((True, True), (False, False)):
        with pytest.raises(ValueError, match="Ascend"):
            build_runtime.build(tmp_path, cuda=cuda, restricted=restricted, npu=True)
    assert not list(tmp_path.iterdir())

    def clients(bundle, root, *, npu):
        assert npu and bundle == tmp_path
        root.mkdir()

    monkeypatch.setattr(build_runtime, "restricted_clients", clients)
    build_runtime.seal(tmp_path, tmp_path / "runtime", cuda=False, restricted=True, npu=True)
    doc = json.loads((tmp_path / "module-grants.json").read_bytes())
    options = doc["modules"]["recording_upload"]["options"]
    assert options["npu"] is True and options["cuda"] is False
    monkeypatch.setattr(build_runtime.platform, "machine", lambda: "x86_64")
    with pytest.raises(ValueError, match="Ascend"):
        build_runtime.check_profile(False, True, True)


def test_dispatch_private_streams_and_cancel(monkeypatch, tmp_path):
    models: queue.Queue[socket.socket] = queue.Queue()

    def start(stack, jail):
        control, worker = socket.socketpair(type=socket.SOCK_SEQPACKET)
        worker.settimeout(3)
        models.put(worker)
        return stack.enter_context(control)

    monkeypatch.setattr(broker, "resident", start)
    tx, rx = socket.socketpair(type=socket.SOCK_SEQPACKET)
    thread = threading.Thread(target=broker.dispatch, args=(rx, tmp_path), daemon=True)
    thread.start()
    with ExitStack() as stack:
        stack.enter_context(rx)
        stack.callback(thread.join, 4)
        stack.enter_context(tx)

        def submit(data: bytes):
            source, writer = os.pipe()
            reader, output = os.pipe()
            status, notify = socket.socketpair(type=socket.SOCK_SEQPACKET)
            stack.enter_context(status)
            status.settimeout(3)
            with (
                notify,
                os.fdopen(source, "rb"),
                os.fdopen(output, "wb"),
                os.fdopen(writer, "wb") as stream,
            ):
                stream.write(data)
                assert socket.send_fds(tx, [NPU], [source, output, notify.fileno()]) == len(NPU)
            return status, stack.enter_context(os.fdopen(reader, "rb"))

        def consume(worker, expected):
            header, fds, _, _ = socket.recv_fds(worker, 2048, 2)
            assert header == NPU and len(fds) == 2
            with os.fdopen(fds[0], "rb") as source, os.fdopen(fds[1], "wb") as output:
                assert source.read() == expected
                output.write(expected.upper())

        first, a = submit(b"one")
        second, b = submit(b"two")
        active = stack.enter_context(models.get(timeout=3))
        consume(active, b"one")
        assert not select.select([active], [], [], 0)[0]
        active.sendall(b"\0")
        assert first.recv(1) == b"\0" and a.read() == b"ONE"
        consume(active, b"two")
        second.close()  # cancel before the model acknowledges completion
        assert not active.recv(1) and b.read() == b"TWO"
        third, c = submit(b"three")
        replacement = stack.enter_context(models.get(timeout=3))
        consume(replacement, b"three")
        replacement.sendall(b"\0")
        assert third.recv(1) == b"\0" and c.read() == b"THREE"
    assert not thread.is_alive()
