"""Run only the static stages of the portable R1 rejection set."""

import io
import json
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from ui.validate import Invalid, read_json, validate_bundle, validate_call, validate_page

ROOT = Path(__file__).resolve().parents[1] / "ui"
EXAMPLES = ROOT / "examples"


def set_pointer(obj, pointer, value):
    parts = pointer[1:].split("/")
    for raw in parts[:-1]:
        k = raw.replace("~1", "/").replace("~0", "~")
        obj = obj[int(k)] if isinstance(obj, list) else obj[k]
    obj[parts[-1]] = value


class StaticTest(unittest.TestCase):
    def setUp(self):
        self.page = read_json(EXAMPLES / "report.page.json")
        self.catalog = read_json(EXAMPLES / "catalog.json")
        self.calls = {x["id"]: x["request"] for x in read_json(EXAMPLES / "calls.json")}
        self.module = next(
            m for m in self.catalog["modules"] if m["id"] == self.calls["report.load"]["app_id"]
        )

    def test_two_domains_and_all_envelopes(self):
        validate_bundle(ROOT)
        self.assertEqual(len(self.calls), 9)
        for req in self.calls.values():
            validate_call(req)
        for name in ("report", "rehearsal"):
            module = next(
                m
                for m in self.catalog["modules"]
                if m["id"] == self.calls[name + ".load"]["app_id"]
            )
            page = read_json(EXAMPLES / (name + ".page.json"))
            old = deepcopy(page)
            validate_page(page, module)
            self.assertEqual(page, old)

    def test_other_declared_service_and_conditions(self):
        export = self.module["exports"][0]
        export["service"] = "example.calendar"
        for call in self.page["calls"].values():
            call["service"] = export["service"]
        self.page["actions"][0]["when"] = [
            {"op": "eq", "path": "view.date", "value": "2026-12-21"},
            {"op": "empty", "path": "data.load.report"},
        ]
        validate_page(self.page, self.module)
        export["slots"]["get"] = "delete"
        with self.assertRaises(Invalid) as error:
            validate_page(self.page, self.module)
        self.assertEqual(error.exception.stage, "semantic")

    def test_rejections(self):
        cases = read_json(ROOT / "cases/rejections.json")
        self.assertEqual([r["reject_at"] for r in cases[:18]], ["schema"] * 10 + ["semantic"] * 8)
        for row in cases[:18]:
            target = row["target"]
            page = target.endswith(".page")
            doc = deepcopy(self.page if page else self.calls[target])
            set_pointer(doc, row["set_pointer"], row["value"])
            with self.subTest(case=row["id"]):
                with self.assertRaises(Invalid) as exc:
                    if page:
                        validate_page(doc, self.module)
                    else:
                        validate_call(doc)
                self.assertEqual(exc.exception.stage, row["reject_at"])

    def test_strict_json(self):
        for raw in (
            b'{"x":{"a":1,"\\u0061":2}}',
            b'{"__proto__":{}}',
            b"[NaN]",
            b"[1e999]",
            b'"\\ud800"',
            b"\xff",
            b"{}" + b" " * 131071,
            b"[" * 35 + b"]" * 35,
        ):
            with (
                self.subTest(raw=raw[:24]),
                patch.object(Path, "open", return_value=io.BytesIO(raw)),
                self.assertRaises(Invalid),
            ):
                read_json(EXAMPLES / "catalog.json")

    def test_arguments_and_versions(self):
        request = self.calls["report.load"]
        for changes in (
            {"version": "01.0"},
            {"version": "4294967296.0"},
            {"method": "get\n"},
            {"service": "a." + "x" * 65},
            {"installation_id": True},
            {"arguments": {"token": "x"}},
            {"arguments": {"items": [{"caller": "forged"}]}},
            {"arguments": {"nested": {"prototype": 0}}},
            {"arguments": {"bad": float("inf")}},
            {"arguments": {"bad": object()}},
        ):
            with self.subTest(changes=changes), self.assertRaises(Invalid) as exc:
                validate_call(request | changes)
            self.assertEqual(exc.exception.stage, "schema")

    def test_protected_and_ambiguous_bindings(self):
        for pointer, value in [
            ("/schema_version", True),
            ("/actions/1/intent", "save"),
            ("/content/0/content/0/key", "title"),
            ("/document/source", "data.load.prototype"),
            ("/document/generation", "data.load.report"),
            ("/content/0/content/0/edit/0/max_chars", True),
            ("/actions/3/when", [{"path": "data.load.other", "op": "empty"}]),
            ("/actions/3/when", [{"path": "data.index.constructor", "op": "eq", "value": None}]),
            ("/calls/load/arguments", {"request_id": "view.date"}),
            (
                "/calls/index/arguments",
                {"user_context": "view.start_date", "until": "view.end_date"},
            ),
            (
                "/calls/delete/arguments",
                {"date": "view.date", "id": "data.revision", "base_revision": "data.id"},
            ),
        ]:
            page = deepcopy(self.page)
            set_pointer(page, pointer, value)
            with self.subTest(pointer=pointer), self.assertRaises(Invalid):
                validate_page(page, self.module)

    def test_manifest_and_catalog_must_agree(self):
        path = EXAMPLES / "report.package.toml"
        text = path.read_text("utf8")
        original = Path.open
        for before, after in [
            ('role = "app"', 'role = "processor"'),
            ('"./bin/daily_report"', '"../other"'),
            ('protocol = "1.0"', 'protocol = "1.1"'),
            ('version = "0.1.0"', 'version = "0.01.0"'),
            ("report.page.json", "../report.page.json"),
            ('["1.0"]', '["2.0"]'),
            ('"records.read"', '"other.read"'),
            ('save = "save"', 'save = "load"'),
        ]:
            self.assertIn(before, text)

            replacement = text.replace(before, after).encode()

            def altered(p, *args, content=replacement, **kwargs):
                return io.BytesIO(content) if p == path else original(p, *args, **kwargs)

            with (
                self.subTest(before=before),
                patch.object(Path, "open", altered),
                self.assertRaises(Invalid),
            ):
                validate_bundle(ROOT)

    def test_duplicate_identity(self):
        a, b = self.catalog["modules"]
        a["installation_id"] = b["installation_id"]
        with (
            patch.object(Path, "open", return_value=io.BytesIO(json.dumps(self.catalog).encode())),
            self.assertRaises(Invalid),
        ):
            validate_bundle(ROOT)
