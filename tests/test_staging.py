"""分块候选只属于一个领取。匿名文件、额度、回执和事务发布分别验证。"""

import asyncio
import io
import subprocess
import sys
from collections.abc import Buffer, Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid7

from src.ear_core.common import API_PREFIX
from src.ear_core.processing import staging
from src.ear_core.processing.outcomes import complete, history
from src.ear_core.processing.staging import Candidates, Rows
from src.tenon_rpc import Frame, Rejected
from tests.live_support import LiveCase, accept, rpc

ITEM: Frame = {
    "type": "peak",
    "evidence": "computed",
    "started_at": "2026-12-24T01:30:00Z",
    "ended_at": None,
    "content": "合成候选",
}


def size(rows: Rows) -> int:
    return len(rows)


class CandidateTest(TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.claim = uuid7()
        self.parts = Candidates(self.claim, self.root)
        self.addCleanup(self.parts.close)

    def test_private_replay_and_seal(self) -> None:
        one = self.parts.append(0, [{"n": 1, "str": "样本"}], size)
        two = self.parts.append(1, [ITEM], size)
        self.assertEqual(self.parts.append(0, [{"str": "样本", "n": 1}], size), one)
        self.assertEqual(self.parts.count, 2)
        self.assertNotEqual(one.receipt, two.receipt)
        self.assertEqual(list(self.root.iterdir()), [])
        with self.assertRaises(ValueError):
            list(self.parts.batches(self.claim))
        for value in (1.0, True, 2):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.parts.append(0, [{"n": value, "str": "样本"}], size)
        for chunks, count, receipt in (
            (1, 2, two.receipt),
            (2, 1, two.receipt),
            (2, 2, one.receipt),
        ):
            with self.assertRaises(ValueError):
                self.parts.seal(chunks, count, receipt)
        self.parts.seal(2, 2, two.receipt)
        with self.assertRaises(ValueError):
            self.parts.append(2, [ITEM], size)
        with self.assertRaises(ValueError):
            list(self.parts.batches(uuid7()))
        self.assertEqual(
            list(self.parts.batches(self.claim)), [[{"n": 1, "str": "样本"}], [ITEM]]
        )
        self.parts.close()
        with self.assertRaises(ValueError):
            list(self.parts.batches(self.claim))

    def test_no_named_copy_even_if_process_exits(self) -> None:
        # os._exit 不运行 finally，文件生命周期必须由进程持有的描述符决定。
        code = """
from pathlib import Path
from uuid import uuid7
from src.ear_core.processing.staging import Candidates
import os, sys
root=Path(sys.argv[1])
s=Candidates(uuid7(),root)
s.append(0,[{"content":"synthetic"}],len)
assert not list(root.iterdir())
os._exit(42)
"""
        result = subprocess.run(
            [sys.executable, "-EBs", "-c", code, str(self.root)],
            cwd=Path(__file__).resolve().parents[1],
            timeout=8,
            check=False,
        )
        self.assertEqual(result.returncode, 42)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_quotas_apply_per_attempt_not_per_replay(self) -> None:
        for index in (-1, True, 1, 1.0):
            with self.assertRaises(ValueError):
                self.parts.append(index, [ITEM], size)
        for rows in ([], [ITEM] * 101, [ITEM | {"content": "猫" * 180000}]):
            with self.assertRaises(ValueError):
                self.parts.append(0, rows, size)
        first = self.parts.append(0, [ITEM], size)
        for limit, value in (
            ("MAX_BYTES", first.size),
            ("MAX_ROWS", 1),
            ("MAX_BLOCKS", 1),
            ("MAX_CONTENT", 1),
        ):
            with self.subTest(limit=limit), patch.object(staging, limit, value):
                self.assertEqual(self.parts.append(0, [ITEM], size), first)
                with self.assertRaises(ValueError):
                    self.parts.append(1, [ITEM], size)
        self.assertEqual(self.parts.count, 1)
        with self.assertRaises(ValueError):
            self.parts.seal(True, 1, first.receipt)
        with self.assertRaises(ValueError):
            self.parts.seal(1, True, first.receipt)

    def test_no_receipt_on_short_write_and_unreadable_after_damage(self) -> None:
        class Short(io.BytesIO):
            def write(self, data: Buffer, /) -> int:
                return super().write(bytes(data)[:-1])

        short = Short()
        with (
            patch.object(staging, "TemporaryFile", return_value=short),
            self.assertRaises(OSError),
        ):
            self.parts.append(0, [ITEM], size)
        self.assertEqual(self.parts.count, 0)
        self.parts.close()
        self.assertTrue(short.closed)
        for offset in (0, -1):
            with self.subTest(offset=offset):
                file = io.BytesIO()
                group = Candidates(self.claim, self.root)
                self.addCleanup(group.close)
                with patch.object(staging, "TemporaryFile", return_value=file):
                    token = group.append(0, [ITEM], size)
                group.seal(1, 1, token.receipt)
                if offset == 0:
                    file.seek(0)
                file.write(b"!")
                with self.assertRaises(OSError):
                    list(group.batches(self.claim))


class PublicationTest(LiveCase):
    def setUp(self) -> None:
        super().setUp()
        self.claim = self.begin()
        self.ctx = self.context(self.claim)
        self.parts = Candidates(self.claim.claim_id, self.base)
        self.addCleanup(self.parts.close)

    def publish(self, current: Callable[[], bool] = lambda: True) -> bool:
        return complete(
            self.db,
            self.lane.run,
            self.claim,
            self.parts,
            verified=True,
            current=current,
        )

    def records(self) -> list[Frame]:
        return (
            self.client.get(
                API_PREFIX + "/records",
                headers=self.headers,
                params={"processing_id": str(self.claim.task.id)},
            )
            .raise_for_status()
            .json()["items"]
        )

    def seal(self) -> None:
        for i in range(2):
            block = self.parts.append(
                i,
                [ITEM | {"content": str(i)}],
                self.ctx.validate_rows,
            )
            self.assertEqual(self.records(), [])
            if i == 1:
                self.parts.seal(2, 2, block.receipt)

    def test_atomic_visibility_and_lost_ack(self) -> None:
        self.seal()
        checks = 0

        def still_active() -> bool:
            nonlocal checks
            # 另一条 HTTP 连接在首块写入和终态已更新、事务未提交时都看不到候选。
            checks += 1
            self.assertEqual(self.records(), [])
            self.assertEqual(history(self.db, 1, self.claim.task.id).status, "running")
            return True

        self.assertTrue(self.publish(still_active))
        self.assertEqual(checks, 4)
        self.assertEqual({r["content"] for r in self.records()}, {"0", "1"})
        self.assertFalse(self.publish())
        task = history(self.db, 1, self.claim.task.id)
        self.assertEqual(
            (task.status, task.result_count, len(self.records())), ("succeeded", 2, 2)
        )

    def test_lost_binding_at_last_check_rolls_back_all_blocks(self) -> None:
        self.seal()
        checks = iter((True, True, True, False))
        self.assertFalse(self.publish(lambda: next(checks)))
        self.assertEqual(self.records(), [])
        self.assertEqual(history(self.db, 1, self.claim.task.id).status, "running")
        self.revoke()
        self.enable()
        self.assertFalse(self.publish())
        self.assertEqual(history(self.db, 1, self.claim.task.id).status, "cancelled")
        self.assertEqual(self.records(), [])

    def test_final_transaction_rechecks_output_and_rolls_back_first_block(self) -> None:
        self.parts.append(0, [ITEM], size)
        bad = [ITEM | {"raw_data_id": str(uuid7())}]
        with self.assertRaises(ValueError):
            self.ctx.validate_rows(bad)
        last = self.parts.append(1, bad, size)
        self.parts.seal(2, 2, last.receipt)
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(self.records(), [])
        self.assertEqual(history(self.db, 1, self.claim.task.id).status, "running")

    def test_last_file_block_truncated_after_first_insert(self) -> None:
        file = io.BytesIO()
        with patch.object(staging, "TemporaryFile", return_value=file):
            self.seal()
        file.truncate(file.tell() - 1)
        with self.assertRaises(OSError):
            self.publish()
        self.assertEqual(self.records(), [])
        self.assertEqual(history(self.db, 1, self.claim.task.id).status, "running")

    def test_old_chunks_cannot_follow_a_retry_with_the_same_task_id(self) -> None:
        self.seal()
        self.lane.fail(self.claim, "interrupted")
        fresh = self.retry(self.claim)
        with self.assertRaises(ValueError):
            complete(
                self.db,
                self.lane.run,
                fresh,
                self.parts,
                verified=True,
                current=lambda: True,
            )
        self.assertFalse(self.publish())
        self.assertEqual(self.records(), [])
        self.assertTrue(
            complete(
                self.db, self.lane.run, fresh, [], verified=True, current=lambda: True
            )
        )
        self.assertEqual(history(self.db, 1, fresh.task.id).result_count, 0)

    def test_staging_before_eof_does_not_waive_source_receipt(self) -> None:
        async def scenario() -> None:
            ctx = self.ctx
            auth = await accept(ctx)
            part = rpc("stage", auth | {"index": 0, "records": [ITEM]})
            for obsolete in ("1.0", "1.1"):
                with self.assertRaises(Rejected):
                    await ctx.invoke(part | {"version": obsolete})
            self.assertIsNone(ctx.staged)
            left, right = await asyncio.gather(ctx.invoke(part), ctx.invoke(part))
            self.assertEqual(left, right)
            self.assertEqual((left["index"], left["count"]), (0, 1))
            self.assertEqual(await asyncio.to_thread(self.records), [])
            with self.assertRaises(Rejected):
                await ctx.invoke(
                    rpc(
                        "complete",
                        auth
                        | {
                            "chunks": 1,
                            "count": 1,
                            "receipt": left["receipt"],
                            "size": ctx.raw.file_size_bytes,
                            "sha256": ctx.raw.sha256,
                        },
                    )
                )
            self.assertEqual(ctx.failure, "invalid-result")
            self.assertIsNone(ctx.rows)
            self.assertFalse(ctx.verified)

        self.portal.call(scenario)

    def test_revocation_after_staging_blocks_both_next_block_and_publication(
        self,
    ) -> None:
        auth = self.portal.call(accept, self.ctx)
        part = rpc("stage", auth | {"index": 0, "records": [ITEM]})
        first = self.portal.call(self.ctx.invoke, part)
        self.revoke()
        self.enable()
        with self.assertRaises(Rejected):
            self.portal.call(
                self.ctx.invoke, rpc("stage", auth | {"index": 1, "records": [ITEM]})
            )
        assert self.ctx.staged
        self.ctx.staged.seal(1, 1, first["receipt"])
        self.assertFalse(
            complete(
                self.db,
                self.lane.run,
                self.claim,
                self.ctx.staged,
                verified=True,
                current=lambda: True,
            )
        )
        self.assertEqual(self.records(), [])
        self.assertEqual(history(self.db, 1, self.claim.task.id).status, "cancelled")
