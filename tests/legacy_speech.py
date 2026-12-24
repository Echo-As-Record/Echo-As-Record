"""只构造静态声明、不可服务的入口和历史记录。没有解码、识别或模块依赖。"""

import tomllib
from pathlib import Path
from typing import Any

from src.ear_core.modules.installation import fingerprint, package_proof
from tests.test_processor_delivery import proof, staged

SNAPSHOT = Path(__file__).with_name("fixtures") / "speech-v4.toml"
FORMAT = "demo.speech.v1"


def declaration() -> dict[str, Any]:
    return tomllib.loads(SNAPSHOT.read_text(encoding="utf-8"))


def schema() -> dict[str, Any]:
    spec = declaration()["modules"][0]["extensions"]["ear"]["processor"]
    return spec["formats"][0]["definition"]


def speech_package(base: Path, *, resident: bool = False) -> Path:
    manifest = SNAPSHOT.read_text(encoding="utf-8")
    if resident:
        manifest = manifest.replace(
            "测试替身（非识别）", "测试替身（非识别） · 同账号短时复用"
        ).replace(
            'context_fields = ["device_capture"]',
            'context_fields = ["scope", "device_capture"]',
        )
    return staged(base, manifest)


def execution(package: Path) -> str:
    return package_proof(proof(package), fingerprint(package))


def historical_row() -> dict[str, Any]:
    return {
        "type": "speech",
        "format": FORMAT,
        "evidence": "inferred",
        "started_at": "2026-12-17T10:00:00Z",
        "ended_at": "2026-12-17T10:00:01Z",
        "data": {
            "model": "synthetic-protocol-only",
            "window": 0,
            "first_frame": 0,
            "after_frame": 16000,
            "speaker": "S01",
            "text": "fixture",
        },
    }
