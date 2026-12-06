from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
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


class FakeHost:
    def __init__(self, state: broker.RunState = "running") -> None:
        self.snapshot = broker.Observation(state)
        self.calls: list[bool] = []
        self.accept = True

    def observe(self) -> broker.Observation:
        return self.snapshot

    def request(self, enabled: bool) -> bool:
        self.calls.append(enabled)
        return self.accept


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

    def run_broker(self, host: FakeHost) -> threading.Event:
        stop = threading.Event()
        failures: list[Exception] = []

        def run() -> None:
            try:
                broker.serve(self.directory, host, stop.is_set)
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
    def open_broker(self, host: FakeHost) -> Iterator[broker.Broker]:
        with broker._directory(self.directory, create=True) as fd, broker._lock(fd):
            yield broker.Broker(fd, host)

    def test_first_install_socket_permissions_defaults_and_cas(self) -> None:
        host = FakeHost("stopped")
        self.assertFalse(broker.check_enabled(self.directory))
        self.run_broker(host)
        old_librechat = module_info("librechat", True, 1, "stopped")
        legacy_ear = module_info("legacy_ear", True, 1, "manual")
        recording = module_info("recording_upload", True, 1, "running")
        location = module_info("location_upload", False, 1, "stopped")
        self.assertEqual(
            self.exchange_json({"op": "list"}, wait_for_start=True),
            ok({"modules": [old_librechat, legacy_ear, recording, location]}),
        )
        self.assertTrue(broker.check_enabled(self.directory))
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o711)
        self.assertEqual(stat.S_IMODE(self.sock.stat().st_mode), 0o666)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE((self.directory / broker.LOCK_NAME).stat().st_mode), 0o600)
        inode = self.state.stat().st_ino
        self.assertEqual(self.exchange_json(setting("librechat", True, 1)), ok(old_librechat))
        self.assertEqual(self.state.stat().st_ino, inode)
        self.assertEqual(
            self.exchange_json(setting("librechat", True, 0)), {"ok": False, "code": "conflict"}
        )
        for module in ("results", "activity_notes", "sequential_records"):
            self.assertEqual(
                self.exchange_json(setting(module, False, 1)),
                {"ok": False, "code": "invalid_request"},
            )
        self.assertEqual(self.state.stat().st_ino, inode)
        disabled = module_info("recording_upload", False, 2, "stopped")
        self.assertEqual(self.exchange_json(setting("recording_upload", False, 1)), ok(disabled))
        self.assertNotEqual(self.state.stat().st_ino, inode)
        self.assertEqual(
            self.exchange_json({"op": "list"}),
            ok({"modules": [old_librechat, legacy_ear, disabled, location]}),
        )
        self.assertEqual(host.calls, [])
        self.assertEqual(
            json.loads(self.state.read_bytes()),
            {
                "version": 3,
                "results_enabled": True,
                "results_revision": 1,
                "legacy_ear_enabled": True,
                "legacy_ear_revision": 1,
                "recording_upload_enabled": False,
                "recording_upload_revision": 2,
                "location_upload_enabled": False,
                "location_upload_revision": 1,
                "librechat": {"enabled": True, "revision": 1, "trigger": "idle"},
            },
        )

    def test_legacy_state_retains_policy_revisions_and_pending_intent_on_upgrade(self) -> None:
        self.directory.mkdir()
        self.directory.chmod(0o711)  # Reproduce the broker's bind-directory permissions.
        host = FakeHost()
        for trigger in ("queued", "submitted"):
            with self.subTest(trigger=trigger):
                legacy = {
                    "version": 1,
                    "results_enabled": False,
                    "results_revision": 17,
                    "librechat": {"enabled": False, "revision": 23, "trigger": trigger},
                }
                self.state.write_text(json.dumps(legacy))
                self.state.chmod(0o644)
                before = self.state.read_bytes()
                self.assertFalse(broker.check_enabled(self.directory))
                self.assertFalse(policy_enabled(self.directory, "location_upload"))
                self.assertTrue(policy_enabled(self.directory, "recording_upload"))
                with self.open_broker(host) as service:
                    self.assertEqual(service.config.trigger, trigger)
                    self.assertEqual(
                        service.handle({"op": "list"}),
                        ok(
                            {
                                "modules": [
                                    module_info("librechat", False, 23, "unknown", pending=True),
                                    module_info("legacy_ear", True, 1, "manual"),
                                    module_info("recording_upload", True, 1, "running"),
                                    module_info("location_upload", False, 1, "stopped"),
                                ]
                            }
                        ),
                    )
                    self.assertEqual(
                        service.handle(setting("legacy_ear", False, 2)),
                        {"ok": False, "code": "conflict"},
                    )
                    self.assertEqual(
                        service.handle(setting("results", False, 17)),
                        {"ok": False, "code": "invalid_request"},
                    )
                    self.assertEqual(self.state.read_bytes(), before)
                    self.assertEqual(
                        service.handle(setting("legacy_ear", False, 1)),
                        ok(module_info("legacy_ear", False, 2, "stopped")),
                    )
                    migrated = service.config
                self.assertEqual(
                    json.loads(self.state.read_bytes()),
                    {
                        **legacy,
                        "version": 3,
                        "legacy_ear_enabled": False,
                        "legacy_ear_revision": 2,
                        "recording_upload_enabled": True,
                        "recording_upload_revision": 1,
                        "location_upload_enabled": False,
                        "location_upload_revision": 1,
                    },
                )
                with self.open_broker(host) as reopened:
                    self.assertEqual(reopened.config, migrated)
                self.assertFalse(broker.check_enabled(self.directory))
        self.assertEqual(host.calls, [])

    def test_local_policies_toggle_independently_without_host_calls(self) -> None:
        host = FakeHost("failed")
        conflict = {"ok": False, "code": "conflict"}
        with (
            patch.object(host, "observe", wraps=host.observe) as observe,
            patch.object(host, "request", wraps=host.request) as request,
            self.open_broker(host) as service,
        ):
            for module in ("legacy_ear", "recording_upload"):
                disabled = ok(module_info(module, False, 2, "stopped"))
                self.assertEqual(service.handle(setting(module, False, 1)), disabled)
                inode = self.state.stat().st_ino
                self.assertEqual(service.handle(setting(module, True, 1)), conflict)
                self.assertEqual(service.handle(setting(module, False, 2)), disabled)
                self.assertEqual(self.state.stat().st_ino, inode)
            self.assertEqual(
                service.handle(setting("legacy_ear", True, 2)),
                ok(module_info("legacy_ear", True, 3, "manual")),
            )
            expected_policies = [
                module_info("legacy_ear", True, 3, "manual"),
                module_info("recording_upload", False, 2, "stopped"),
                module_info("location_upload", False, 1, "stopped"),
            ]
            self.assertEqual(
                service.handle({"op": "list"}),
                ok({"modules": [module_info("librechat", True, 1, "unknown"), *expected_policies]}),
            )
            observe.assert_not_called()
            request.assert_not_called()
        with self.open_broker(host) as reopened:
            reopened.poll()
            self.assertEqual(
                reopened.handle({"op": "list"}),
                ok({"modules": [module_info("librechat", True, 1, "failed"), *expected_policies]}),
            )
        self.assertEqual(host.calls, [])

    def test_durable_recovery_and_long_stop(self) -> None:
        host = FakeHost()
        with self.open_broker(host) as first:
            first.poll()
            self.assertEqual(
                first.handle(setting("librechat", False, 1)),
                ok(module_info("librechat", False, 2, "stopping", pending=True)),
            )
            self.assertEqual(
                first.handle(setting("recording_upload", False, 1)),
                ok(module_info("recording_upload", False, 2, "stopped")),
            )
            self.assertEqual(host.calls, [])  # State committed, but no dispatch before the poll.
            self.assertFalse(broker.check_enabled(self.directory))
        with self.open_broker(host) as recovered:
            self.assertEqual(recovered.config.trigger, "queued")
            recovered.poll()
            self.assertEqual(host.calls, [False])
            self.assertEqual(recovered.config.trigger, "submitted")
        host.snapshot = broker.Observation("stopping", True)
        with self.open_broker(host) as recovered:
            self.assertEqual(recovered.config.trigger, "submitted")
            for elapsed in (0, 650, 900):
                with patch.object(broker.time, "monotonic", return_value=elapsed):
                    recovered.poll()
            self.assertEqual(host.calls, [False])
            self.assertEqual(
                recovered.handle({"op": "list"}),
                ok(
                    {
                        "modules": [
                            module_info("librechat", False, 2, "stopping", pending=True),
                            module_info("legacy_ear", True, 1, "manual"),
                            module_info("recording_upload", False, 2, "stopped"),
                            module_info("location_upload", False, 1, "stopped"),
                        ]
                    }
                ),
            )
            host.snapshot = broker.Observation("stopped")
            recovered.poll()
            self.assertEqual(recovered.config.trigger, "idle")
            self.assertEqual(
                recovered.handle(setting("librechat", True, 2)),
                ok(module_info("librechat", True, 3, "starting", pending=True)),
            )
            self.assertTrue(broker.check_enabled(self.directory))
            recovered.poll()
            host.snapshot = broker.Observation("starting", True)
            recovered.poll()
            self.assertEqual(host.calls, [False, True])
            host.snapshot = broker.Observation("running")
            recovered.poll()
            self.assertEqual(recovered.config.trigger, "idle")
            self.assertEqual(
                recovered.handle({"op": "list"}),
                ok(
                    {
                        "modules": [
                            module_info("librechat", True, 3, "running"),
                            module_info("legacy_ear", True, 1, "manual"),
                            module_info("recording_upload", False, 2, "stopped"),
                            module_info("location_upload", False, 1, "stopped"),
                        ]
                    }
                ),
            )

    def test_pending_outage_and_latest_intent_wins(self) -> None:
        host = FakeHost()
        with self.open_broker(host) as service:
            service.handle(setting("librechat", False, 1))
            host.snapshot = broker.Observation()
            service.poll()
            self.assertEqual(
                service.handle(setting("librechat", False, 2)),
                ok(module_info("librechat", False, 2, "unknown", pending=True)),
            )
            self.assertEqual(host.calls, [])
            host.snapshot = broker.Observation("running")
            host.accept = False
            with patch.object(broker.time, "monotonic", return_value=100):
                service.poll()
                service.poll()
            self.assertEqual(host.calls, [False])
            self.assertEqual(service.config.trigger, "queued")
            service.handle(setting("librechat", True, 2))
            service.poll()
            self.assertEqual(service.config.trigger, "idle")
            self.assertEqual(host.calls, [False])

    def test_recovery_observes_accepted_job_or_completion_before_resubmitting(self) -> None:
        host = FakeHost()
        with self.open_broker(host) as service:
            service.handle(setting("librechat", False, 1))
        # Crash after the manager accepted a stop, before marking it submitted.
        host.snapshot = broker.Observation("running", True)
        with self.open_broker(host) as recovered:
            recovered.poll()
            self.assertEqual(recovered.config.trigger, "queued")
            host.snapshot = broker.Observation("stopped")
            recovered.poll()
            self.assertEqual(recovered.config.trigger, "idle")
        self.assertEqual(host.calls, [])

    def test_settled_failed_stop_does_not_reissue_or_claim_stopped(self) -> None:
        host = FakeHost()
        with self.open_broker(host) as service:
            service.handle(setting("librechat", False, 1))
            service.poll()
            host.snapshot = broker.Observation("failed")
            service.poll()
            self.assertEqual(
                service.handle(setting("librechat", False, 2)),
                ok(module_info("librechat", False, 2, "failed")),
            )
            service.poll()
            self.assertEqual(host.calls, [False])

    def test_close_protocol_to_extra_fields_bad_framing_and_operations(self) -> None:
        host = FakeHost()
        self.run_broker(host)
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
            {**setting("librechat", False, 1), "unit": "something.service"},
            {**setting("librechat", False, 1), "command": "stop"},
            {**setting("librechat", False, 1), "path": "/not-allowed"},
            {**setting("librechat", False, 1), "enabled": 0},
            {**setting("librechat", False, 1), "expected_revision": True},
        ):
            with self.subTest(request=request):
                self.assertEqual(
                    self.exchange_json(request), {"ok": False, "code": "invalid_request"}
                )
        self.assertEqual(host.calls, [])
        self.assertTrue(broker.check_enabled(self.directory))

    def test_incomplete_client_times_out_without_blocking_broker_indefinitely(self) -> None:
        host = FakeHost()
        with patch.object(broker, "FRAME_TIMEOUT", 0.15):
            self.run_broker(host)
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
        cli = ["--directory", str(self.directory), "check-enabled"]
        self.assertEqual(broker.main(cli), 1)
        self.state.write_text('{"results_enabled":true,"librechat":{"enabled":true}}')
        self.state.chmod(0o644)
        self.assertFalse(broker.check_enabled(self.directory))
        with self.assertRaises(ValueError), self.open_broker(FakeHost()):
            self.fail("malformed state was accepted")
        self.state.unlink()
        outside = self.directory.parent / "outside"
        outside.write_text("untouched")
        self.state.symlink_to(outside)
        self.assertFalse(broker.check_enabled(self.directory))
        with self.assertRaises(PermissionError), self.open_broker(FakeHost()):
            self.fail("state symlink was accepted")
        self.assertEqual(outside.read_text(), "untouched")
        self.state.unlink()
        os.mkfifo(self.state, 0o644)
        self.assertFalse(broker.check_enabled(self.directory))
        self.state.unlink()
        with self.open_broker(FakeHost()):
            self.assertEqual(broker.main(cli), 0)
        self.directory.chmod(0o777)
        self.assertEqual(broker.main(cli), 1)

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
        host = FakeHost()
        self.assertFalse(policy_enabled(self.directory, "location_upload"))
        with self.assertRaisesRegex(ValueError, "unknown module policy"):
            policy_enabled(self.directory, "results")  # type: ignore[reportArgumentType]
        with self.open_broker(host) as service:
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
            self.assertEqual(service.config.policy("legacy_ear"), (False, 11))
            self.assertEqual(service.config.policy("recording_upload"), (True, 3))
            state = json.loads(self.state.read_bytes())
            self.assertIs(state["results_enabled"], False)
            self.assertEqual(state["results_revision"], 7)
            self.assertEqual(service.config.revision, 17)
        self.assertTrue(policy_enabled(self.directory, "location_upload"))
        with self.open_broker(host) as reopened:
            self.assertEqual(
                reopened.handle(setting("location_upload", False, 2)),
                ok(module_info("location_upload", False, 3, "stopped")),
            )
        self.assertFalse(policy_enabled(self.directory, "location_upload"))
        self.assertEqual(host.calls, [])

    def test_v2_and_v3_require_all_policy_fields_and_reject_invalid_types(self) -> None:
        with self.open_broker(FakeHost()):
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
                    self.assertFalse(broker.check_enabled(self.directory))
                    if key.startswith("location_upload_"):
                        with self.assertRaises(ValueError):
                            policy_enabled(self.directory, "location_upload")
                    with self.assertRaises(ValueError), self.open_broker(FakeHost()):
                        self.fail("invalid policy state was accepted")

    def test_recovers_only_its_own_staging_file(self) -> None:
        host = FakeHost()
        with self.open_broker(host):
            pass
        snapshot = self.state.read_bytes()
        staging = self.directory / broker.STAGING_NAME
        staging.write_bytes(b"partial and never authoritative")
        staging.chmod(0o600)
        with self.open_broker(host):
            self.assertFalse(staging.exists())
            self.assertEqual(self.state.read_bytes(), snapshot)
        staging.symlink_to(self.state)
        with self.assertRaises(PermissionError), self.open_broker(host):
            self.fail("staging symlink was accepted")
        self.assertTrue(staging.is_symlink())
        self.assertEqual(self.state.read_bytes(), snapshot)

    def test_lock_and_existing_socket_are_not_replaced(self) -> None:
        with self.open_broker(FakeHost()), self.assertRaises(BlockingIOError):
            broker.serve(self.directory, FakeHost(), lambda: True)
        self.sock.write_text("leave alone")
        with self.assertRaises(PermissionError):
            broker.serve(self.directory, FakeHost(), lambda: True)
        self.assertEqual(self.sock.read_text(), "leave alone")
        self.sock.unlink()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as live:
            live.bind(str(self.sock))
            live.listen()
            with self.assertRaises(OSError):
                broker.serve(self.directory, FakeHost(), lambda: True)
            self.assertTrue(self.sock.is_socket())
        # Socket inode left by a crashed listener is reclaimed.
        broker.serve(self.directory, FakeHost(), lambda: True)
        self.assertFalse(self.sock.exists())


