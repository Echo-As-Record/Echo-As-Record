from __future__ import annotations

import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from unittest.mock import patch

from ear_contracts.module_policy import policy_enabled

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import ear_module_broker as broker


def setting(module: str, enabled: bool, revision: int) -> dict[str, object]:
    return {"op": "set", "id": module, "enabled": enabled, "expected_revision": revision}


def module_info(
    module: str, enabled: bool, revision: int, state: str, *, pending: bool = False
) -> dict[str, object]:
    return {
        "id": module,
        "category": "preprocessing",
        "enabled": enabled,
        "revision": revision,
        "state": state,
        "pending": pending,
    }


def ok(data: dict[str, object]) -> dict[str, object]:
    return {"ok": True, "data": data}


class BrokerTests(unittest.TestCase):
    def setUp(self) -> None:
        parent = self.enterContext(tempfile.TemporaryDirectory(prefix="ear-broker-"))
        self.directory = Path(parent) / "bind"
        self.state = self.directory / broker.STATE_NAME
        self.sock = self.directory / broker.SOCKET_NAME

    def run_broker(self) -> threading.Event:
        stop = threading.Event()
        failures: list[Exception] = []

        def run() -> None:
            try:
                broker.serve(self.directory, stop.is_set)
            except Exception as exc:
                failures.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()

        def cleanup() -> None:
            stop.set()
            thread.join(4)
            self.assertFalse(thread.is_alive())
            if failures:
                raise failures[0]

        self.addCleanup(cleanup)
        return stop

    def exchange(self, raw: bytes, *, wait_for_start: bool = False) -> object:
        deadline = time.monotonic() + 3
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5)
            while True:
                try:
                    client.connect(str(self.sock))
                    break
                except (ConnectionRefusedError, FileNotFoundError):
                    if not wait_for_start or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
            client.sendall(raw)
            client.shutdown(socket.SHUT_WR)
            with client.makefile("rb") as stream:
                frame = stream.readline(broker.MAX_BYTES + 1)
                self.assertTrue(frame.endswith(b"\n"))
                if len(raw) > broker.MAX_BYTES:
                    # Linux can reset after the error frame when excess input is unread.
                    with suppress(ConnectionResetError):
                        self.assertEqual(stream.read(1), b"")
                else:
                    self.assertEqual(stream.read(1), b"")
            return json.loads(frame)

    def exchange_json(self, raw: object, *, wait_for_start: bool = False) -> object:
        return self.exchange(json.dumps(raw).encode() + b"\n", wait_for_start=wait_for_start)

    @contextmanager
    def open_broker(self) -> Iterator[broker.Broker]:
        with broker._directory(self.directory, create=True) as fd, broker._lock(fd):
            yield broker.Broker(fd)

    def test_list_and_retired_modules(self):
        self.run_broker()
        self.assertEqual(
            self.exchange_json({"op": "list"}, wait_for_start=True),
            ok(
                {
                    "modules": [
                        module_info("recording_upload", True, 1, "running"),
                        module_info("location_upload", False, 1, "stopped"),
                    ]
                }
            ),
        )
        for name in ("legacy_ear", "librechat", "collect_librechat"):
            self.assertEqual(
                self.exchange_json(setting(name, True, 1)), {"ok": False, "code": "invalid_request"}
            )
        self.assertEqual(stat.S_IMODE(self.sock.stat().st_mode), 0o666)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o644)

    def test_close_protocol_to_extra_fields_bad_framing_and_operations(self) -> None:
        self.run_broker()
        self.exchange_json({"op": "list"}, wait_for_start=True)
        for raw in (
            b'{"op":"list","path":"/not-allowed"}\n',
            b'{"op":"list","op":"set"}\n',
            b'{"op":"list"}\n{"op":"list"}\n',
            b'{"op":"list"}',
            b'{"op":"list"}' + b" " * broker.MAX_BYTES + b"\n",
            b"[1]\n",
            b"\xff\n",
            b"GET / HTTP/1.0\n",
        ):
            with self.subTest(raw=raw[:80]):
                self.assertEqual(self.exchange(raw), {"ok": False, "code": "invalid_request"})
        for request in (
            {"op": "restart"},
            setting("arbitrary.service", False, 1),
            {**setting("recording_upload", False, 1), "unit": "something.service"},
            {**setting("recording_upload", False, 1), "command": "stop"},
            {**setting("recording_upload", False, 1), "path": "/not-allowed"},
            {**setting("recording_upload", False, 1), "enabled": 0},
            {**setting("recording_upload", False, 1), "expected_revision": True},
        ):
            with self.subTest(request=request):
                self.assertEqual(
                    self.exchange_json(request), {"ok": False, "code": "invalid_request"}
                )

    def test_incomplete_client_times_out_without_blocking_broker_indefinitely(self) -> None:
        with patch.object(broker, "FRAME_TIMEOUT", 0.15):
            self.run_broker()
            self.exchange_json({"op": "list"}, wait_for_start=True)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(2)
                client.connect(str(self.sock))
                client.sendall(b'{"op":"list"}')  # No newline and no write shutdown.
                with client.makefile("rb") as stream:
                    self.assertEqual(
                        json.loads(stream.readline()), {"ok": False, "code": "invalid_request"}
                    )
            self.assertTrue(self.exchange_json({"op": "list"}))

    def test_missing_malformed_or_unsafe_state_fails_closed(self) -> None:
        self.directory.mkdir()
        self.directory.chmod(0o711)  # Reproduce the broker's bind-directory permissions.
        self.state.write_text('{"results_enabled":true,"librechat":{"enabled":true}}')
        self.state.chmod(0o644)
        with self.assertRaises(ValueError), self.open_broker():
            self.fail("malformed state was accepted")
        self.state.unlink()
        outside = self.directory.parent / "outside"
        outside.write_text("untouched")
        self.state.symlink_to(outside)
        with self.assertRaises(PermissionError), self.open_broker():
            self.fail("state symlink was accepted")
        self.assertEqual(outside.read_text(), "untouched")
        self.state.unlink()
        os.mkfifo(self.state, 0o644)
        with self.assertRaises(PermissionError), self.open_broker():
            self.fail("fifo state accepted")
        self.state.unlink()
        self.directory.chmod(0o777)
        with self.assertRaises(PermissionError), self.open_broker():
            self.fail("unsafe directory accepted")

    def test_v2_never_enables_location_and_upgrades_on_explicit_change(self) -> None:
        self.directory.mkdir()
        self.directory.chmod(0o711)  # Reproduce the broker's bind-directory permissions.
        self.state.write_text(
            json.dumps(
                {
                    "version": 2,
                    "results_enabled": False,
                    "results_revision": 7,
                    "legacy_ear_enabled": False,
                    "legacy_ear_revision": 11,
                    "recording_upload_enabled": True,
                    "recording_upload_revision": 3,
                    "librechat": {"enabled": True, "revision": 17, "trigger": "idle"},
                }
            )
        )
        self.state.chmod(0o644)
        before = self.state.read_bytes()
        self.assertFalse(policy_enabled(self.directory, "location_upload"))
        with self.assertRaisesRegex(ValueError, "unknown module policy"):
            policy_enabled(self.directory, "results")  # type: ignore[reportArgumentType]
        with self.open_broker() as service:
            self.assertEqual(service.config.policy("location_upload"), (False, 1))
            self.assertEqual(
                service.handle(setting("location_upload", True, 2)),
                {"ok": False, "code": "conflict"},
            )
            self.assertEqual(self.state.read_bytes(), before)
            self.assertEqual(
                service.handle(setting("location_upload", True, 1)),
                ok(module_info("location_upload", True, 2, "unknown")),
            )
            self.assertEqual(service.config.policy("recording_upload"), (True, 3))
            state = json.loads(self.state.read_bytes())
            self.assertIs(state["results_enabled"], False)
            self.assertEqual(state["results_revision"], 7)
            self.assertFalse(state["librechat"]["enabled"])
        self.assertTrue(policy_enabled(self.directory, "location_upload"))
        with self.open_broker() as reopened:
            self.assertEqual(
                reopened.handle(setting("location_upload", False, 2)),
                ok(module_info("location_upload", False, 3, "stopped")),
            )
        self.assertFalse(policy_enabled(self.directory, "location_upload"))

    def test_v2_and_v3_require_all_policy_fields_and_reject_invalid_types(self) -> None:
        with self.open_broker():
            v3 = json.loads(self.state.read_bytes())
        v2 = {key: value for key, value in v3.items() if not key.startswith("location_upload_")}
        v2["version"] = 2
        for valid in (v2, v3):
            cases = [
                ("legacy_ear_enabled", None),
                ("recording_upload_revision", None),
                ("legacy_ear_revision", True),
                ("recording_upload_enabled", 1),
                ("version", 1),  # Legacy files must not contain v2-only fields.
            ]
            if valid == v3:
                cases += [("location_upload_enabled", None), ("location_upload_revision", True)]
            for key, value in cases:
                with self.subTest(version=valid["version"], key=key, value=value):
                    invalid = {**valid, key: value}
                    if value is None:
                        del invalid[key]
                    self.state.write_text(json.dumps(invalid))
                    if key.startswith("location_upload_"):
                        with self.assertRaises(ValueError):
                            policy_enabled(self.directory, "location_upload")
                    with self.assertRaises(ValueError), self.open_broker():
                        self.fail("invalid policy state was accepted")

    def test_recovers_only_its_own_staging_file(self) -> None:
        with self.open_broker():
            pass
        snapshot = self.state.read_bytes()
        staging = self.directory / broker.STAGING_NAME
        staging.write_bytes(b"partial and never authoritative")
        staging.chmod(0o600)
        with self.open_broker():
            self.assertFalse(staging.exists())
            self.assertEqual(self.state.read_bytes(), snapshot)
        staging.symlink_to(self.state)
        with self.assertRaises(PermissionError), self.open_broker():
            self.fail("staging symlink was accepted")
        self.assertTrue(staging.is_symlink())
        self.assertEqual(self.state.read_bytes(), snapshot)

    def test_lock_and_existing_socket_are_not_replaced(self) -> None:
        with self.open_broker(), self.assertRaises(BlockingIOError):
            broker.serve(self.directory, lambda: True)
        self.sock.write_text("leave alone")
        with self.assertRaises(PermissionError):
            broker.serve(self.directory, lambda: True)
        self.assertEqual(self.sock.read_text(), "leave alone")
        self.sock.unlink()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as live:
            live.bind(str(self.sock))
            live.listen()
            with self.assertRaises(OSError):
                broker.serve(self.directory, lambda: True)
            self.assertTrue(self.sock.is_socket())
        # Socket inode left by a crashed listener is reclaimed.
        broker.serve(self.directory, lambda: True)
        self.assertFalse(self.sock.exists())
