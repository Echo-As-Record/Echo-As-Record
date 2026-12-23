"""适配器边界；真实进程、HTTP 和 PostgreSQL 另由 tenon_integration.py 验证。"""

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from processing import CONVERSATION
from processing_worker import Claim
from tenon_core import Core, Ticket
from tenon_packages import build
from tenon_rpc import LIMIT, Frame, Link, Rejected, encode


class PackagingTest(unittest.TestCase):
    def test_allowlisted_packages_and_no_overwrite(self) -> None:
        with TemporaryDirectory() as d:
            packages = Path(d) / "临时 目录"
            build(packages)
            core = {p.name for p in (packages / "core").iterdir()}
            processor = {p.name for p in (packages / "conversation").iterdir()}
            self.assertEqual(
                processor,
                {
                    "run",
                    "package.toml",
                    "tenon_rpc.py",
                    "tenon_conversation.py",
                    "conversation_processor.py",
                },
            )
            self.assertFalse(
                core
                & {"config.toml", "conversation_processor.py", "tenon_conversation.py"}
            )
            with self.assertRaises(FileExistsError):
                build(packages)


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
            encode({"result": "x" * LIMIT})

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
        with patch("tenon_core._read", return_value="synthetic") as read:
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
            patch("tenon_core.finish") as finish,
            patch("tenon_core.fail_claim") as fail,
        ):
            await core.dispatch(claim, "original")
            call.assert_awaited_once()
            assert call.await_args is not None
            args = call.await_args.args[2]
            self.assertEqual(list(json.loads(json.dumps(args))), ["ticket"])
            finish.assert_not_called()
            fail.assert_called_once_with(core.db, claim, "invalid-result")
            self.assertIsNone(core.ticket)
