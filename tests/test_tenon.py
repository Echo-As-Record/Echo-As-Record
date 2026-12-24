"""适配器边界；真实进程、HTTP 和 PostgreSQL 另由 tests/integration/tenon.py 验证。"""

import asyncio
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from src.ear_core.processing.tasks import CONVERSATION
from src.ear_core.processing.worker import Claim
from src.ear_core.tenon import Core, Ticket
from src.tenon_rpc import LIMIT, Frame, Link, Rejected, encode
from tools.tenon_packages import build


class PackagingTest(unittest.TestCase):
    def test_allowlisted_packages_and_no_overwrite(self) -> None:
        with TemporaryDirectory() as d:
            packages = Path(d) / "临时 目录"
            build(packages)
            core = {p.name for p in (packages / "core").rglob("*") if p.is_file()}
            processor = {p.name for p in (packages / "conversation").iterdir()}
            self.assertEqual(
                processor,
                {
                    "run",
                    "package.toml",
                    "tenon_rpc.py",
                    "tenon_sdk.py",
                    "TENON-LICENSE",
                    "tenon_conversation.py",
                    "conversation_processor.py",
                },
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
            for resource in (
                "package.toml",
                "contracts/ui/call.schema.json",
                "contracts/ui/page.schema.json",
                "src/ear_core/sql/schema.sql",
                "src/ear_core/sql/records.sql",
                "src/ear_core/sql/processing.sql",
                "src/ear_core/sql/apps.sql",
            ):
                with self.subTest(resource=resource):
                    self.assertEqual(
                        (target / resource).read_bytes(),
                        (source / resource).read_bytes(),
                    )
            probe = """
from pathlib import Path
from src.ear_core import tenon, server, database
from modules.speech import speech_contract
from src import tenon_rpc
import tenon_sdk
for module in (tenon, server, database, speech_contract, tenon_rpc, tenon_sdk):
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
        self.link = Link(self.reader, "demo.processor", CONVERSATION.id)
        self.binding = {"provider": CONVERSATION.id, "id": "original", "version": "1.0"}
        self.snapshot: Frame = {
            "service": "demo.processor",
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

    async def test_ticket_is_single_use_bound_and_not_an_account_selector(self) -> None:
        claim = MagicMock(spec=Claim, task=MagicMock())
        claim.task.processor = CONVERSATION.id
        core = Core(self.link)
        core.db = MagicMock()
        ticket = Ticket(claim, "original", "synthetic-ticket")
        core.ticket = ticket
        params: Frame = {
            "service": "ear.processing",
            "version": "1.0",
            "method": "read",
            "arguments": {"ticket": ticket.nonce},
            "caller": {"module": CONVERSATION.id, "instance": "test-instance"},
        }
        with patch("src.ear_core.tenon._read", return_value="synthetic") as read:
            for change in (
                {"arguments": {"ticket": "stale"}},
                {"arguments": {"ticket": ticket.nonce, "user_id": 1}},
                {"caller": {"module": "other.module.main", "instance": "x"}},
                {"method": "list"},
            ):
                with self.assertRaises(Rejected):
                    await core.read(1, params | change)
            self.link.binding = "another-instance"
            with self.assertRaises(Rejected):
                await core.read(1, params)
            read.assert_not_called()
            self.link.binding = "original"
            self.assertEqual(await core.read(1, params), {"text": "synthetic"})
            with self.assertRaises(Rejected):
                await core.read(1, params)
            read.assert_called_once_with(core.db, claim)

    async def test_no_result_without_read_and_no_identity_in_call(self) -> None:
        core = Core(self.link)
        core.db = MagicMock()
        claim = MagicMock(spec=Claim, task=MagicMock())
        claim.task.processor = CONVERSATION.id
        claim.task.processor_version = CONVERSATION.version
        with (
            patch.object(
                self.link, "call", new=AsyncMock(return_value={"records": []})
            ) as call,
            patch("src.ear_core.tenon.finish") as finish,
            patch("src.ear_core.tenon.fail_claim") as fail,
        ):
            await core.dispatch(claim, "original")
            call.assert_awaited_once()
            assert call.await_args is not None
            args = call.await_args.args[2]
            self.assertEqual(list(json.loads(json.dumps(args))), ["ticket"])
            finish.assert_not_called()
            fail.assert_called_once_with(core.db, claim, "invalid-result")
            self.assertIsNone(core.ticket)
