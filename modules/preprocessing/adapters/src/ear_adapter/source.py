"""Compatibility imports for :mod:`ear_adapter.source`."""

from ear_collection.legacy_ear.source import (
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
