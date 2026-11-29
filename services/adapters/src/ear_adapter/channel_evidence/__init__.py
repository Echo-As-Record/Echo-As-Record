"""Opt-in generic evidence adapters for legacy Ear, native recording, and LibreChat."""

from .config import ChannelConfig, manifest, module_setting_declarations
from .projection import Channel, ChannelError, legacy_ear, librechat, uploaded_recording
from .runner import Report, read_records, run_file, run_records

__all__ = [
    "Channel",
    "ChannelConfig",
    "ChannelError",
    "Report",
    "legacy_ear",
    "librechat",
    "manifest",
    "module_setting_declarations",
    "read_records",
    "run_file",
    "run_records",
    "uploaded_recording",
]
