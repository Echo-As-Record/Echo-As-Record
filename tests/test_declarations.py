import json
import tomllib
import unittest
from copy import deepcopy
from pathlib import Path
from typing import Any

from modules.speech import speech_contract
from src.ear_core.processing.declarations import (
    InputRule,
    OutputRule,
    ProcessorSpec,
    parse_processor,
)
from src.ear_core.raw_data.models import RawData

_MODULES = Path(__file__).resolve().parents[1] / "modules"


def _builtin(name: str) -> dict[str, Any]:
    with (_MODULES / name / "package.toml").open("rb") as file:
        return tomllib.load(file)


def _raw(kind: str, fmt: str | None = None, media: str | None = None) -> RawData:
    # 匹配只能读取这三个字段。
    return RawData.model_construct(type=kind, format=fmt, media_type=media)


def _example() -> dict[str, Any]:
    return tomllib.loads("""
        manifest_version = 1
        [package]
        namespace = "third_party"
        id = "sensor"
        version = "2.0.0"
        [[modules]]
        id = "reader"
        name = "合成读数"
        version = "1.2.3-rc.1+test"
        protocol = "1.0"
        command = ["./not-installed"]
        [modules.provides]
        "sample.reader" = ["1.2", "2.0"]
        [modules.extensions.ear]
        version = 1
        role = "processor"
        permissions = []
        [modules.extensions.ear.processor]
        service = "sample.reader"
        version = "1.2"
        inputs = [
            { type = "imu", formats = ["x.imu.v1", "x.imu.v2"], media_types = ["text/csv", "text/plain"] },
            { type = "imu", media_types = ["text/csv", "application/vnd.x+json"] },
            { type = "motion" },
        ]
        outputs = [
            { type = "peak", format = "shared.peak.v1", evidence = "computed" },
            { type = "note", evidence = "observed" },
        ]
    """)


