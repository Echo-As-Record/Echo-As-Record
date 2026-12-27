"""用输入样本核对授权交集，不依赖声明中的条件分组或排序。"""

import unittest
from itertools import product

from src.eupho_core.processing.declarations import InputRule, OutputRule, ProcessorSpec
from src.eupho_core.processing.grants import (
    atoms,
    describe,
    intersect,
    needs_confirmation,
    permits,
)
from src.eupho_core.raw_data.models import RawData


def spec(*rules: InputRule) -> ProcessorSpec:
    return ProcessorSpec(
        service="lab.sample",
        version="1.0",
        inputs=list(rules),
        outputs=[OutputRule(type="reading", evidence="computed")],
    )


class GrantTest(unittest.TestCase):
    def test_crossed_restrictions_and_wildcards(self) -> None:
        by_format = InputRule(type="imu", formats=["lab.imu.v1", "lab.imu.v2"])
        by_media = InputRule(type="imu", media_types=["text/csv", "text/plain"])
        unformatted = InputRule(type="imu", unformatted=True)
        cases = [
            spec(InputRule(type="imu")),
            spec(by_format),
            spec(by_media),
            spec(unformatted),
            spec(unformatted, by_format, InputRule(type="location")),
            spec(by_format, by_media),
        ]
        samples = [
            RawData.model_construct(type=t, format=f, media_type=m)
            for t, f, m in product(
                ("imu", "location", "unknown"),
                (None, "lab.imu.v1", "lab.imu.v2", "other.imu.v1"),
                (None, "text/csv", "text/plain", "image/png"),
            )
        ]
        for old, new in product(cases, repeat=2):
            allowed = intersect(atoms(old), atoms(new))
            projected = describe(allowed)
            for raw in samples:
                expected = old.matches(raw) and new.matches(raw)
                self.assertEqual(permits(allowed, raw), expected)
                self.assertEqual(any(r.matches(raw) for r in projected), expected)
            self.assertEqual(
                needs_confirmation(allowed, new),
                any(new.matches(raw) and not old.matches(raw) for raw in samples),
            )

    def test_regrouping_is_not_expansion(self) -> None:
        media = ["audio/mp4", "audio/wav"]
        old = spec(*(InputRule(type="audio", media_types=[m]) for m in media))
        new = spec(InputRule(type="audio", media_types=media[::-1]))
        self.assertFalse(needs_confirmation(atoms(old), new))
        self.assertFalse(needs_confirmation(atoms(new), old))
