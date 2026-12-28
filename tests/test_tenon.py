"""适配器边界；真实进程、HTTP 和 PostgreSQL 另由 tests/integration/tenon.py 验证。"""

import asyncio
import subprocess
import tomllib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from src.eupho_core.database import Database
from src.eupho_core.processing.live_context import LiveContext
from src.eupho_core.processing.registry import TASK_SERVICE
from src.eupho_core.processing.runtime import ProcessorRuntime
from src.eupho_core.tenon import Core
from src.tenon_rpc import Frame, Link, Rejected


class PackagingTest(unittest.TestCase):
    def test_source_package(self) -> None:
        source = Path(__file__).resolve().parents[1]
        manifest = tomllib.loads((source / "package.toml").read_text())
        (module,) = manifest["modules"]
        self.assertEqual(module["command"], ["./run"])
        self.assertEqual(module["startup_timeout_ms"], 300_000)
        files = {"run", "pyproject.toml", "uv.lock", ".python-version"}
        folders = {"src/", "vendor/"}
        self.assertCountEqual(manifest["package"]["files"], files | folders)
        for name in files | folders:
            path = source / name
            self.assertTrue(path.is_dir() if name in folders else path.is_file(), name)
            self.assertFalse(path.is_symlink(), name)
        for arch in ("x86_64", "aarch64"):
            self.assertTrue(
                (source / f"vendor/uv-{arch}-unknown-linux-musl.tar.gz").is_file()
            )

    def test_source_launcher_requires_absolute_cache(self) -> None:
        source = Path(__file__).resolve().parents[1]
        for env in ({}, {"TENON_MODULE_CACHE": "."}):
            with self.subTest(env=env), TemporaryDirectory() as tmp:
                result = subprocess.run(
                    [source / "run", "--prewarm"],
                    cwd=tmp,
                    env=env,
                    check=False,
                    capture_output=True,
                    timeout=5,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"")
                self.assertFalse(list(Path(tmp).iterdir()))

    def test_source_assets(self) -> None:
        root = Path(__file__).resolve().parents[1]
        for resource in (
            "src/eupho_core/modules/bundles.py",
            "src/eupho_core/gateway/transfer.py",
            "src/eupho_core/sql/schema.sql",
            "src/eupho_core/sql/records.sql",
            "src/eupho_core/sql/processing.sql",
            "src/eupho_core/sql/apps.sql",
            "src/eupho_core/sql/settings.sql",
            "src/eupho_core/sql/admin_settings.sql",
            "src/eupho_core/sql/partial_results.sql",
        ):
            with self.subTest(resource=resource):
                self.assertTrue((root / resource).is_file())


class LinkTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.link = Link(asyncio.StreamReader())
        self.target = ("lab.sample", "lab.sample.main", "2.0")
        service, provider, version = self.target
        self.binding = {"provider": provider, "id": "original", "version": version}
        self.snapshot: Frame = {
            "service": service,
            "revision": 1,
            "bindings": [self.binding],
        }
        self.link.refresh(self.snapshot)

    async def test_call_requires_current_binding_for_explicit_target(self) -> None:
        link = self.link
        self.assertEqual(link.select(*self.target), "original")
        with patch.object(link, "request") as request:
            with self.assertRaises(Rejected):
                await link.call("original", "process", {})
            link.refresh(
                self.snapshot
                | {
                    "revision": 2,
                    "bindings": [self.binding | {"provider": "other.module.main"}],
                }
            )
            self.assertIsNone(link.select(*self.target))
            link.refresh(self.snapshot)
            self.assertIsNone(link.select(*self.target))
            with self.assertRaises(Rejected):
                await link.call("original", "process", {}, target=self.target)
            link.refresh(
                self.snapshot
                | {"revision": 3, "bindings": [self.binding | {"id": "new"}]}
            )
            self.assertEqual(link.select(*self.target), "new")
            with self.assertRaises(Rejected):
                await link.call("original", "process", {}, target=self.target)
            request.assert_not_awaited()
        self.assertEqual(link.pending, {})

    async def test_timeout_cancels_request_and_reports_interrupted(self) -> None:
        sent: list[Frame] = []
        with (
            patch.object(self.link, "send", side_effect=sent.append),
            self.assertRaises(Rejected) as ctx,
        ):
            await self.link.request("test", {}, timeout=0.02)
        self.assertEqual(ctx.exception.kind, "interrupted")
        request, cancel = sent
        self.assertEqual(
            cancel, {"method": "tenon.cancel", "params": {"id": request["id"]}}
        )
        self.assertEqual(self.link.pending, {})

    async def test_eupho_limits_sdk_results_and_public_errors(self) -> None:
        for reply, expected in (
            ({"result": 42}, "invalid-result"),
            (
                {"error": {"code": -32020, "data": {"type": "revision-conflict"}}},
                "revision-conflict",
            ),
            (
                {"error": {"code": -32020, "data": {"type": "demo.private"}}},
                "processor-unavailable",
            ),
            (
                {"error": {"code": -32003, "data": {"type": "revision-conflict"}}},
                "processor-unavailable",
            ),
            ({"error": {"code": -32004}}, "interrupted"),
        ):

            async def answer(frame: Frame, response: Frame = reply) -> None:
                self.link.pending[frame["id"]].set_result(
                    {"id": frame["id"], **response}
                )

            with (
                patch.object(self.link, "send", side_effect=answer),
                self.assertRaises(Rejected) as ctx,
            ):
                await self.link.call("original", "process", {}, target=self.target)
            self.assertEqual(ctx.exception.kind, expected)

    async def test_old_input_methods_never_route_to_task_context(self) -> None:
        core = Core(self.link)
        core.runtime = ProcessorRuntime(MagicMock(spec=Database), self.link)
        lane = MagicMock()
        active = MagicMock(spec=LiveContext)
        lane.active = active
        core.runtime.lanes["lab.sample.main"] = lane
        params: Frame = {
            "service": TASK_SERVICE,
            "version": "4.1",
            "method": "open",
            "caller": {"module": "lab.sample.main", "instance": "one"},
            "arguments": {"handle": "test", "pipe_id": "p1"},
        }
        for bad in (
            params | {"version": "1.0"},
            params | {"version": "1.1"},
            params | {"version": "2.0"},
            params | {"version": "3.0"},
            params | {"version": "4.0"},  # 旧客户端也由宿主按提供方实际版本 4.1 路由。
            params | {"service": "lab.processing"},
            params | {"service": "lab.other_input"},
            params | {"caller": {"module": "wrong.module.main", "instance": "one"}},
        ):
            with self.assertRaises(Rejected):
                await core.read(1, bad)
        active.invoke.assert_not_called()
        await core.read(1, params)
        active.invoke.assert_awaited_once_with(params)
