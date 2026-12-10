"""适配器配置。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ear_recording_contracts.native_audio import NATIVE_ADAPTER_VERSION

ADAPTER_VERSION = NATIVE_ADAPTER_VERSION


@dataclass(frozen=True, slots=True)
class AdapterConfig:
    adapter_version: str = ADAPTER_VERSION
    channel: str = "octopus"
    user: str = "default"
    data_root: Path = field(default_factory=lambda: Path("~/.octopus/local").expanduser())
    """file_ref.path 相对于这个目录（术语表「大文件引用」）。"""
    collection_channel_id: str | None = field(default=None, kw_only=True)
