"""Fake loopback backend only; no units, provisioning, or model calls."""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import suppress
from pathlib import Path

import pytest

# account-runtime contains standalone scripts, not an importable package.
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from storage_socket_bridge import serve
finally:
    sys.path.pop(0)


@pytest.mark.skipif(os.geteuid() == 0, reason="prototype does not admit UID 0 clients")
@pytest.mark.skipif(
    not Path("/usr/bin/setfacl").exists(), reason="requires Linux POSIX ACL tooling"
)
@pytest.mark.parametrize("allowed", [False, True])
def test_bridge_checks_kernel_uid_before_opening_one_fixed_backend(tmp_path, allowed):
    async def run():
        received = []
        connects = []

        async def backend(reader, writer):
            connects.append(True)
            try:
                received.append(await reader.read())
                writer.write(b"fixed-backend")
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        root = tmp_path / "relay"
        root.mkdir(mode=0o700)
        path = root / "test-lane.sock"
        async with await asyncio.start_server(backend, "127.0.0.1", 0) as local:
            port = local.sockets[0].getsockname()[1]
            target_uid = os.geteuid() + (not allowed)
            bridge = asyncio.create_task(serve(root, "test-lane", port, target_uid))
            # Use a short directory-FD path to avoid pytest path-length limits.
            fd = os.open(root, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                async with asyncio.timeout(4):
                    while not path.exists():
                        if bridge.done():
                            await bridge
                        await asyncio.sleep(0.01)
                    reader, writer = await asyncio.open_unix_connection(
                        f"/proc/self/fd/{fd}/{path.name}"
                    )
                    try:
                        if allowed:
                            writer.write(b"only-synthetic")
                            await writer.drain()
                            writer.write_eof()
                        assert await reader.read() == (b"fixed-backend" if allowed else b"")
                    finally:
                        writer.close()
                        await writer.wait_closed()
            finally:
                os.close(fd)
                bridge.cancel()
                with suppress(asyncio.CancelledError):
                    await bridge
            assert not path.exists()
            assert connects == ([True] if allowed else [])
            assert received == ([b"only-synthetic"] if allowed else [])

    asyncio.run(run())


def test_bridge_never_unlinks_or_replaces_an_existing_socket_path(tmp_path):
    root = tmp_path / "relay"
    root.mkdir(mode=0o700)
    path = root / "test-lane.sock"
    path.write_text("keep")
    with pytest.raises(OSError):
        asyncio.run(serve(root, "test-lane", 18292, 110000))
    assert path.read_text() == "keep"