class SystemdHostTests(unittest.TestCase):
    def test_only_fixed_unit_commands_and_observed_states(self) -> None:
        def show(active: str, sub: str, job: str = "", load: str = "loaded") -> bytes:
            return f"LoadState={load}\nActiveState={active}\nSubState={sub}\nJob={job}\n".encode()

        host = broker.SystemdHost()
        examples = [
            (show("active", "running"), broker.Observation("running")),
            (show("inactive", "dead"), broker.Observation("stopped")),
            (show("active", "exited"), broker.Observation()),
            (show("deactivating", "stop-sigterm", "123"), broker.Observation("stopping", True)),
            (show("activating", "start"), broker.Observation("starting")),
            (show("failed", "failed"), broker.Observation("failed")),
            (show("inactive", "dead", load="not-found"), broker.Observation()),
            (show("active", "running", "corrupt"), broker.Observation()),
            (b"invalid", broker.Observation()),
        ]
        with patch.object(broker.subprocess, "run") as run:
            for stdout, expected in examples:
                run.return_value = subprocess.CompletedProcess([], 0, stdout)
                self.assertEqual(host.observe(), expected)
            run.return_value = subprocess.CompletedProcess([], 0)
            self.assertTrue(host.request(True))
            self.assertTrue(host.request(False))
            run.side_effect = subprocess.TimeoutExpired("systemctl", broker.HOST_TIMEOUT)
            self.assertEqual(host.observe(), broker.Observation())
            self.assertFalse(host.request(False))
            prefix = ("/usr/bin/systemctl", "--user")
            unit = ("ear-librechat-adapter.service",)
            show_args = (
                *prefix,
                "show",
                "--all",
                "--property=LoadState,ActiveState,SubState,Job",
                *unit,
            )
            self.assertEqual(
                [call.args[0] for call in run.call_args_list],
                [
                    *([show_args] * len(examples)),
                    (*prefix, "start", "--no-block", *unit),
                    (*prefix, "stop", "--no-block", *unit),
                    show_args,
                    (*prefix, "stop", "--no-block", *unit),
                ],
            )
            self.assertTrue(
                all(call.kwargs["timeout"] == broker.HOST_TIMEOUT for call in run.call_args_list)
            )


if __name__ == "__main__":
    unittest.main()
