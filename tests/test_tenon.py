"""适配器边界；真实进程、HTTP 和 PostgreSQL 另由 tests/integration/tenon.py 验证。"""

import asyncio
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from src.ear_core.database import Database
from src.ear_core.processing.live_context import LiveContext
from src.ear_core.processing.registry import TASK_SERVICE
from src.ear_core.processing.runtime import ProcessorRuntime
from src.ear_core.tenon import Core
from src.tenon_rpc import LIMIT, Frame, Link, Rejected, encode
from tools.tenon_packages import build


class PackagingTest(unittest.TestCase):
    def test_source_package(self) -> None:
        source = Path(__file__).resolve().parents[1]
        manifest = tomllib.loads((source / "package.toml").read_text())
        (module,) = manifest["modules"]
        self.assertEqual(module["command"], ["./run"])
        self.assertEqual(module["startup_timeout_ms"], 300_000)
        files: list[str] = manifest["package"]["files"]
        self.assertEqual(len(files), len(set(files)))
        self.assertEqual(
            {name for name in files if not name.startswith(("src/", "contracts/"))},
            {"run", "vendor", "pyproject.toml", "uv.lock", ".python-version"},
        )
        for name in files:
            path = source / name
            self.assertTrue(path.is_dir() if name == "vendor" else path.is_file(), name)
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

    def test_allowlisted_packages_and_no_overwrite(self) -> None:
        with TemporaryDirectory() as d:
            packages = Path(d) / "临时 目录"
            build(packages)
            core = {p.name for p in (packages / "core").rglob("*") if p.is_file()}
            self.assertEqual({p.name for p in packages.iterdir()}, {"core"})
            self.assertTrue(
                {"run", "package.toml", "tenon_sdk.py", "TENON-LICENSE"} <= core
            )
            self.assertFalse(
                core
                & {
                    "config.toml",
                    "conversation_processor.py",
                    "tenon_conversation.py",
                    "tenon_speech.py",
                    "audio_decoder.py",
                    "speech_peer.py",
                    "moss_worker.py",
                    "audio_layout.py",
                    "speech_contract.py",
                    "stream.py",
                    "service.py",
                    "report.page.json",
                    "installation.py",
                }
            )
            with self.assertRaises(FileExistsError):
                build(packages)

    def test_standalone_core_assets_and_imports(self) -> None:
        # 在成品目录单独启动解释器；不能靠开发环境的 PYTHONPATH 或源码树补齐文件。
        with TemporaryDirectory() as tmp:
            packages = Path(tmp) / "独立 交付"
            build(packages)
            target = packages / "core"
            source = Path(__file__).resolve().parents[1]
            manifest = tomllib.loads((source / "package.toml").read_text())
            files: list[str] = manifest["package"].pop("files")
            del manifest["modules"][0]["startup_timeout_ms"]
            self.assertEqual(
                tomllib.loads((target / "package.toml").read_text()), manifest
            )
            self.assertEqual(
                {str(p.relative_to(target)) for p in target.rglob("*") if p.is_file()},
                {name for name in files if name.startswith(("src/", "contracts/"))}
                | {"package.toml", "run", "tenon_sdk.py", "TENON-LICENSE"},
            )
            for resource in (
                "contracts/ui/call.schema.json",
                "contracts/ui/page.schema.json",
                "src/ear_core/sql/schema.sql",
                "src/ear_core/sql/records.sql",
                "src/ear_core/sql/processing.sql",
                "src/ear_core/sql/apps.sql",
                "src/ear_core/sql/settings.sql",
                "src/ear_core/sql/v4_apps.sql",
            ):
                with self.subTest(resource=resource):
                    self.assertEqual(
                        (target / resource).read_bytes(),
                        (source / resource).read_bytes(),
                    )
            probe = """
from pathlib import Path
from src.ear_core import tenon, server, database
assert not Path("modules").exists()
from src import tenon_rpc
import tenon_sdk
for module in (tenon, server, database, tenon_rpc, tenon_sdk):
    assert Path(module.__file__).resolve().is_relative_to(Path.cwd())
assert '/info' in server.app.openapi()['paths']
"""
            subprocess.run(
                [sys.executable, "-B", "-E", "-s", "-c", probe],
                cwd=target,
                check=True,
                timeout=20,
            )


class LinkTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.reader = asyncio.StreamReader(limit=LIMIT)
        self.link = Link(self.reader, "lab.sample", "lab.sample.main")
        self.binding = {
            "provider": "lab.sample.main",
            "id": "original",
            "version": "1.0",
        }
        self.snapshot: Frame = {
            "service": "lab.sample",
            "revision": 1,
            "bindings": [self.binding],
        }
        self.link.refresh(self.snapshot)

    async def test_never_route_to_another_module_or_stale_binding(self) -> None:
        link = self.link
        self.assertEqual(link.binding, "original")
        link.refresh(
            self.snapshot
            | {
                "revision": 2,
                "bindings": [self.binding | {"provider": "other.module.main"}],
            }
        )
        self.assertIsNone(link.binding)
        link.refresh(self.snapshot)
        self.assertIsNone(link.binding)
        link.refresh(
            self.snapshot | {"revision": 3, "bindings": [self.binding | {"id": "new"}]}
        )
        with self.assertRaises(Rejected):
            await link.call("original", "process", {})
        with self.assertRaises(ValueError):
            link.refresh(
                self.snapshot
                | {"revision": 4, "bindings": [self.binding, self.binding]}
            )
        self.assertEqual(link.pending, {})

    async def test_protocol_rejects_bad_frames_and_duplicate_host_id(self) -> None:
        for bad in (
            b'{"jsonrpc":"2.0","id":1,"id":2,"result":{}}\n',
            b"{}\r\n",
            b'{"jsonrpc":"2.0","id":true,"result":{}}\n',
            b"\xff\n",
            b'{"jsonrpc":"2.0","id":1,"result":NaN}\n',
        ):
            self.reader.feed_data(bad)
            with self.assertRaises(ValueError):
                await self.link.read()
        request = encode({"method": "tenon.invoke", "id": 2, "params": {}})
        self.reader.feed_data(request + encode({"id": 2, "result": {}}) + request)
        await self.link.read()
        await self.link.read()
        with self.assertRaises(ValueError):
            await self.link.read()
        with self.assertRaises(ValueError):
            encode({"id": 1, "result": "x" * LIMIT})

    async def test_nested_parent_and_timeout_cancel_only_original(self) -> None:
        sent: list[Frame] = []

        async def send(v: Frame) -> None:
            sent.append(v)
            if v.get("method") == "tenon.call":
                self.link.pending[v["id"]].set_result({"id": v["id"], "result": {}})

        with patch.object(self.link, "send", side_effect=send):
            await self.link.call("original", "read", {"ticket": "test"}, parent=8)
            self.assertEqual(sent[0]["params"]["parent_id"], 8)
            with self.assertRaises(Rejected):
                await self.link.request("test", {}, timeout=0.02)
        self.assertEqual(sent[-1], {"method": "tenon.cancel", "params": {"id": 2}})
        self.assertEqual(self.link.pending, {})

    async def test_ear_limits_sdk_results_and_public_errors(self) -> None:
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
                await self.link.call("original", "process", {})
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
            "version": "3.0",
            "method": "open",
            "caller": {"module": "lab.sample.main", "instance": "one"},
            "arguments": {"handle": "test"},
        }
        for bad in (
            params | {"version": "1.0"},
            params | {"version": "1.1"},
            params | {"version": "2.0"},
            params | {"service": "ear.processing"},
            params | {"service": "ear.speech_input"},
            params | {"caller": {"module": "wrong.module.main", "instance": "one"}},
        ):
            with self.assertRaises(Rejected):
                await core.read(1, bad)
        active.invoke.assert_not_called()
        await core.read(1, params)
        active.invoke.assert_awaited_once_with(params)

    async def test_core_needs_no_default_processor_or_service(self) -> None:
        link = Link(asyncio.StreamReader())
        link.refresh(self.snapshot)
        self.assertIsNone(link.binding)
        self.assertEqual(
            link.select("lab.sample", "lab.sample.main", "1.0"), "original"
        )
        with self.assertRaises(Rejected):
            await link.call("original", "start", {})
