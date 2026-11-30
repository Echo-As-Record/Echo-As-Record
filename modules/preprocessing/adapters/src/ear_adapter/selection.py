"""Compatibility imports for :mod:`ear_adapter.selection`."""

from ear_collection.legacy_ear.selection import (
    InvalidCaptureSelection,
    capture_selection,
    validate_capture_id,
)

__all__ = [
    "InvalidCaptureSelection",
    "capture_selection",
    "validate_capture_id",
]
