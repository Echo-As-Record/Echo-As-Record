"""Opt-in generic evidence adapter for native recording."""

from .config import ChannelConfig, manifest, module_setting_declarations
from .projection import Channel, ChannelError, uploaded_recording
from .runner import Report, read_records, run_file, run_records

__all__ = [
    "Channel",
    "ChannelConfig",
    "ChannelError",
    "Report",
    "manifest",
    "module_setting_declarations",
    "read_records",
    "run_file",
    "run_records",
    "uploaded_recording",
]
