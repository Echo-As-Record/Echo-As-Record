"""Device exchange attachment metadata; business metadata remains in ear-contracts."""

import hashlib
import re
from dataclasses import dataclass

from ear_contracts.source_material import Material
from ear_materials.context_archive import MAX_CONTEXT_BYTES
from pydantic import ValidationError

from ear_device_exchange.registry import ExchangeError

MAX_ATTACHMENT_BYTES = 256 << 20
_FNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{index}" for prefix in ("COM", "LPT") for index in range(1, 10)
}


@dataclass(frozen=True, slots=True)
class Attachment:
    name: str
    size: int
    sha256: str

    @property
    def id(self) -> str:
        """EarLink v1 derives the file ID from the name and SHA-256 string."""
        return hashlib.sha256(f"{self.name}\0{self.sha256}".encode()).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class Submission:
    material: Material
    attachment: Attachment


def parse_submission(args: object) -> Submission:
    if not isinstance(args, dict) or set(args) != {"material", "attachment"}:
        raise ExchangeError("invalid_request")
    try:
        material = Material.model_validate(args["material"])
    except ValidationError:
        raise ExchangeError("invalid_request") from None
    item = args["attachment"]
    if not isinstance(item, dict) or set(item) != {"name", "size", "sha256"}:
        raise ExchangeError("invalid_request")
    name, size, sha256 = item["name"], item["size"], item["sha256"]
    if (
        not isinstance(name, str)
        or not _FNAME.fullmatch(name)
        or name.endswith(".")
        or name.split(".", 1)[0].upper() in _RESERVED
        or not isinstance(sha256, str)
        or not _DIGEST.fullmatch(sha256)
        or type(size) is not int
        or not 1 <= size <= MAX_ATTACHMENT_BYTES
    ):
        raise ExchangeError("invalid_request")
    if material.kind == "recording_context" and (
        material.version != 1
        or material.media_type != "application/gzip"
        or size > MAX_CONTEXT_BYTES
        or not name.endswith(".jsonl.gz")
    ):
        raise ExchangeError("invalid_request")
    if material.kind == "recording_audio" and (
        material.version != 1
        or (material.media_type, name.rsplit(".", 1)[-1])
        not in {("audio/mp4", "m4a"), ("audio/wav", "wav")}
    ):
        raise ExchangeError("invalid_request")
    return Submission(material, Attachment(name, size, sha256))
