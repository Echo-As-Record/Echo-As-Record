"""Offline integration tests for the synthetic app/processor examples."""

import json
import unittest
from unittest.mock import patch

from preview import EXAMPLES, PROFILES, Lab, runtime, source, validate


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.lab = Lab()
        self.raw_id = self.lab.ingest("alpha", "basic")

    def test_replay_and_new_batch(self):
        self.assertEqual(self.raw_id, self.lab.ingest("alpha", "basic"))
        self.assertEqual(len(self.lab.rows["alpha"]), 1)
        first = self.lab.process("alpha", self.raw_id, "first")
        self.assertEqual(first, self.lab.process("alpha", self.raw_id, "first"))
        second = self.lab.process("alpha", self.raw_id, "again")
        self.assertNotEqual(first["batch_id"], second["batch_id"])
        rows = self.lab.rows["alpha"]
        self.assertEqual(len(rows), 9)
        self.assertEqual(len({r["id"] for r in rows}), 9)
        self.assertEqual({r["raw_data_id"] for r in rows}, {self.raw_id})
        self.assertIsNone(rows[0]["batch_id"])
        self.assertEqual(rows[1]["producer"], "demo.conversation.main")
        self.assertEqual(rows[1]["content"], "用户发言：如何把书单按阅读日期排序？")
        with self.assertRaisesRegex(ValueError, "task_conflict"):
            self.lab.process("alpha", self.lab.ingest("alpha", "part1"), "first")

    def test_reject_changed_payload_and_forged_results(self):
        meta, data = source("basic")
        with (
            patch("preview.source", return_value=(meta, data + b" ")),
            self.assertRaisesRegex(ValueError, "raw_data_conflict"),
        ):
            self.lab.ingest("alpha", "basic")
        for row in (
            {"id": "spoof"},
            {"content": " "},
            {"evidence": "unknown"},
            {"started_at": meta["ended_at"]},
            {"ended_at": meta["started_at"]},
        ):
            proposal = dict(
                type="text",
                content="ok",
                started_at=meta["started_at"],
                ended_at=None,
                evidence="observed",
            )
            with self.subTest(row=row), self.assertRaises(ValueError):
                validate([proposal, proposal | row], meta)

    def test_two_processors_same_input(self):
        result = self.lab.process("alpha", self.raw_id, "size", EXAMPLES / "minimal-processor")
        self.assertIn("4 条消息", result["records"][0]["content"])
        self.assertEqual(len(self.lab.process("alpha", self.raw_id, "text")["records"]), 4)

    def test_empty_vs_failure(self):
        empty = self.lab.ingest("alpha", "empty")
        self.assertEqual(self.lab.process("alpha", empty, "a")["status"], "no_results")
        broken = self.lab.ingest("alpha", "invalid")
        with self.assertRaisesRegex(runtime.PreviewError, "invalid message text"):
            self.lab.process("alpha", broken, "b")
        self.assertEqual(len(self.lab.rows["alpha"]), 3)
        self.assertNotIn(("alpha", "b"), self.lab.done)

    def test_segments_and_roles(self):
        def process(name):
            return self.lab.process("alpha", self.lab.ingest("alpha", name), name)["records"]

        self.assertNotEqual(process("part1")[0]["raw_data_id"], process("part2")[0]["raw_data_id"])
        self.assertEqual(len(process("tool")), 2)
        self.assertIn("🍵", process("unicode")[0]["content"])
        before, after = process("midnight")
        boundary = "2026-12-21T16:00:00.000000Z"
        self.assertLess(before["started_at"], boundary)
        self.assertGreater(after["started_at"], boundary)

    def test_two_users_and_three_independent_reads(self):
        other = self.lab.ingest("beta", "other")
        self.lab.process("beta", other, "same")
        self.lab.process("alpha", self.raw_id, "same")
        with self.assertRaises(ValueError):
            self.lab.inspect("alpha", other, "full")
        for profile, allowed in PROFILES.items():
            result = self.lab.inspect("alpha", self.raw_id, profile)
            self.assertNotIn("雨天路线", json.dumps(result, ensure_ascii=False))
            for name in ("records", "metadata", "content"):
                self.assertEqual("error" not in result[name], name in allowed)
        result = self.lab.inspect("beta", other, "full")
        self.assertEqual(len(result["records"]["items"]), 2)
        self.assertEqual(len(result["metadata"]["items"][0]), 14)
        self.assertIn("雨天路线", result["content"]["text"])
        self.assertNotIn("书单", str(result))

    def test_piped_fragment_id_and_validation(self):
        from uuid import UUID

        _, data = source("basic")
        trial = self.lab.ingest("alpha", data)
        self.assertEqual(UUID(trial).version, 7)
        self.assertNotEqual(trial, self.raw_id)
        self.assertNotEqual(trial, self.lab.ingest("alpha", data))
        with self.assertRaises(ValueError):
            self.lab.ingest("alpha", b" " * 65537)
        for change in ("duplicate", "end", "role", "private"):
            d = json.loads(data)
            if change == "duplicate":
                d["messages"].append(d["messages"][0])
            elif change == "end":
                d["messages"][0]["timestamp"] = d["ended_at"]
            elif change == "role":
                d["messages"][0]["role"] = "hidden"
            else:
                d["unexpected"] = "ignored?"
            raw = self.lab.ingest("alpha", json.dumps(d).encode())
            with self.subTest(change=change), self.assertRaises(runtime.PreviewError):
                self.lab.process("alpha", raw, change)


class CommandTests(unittest.TestCase):
    def test_offline_adapter_from_another_directory(self):
        import subprocess
        import sys
        from tempfile import TemporaryDirectory

        from preview import ROOT, uploader

        meta, payload = source("basic")
        self.assertEqual(meta["sha256"], uploader.SAMPLE_SHA256)
        with TemporaryDirectory() as cwd:
            cmd = [sys.executable, str(ROOT / "preview.py"), "process", "--synthetic-stdin"]
            result = subprocess.run(
                cmd, cwd=cwd, input=payload, capture_output=True, timeout=15, check=True
            )
            records = json.loads(result.stdout)["records"]
            self.assertEqual(len(records), 4)
            self.assertNotEqual(records[0]["raw_data_id"], meta["id"])
            failure = subprocess.run(
                cmd, cwd=cwd, input=b"{", capture_output=True, timeout=15, check=False
            )
            self.assertNotEqual(failure.returncode, 0)
            self.assertEqual(failure.stdout, b"")

    def test_portable_vectors(self):
        from preview import ROOT

        def fixture(name):
            return json.loads((ROOT / "fixtures" / name).read_text("utf-8"))

        self.assertEqual(source("basic")[0], fixture("basic.metadata.json"))
        lab = Lab()
        key = lab.ingest("alpha", "basic")
        lab.process("alpha", key, "fixture")
        expected = fixture("basic.records.json")
        for actual, example in zip(lab.rows["alpha"], expected, strict=True):
            self.assertEqual(actual["batch_id"] is None, example["batch_id"] is None)
            for field in ("id", "updated_at", "batch_id"):
                actual.pop(field)
                example.pop(field)
            self.assertEqual(actual, example)