class DeclarationTest(unittest.TestCase):
    def test_static_parse_without_installation_or_local_format_definition(self) -> None:
        doc = _example()
        before = deepcopy(doc)
        declared = parse_processor(doc)
        self.assertEqual(doc, before)
        self.assertEqual(declared.id, "third_party.sensor.reader")
        self.assertEqual(declared.name, "合成读数")
        self.assertEqual(declared.version, "1.2.3-rc.1+test")
        self.assertEqual(declared.formats, [])
        spec = declared.spec
        self.assertEqual((spec.service, spec.version), ("sample.reader", "1.2"))
        self.assertEqual(ProcessorSpec.model_validate(spec.model_dump()), spec)
        self.assertTrue(spec.matches(_raw("motion")))
        self.assertTrue(spec.matches(_raw("motion", "x.motion.v3", "video/mp4")))
        self.assertTrue(spec.matches(_raw("imu", None, "application/vnd.x+json")))
        self.assertTrue(spec.matches(_raw("imu", "x.imu.v2", "text/plain")))
        self.assertTrue(spec.matches(_raw("imu", "x.imu.v1", "text/csv")))
        self.assertFalse(spec.matches(_raw("imu", "x.imu.v1")))
        self.assertFalse(spec.matches(_raw("imu", None, "text/plain")))
        self.assertFalse(spec.matches(_raw("other", "x.imu.v2", "text/csv")))
        self.assertTrue(spec.allows("peak", "shared.peak.v1", "computed"))
        self.assertTrue(spec.allows("note", None, "observed"))
        self.assertFalse(spec.allows("peak", None, "computed"))
        self.assertFalse(spec.allows("note", "shared.peak.v1", "observed"))
        self.assertFalse(spec.allows("peak", "shared.peak.v1", "observed"))

    def test_builtin_conversation(self) -> None:
        conversation = parse_processor(_builtin("conversation"))
        self.assertEqual(conversation.id, "demo.conversation.main")
        self.assertEqual(conversation.name, "对话处理器")
        spec = conversation.spec
        self.assertEqual(spec.task_protocol, "1.0")
        self.assertEqual((spec.service, spec.version), ("demo.processor", "2.0"))
        self.assertTrue(
            spec.matches(_raw("agent_conversation", "demo.conversation.v1"))
        )
        self.assertFalse(spec.matches(_raw("agent_conversation")))
        self.assertFalse(
            spec.matches(_raw("agent_conversation", "demo.conversation.v2"))
        )
        self.assertEqual(
            spec.outputs, [OutputRule(type="conversation_message", evidence="observed")]
        )

    def test_builtin_speech_contract_is_exact(self) -> None:
        doc = _builtin("speech")
        before = deepcopy(doc)
        speech = parse_processor(doc)
        self.assertEqual(doc, before)
        self.assertEqual(speech.id, "demo.speech.main")
        spec = speech.spec
        self.assertEqual(spec.task_protocol, "1.0")
        self.assertEqual((spec.service, spec.version), ("demo.speech", "2.0"))
        for media in ("audio/wav", "audio/mp4"):
            self.assertTrue(spec.matches(_raw("audio", None, media)))
            self.assertFalse(spec.matches(_raw("audio", "x.audio.v1", media)))
        self.assertFalse(spec.matches(_raw("audio")))
        self.assertFalse(spec.matches(_raw("audio", None, "audio/mpeg")))
        self.assertFalse(spec.matches(_raw("video", None, "audio/mp4")))
        (fmt,) = speech.formats
        self.assertEqual(fmt.name, speech_contract.FORMAT)
        self.assertEqual(
            json.dumps(fmt.definition, sort_keys=True),
            json.dumps(speech_contract.schema(), sort_keys=True),
        )
        self.assertEqual(fmt.template, "{text}")
        self.assertEqual(
            spec.outputs,
            [OutputRule(type="speech", format=fmt.name, evidence="inferred")],
        )

    def test_strict_input_and_output_rules(self) -> None:
        invalid: list[dict[str, Any]] = [
            {},
            {"type": "Bad"},
            {"type": "*"},
            {"type": "a|b"},
            {"type": "-"},
            {"type": "a", "unformatted": 1},
            {"type": "a", "unformatted": "true"},
            {"type": "a", "unformatted": True, "formats": ["x.a.v1"]},
            {"type": "a", "formats": []},
            {"type": "a", "formats": ["x.a.v01"]},
            {"type": "a", "formats": ["x.a.v1"] * 2},
            {"type": "a", "formats": [None]},
            {"type": "a", "media_types": []},
            {"type": "a", "media_types": ["audio/wav"] * 2},
            {"type": "a", "media_type": "audio/mp4"},
        ]
        for mime in (
            "*",
            "-",
            "text/*",
            "audio/WAV",
            "a/b|c",
            "text/csv;charset=utf-8",
            None,
        ):
            invalid.append({"type": "a", "media_types": [mime]})
        for data in invalid:
            with self.subTest(input=data), self.assertRaises(ValueError):
                InputRule.model_validate(data)
        for patch in (
            {"type": "base"},
            {"type": "x.y"},
            {"format": "-"},
            {"evidence": "user_stated"},
            {"evidence": "unknown"},
            {"producer": "x"},
        ):
            with self.subTest(output=patch), self.assertRaises(ValueError):
                OutputRule.model_validate(
                    {"type": "note", "evidence": "observed", **patch}
                )

    def test_bounds_and_duplicate_rules(self) -> None:
        data = parse_processor(_example()).spec.model_dump()
        rule = {
            "type": "imu",
            "formats": [f"x.imu.v{i}" for i in range(16)],
            "media_types": [f"text/x-{i}" for i in range(8)],
        }
        ProcessorSpec.model_validate({**data, "inputs": [rule]})
        original = data["inputs"][0]
        reordered = {**original, "formats": original["formats"][::-1]}
        invalid: list[dict[str, Any]] = [
            {"inputs": []},
            {"outputs": []},
            {"inputs": [rule, {"type": "more"}]},
            {"inputs": [original, reordered]},
            {"outputs": data["outputs"] * 2},
            {
                "outputs": [
                    {"type": f"x{i}", "evidence": "computed"} for i in range(129)
                ]
            },
            {"version": "1.2.3"},
            {"version": "01.2"},
            {"version": "1.4294967296"},
            {"service": "bad"},
            {"service": "a." + "x" * 65},
            {"other": True},
        ]
        for patch in invalid:
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                ProcessorSpec.model_validate(data | patch)

    def test_reject_malformed_tenon_or_ear_declaration(self) -> None:
        invalid: list[tuple[str, Any]] = [
            ("manifest_version", True),
            ("manifest_version", 1.0),
            ("modules", []),
            ("modules", _example()["modules"] * 2),
            ("package.namespace", "bad.name"),
            ("package.id", 123),
            ("package.version", "01.0.0"),
            ("module.id", "x" * 65),
            ("module.name", " "),
            ("module.version", "1.0"),
            ("module.version", "1.0.0-01"),
            ("module.version", "18446744073709551616.0.0"),
            ("module.protocol", "2.0"),
            ("module.command", ["../run"]),
            ("module.extensions", {}),
            ("module.provides", {"sample.reader": "1.2"}),
            ("module.provides", {"sample.reader": ["1.2", "1.3"]}),
            ("module.provides", {"sample.reader": ["1.3"]}),
            ("module.provides", {"other.reader": ["1.2"]}),
            ("ear.version", True),
            ("ear.role", "app"),
            ("ear.egress_scopes", []),
            ("ear.permissions", ["records.read"]),
            ("ear.permissions", False),
            ("ear.processor", {}),
            ("processor.permissions", []),
            ("processor.formats", []),
        ]
        for path, bad in invalid:
            doc = _example()
            module = doc["modules"][0]
            ear = module["extensions"]["ear"]
            targets = {
                "": doc,
                "package": doc["package"],
                "module": module,
                "ear": ear,
                "processor": ear["processor"],
            }
            target, _, field = path.rpartition(".")
            targets[target][field] = bad
            with self.subTest(field=path, value=bad), self.assertRaises(ValueError):
                parse_processor(doc)

    def test_reject_external_invalid_or_duplicate_format_definitions(self) -> None:
        for patch in (
            {"definition": "schema.json"},
            {"definition": {"$ref": "file:///schema"}},
            {"definition": {"type": "string"}},
            {"template": "{text.upper()}"},
            {"name": "other.unused.v1"},
            {"file": "schema.py"},
        ):
            doc = _builtin("speech")
            formats = doc["modules"][0]["extensions"]["ear"]["processor"]["formats"]
            formats[0].update(patch)
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                parse_processor(doc)

        doc = _builtin("speech")
        doc["modules"][0]["extensions"]["ear"]["processor"]["formats"] *= 2
        with self.assertRaises(ValueError):
            parse_processor(doc)
