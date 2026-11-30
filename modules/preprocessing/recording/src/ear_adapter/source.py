"""Compatibility imports for :mod:`ear_adapter.source`."""

from ear_collect_legacy.source import (
    AudioAccessError,
    AudioLocator,
    EarSource,
    HttpEarSource,
    InboxAudioLocator,
    SourceProtocolError,
    SourceUnavailable,
)

__all__ = [
    "AudioAccessError",
    "AudioLocator",
    "EarSource",
    "HttpEarSource",
    "InboxAudioLocator",
    "SourceProtocolError",
    "SourceUnavailable",
]
