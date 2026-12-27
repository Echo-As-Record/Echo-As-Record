import tomllib
import unittest
from copy import deepcopy
from typing import Any

from src.eupho_core.processing.capabilities import parse_description
from src.eupho_core.processing.declarations import (
    InputRule,
    OutputRule,
    ProcessorSpec,
)
from src.eupho_core.raw_data.models import RawData


def _raw(kind: str, fmt: str | None = None, media: str | None = None) -> RawData:
    # 匹配只能读取这三个字段。
    return RawData.model_construct(type=kind, format=fmt, media_type=media)


def _example() -> dict[str, Any]:
    return tomllib.loads("""
        formats = [{name="shared.peak.v1",definition={type="object",properties={count={type="integer"}},required=["count"]},template="{count}"}]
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
    def test_description_without_installation(self) -> None:
        doc = _example()
        before = deepcopy(doc)
        spec = parse_description(doc).spec
        self.assertEqual(doc, before)
        self.assertEqual((spec.service, spec.version), ("eupho.processor", "2.0"))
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

    def test_unformatted_audio_input_ceiling(self) -> None:
        spec = ProcessorSpec(
            service="eupho.processor",
            version="2.0",
            inputs=[
                InputRule(
                    type="audio",
                    unformatted=True,
                    media_types=["audio/mp4", "audio/wav"],
                )
            ],
            outputs=[
                OutputRule(
                    type="speech", format="example.speech.v1", evidence="inferred"
                )
            ],
        )
        for media in ("audio/wav", "audio/mp4"):
            raw = _raw("audio", None, media)
            self.assertTrue(spec.matches(raw.model_copy(update={"file_name": None})))
            self.assertFalse(spec.matches(_raw("audio", "x.audio.v1", media)))
        self.assertFalse(spec.matches(_raw("audio")))
        self.assertFalse(spec.matches(_raw("audio", None, "audio/mpeg")))
        self.assertFalse(spec.matches(_raw("video", None, "audio/mp4")))
        self.assertTrue(spec.allows("speech", "example.speech.v1", "inferred"))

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
        data = parse_description(_example()).spec.model_dump()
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
