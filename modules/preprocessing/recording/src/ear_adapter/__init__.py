"""② 适配器：旧 Ear 的 Evidence → 统一输入格式的原始数据。"""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ear_adapter.config import ADAPTER_VERSION, AdapterConfig
    from ear_adapter.convert import Blocked, FileRef, Ready, Waiting, capture_records, readiness
    from ear_adapter.runtime import (
        AlreadyIngested,
        Failed,
        Ingested,
        Pending,
        Report,
        Runner,
        ingest_capture,
    )
    from ear_adapter.source import EarSource, HttpEarSource, InboxAudioLocator, SourceUnavailable

# A schema/validator submodule must not start unrelated service or legacy stacks.
_EXPORTS = {
    "ADAPTER_VERSION": "ear_adapter.config",
    "AdapterConfig": "ear_adapter.config",
    "AlreadyIngested": "ear_adapter.runtime",
    "Blocked": "ear_adapter.convert",
    "EarSource": "ear_adapter.source",
    "Failed": "ear_adapter.runtime",
    "FileRef": "ear_adapter.convert",
    "HttpEarSource": "ear_adapter.source",
    "InboxAudioLocator": "ear_adapter.source",
    "Ingested": "ear_adapter.runtime",
    "Pending": "ear_adapter.runtime",
    "Ready": "ear_adapter.convert",
    "Report": "ear_adapter.runtime",
    "Runner": "ear_adapter.runtime",
    "SourceUnavailable": "ear_adapter.source",
    "Waiting": "ear_adapter.convert",
    "capture_records": "ear_adapter.convert",
    "ingest_capture": "ear_adapter.runtime",
    "readiness": "ear_adapter.convert",
}


def __getattr__(name: str):
    if name not in _EXPORTS:
        raise AttributeError(name)
    value = getattr(import_module(_EXPORTS[name]), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))


__all__ = [
    "ADAPTER_VERSION",
    "AdapterConfig",
    "AlreadyIngested",
    "Blocked",
    "EarSource",
    "Failed",
    "FileRef",
    "HttpEarSource",
    "InboxAudioLocator",
    "Ingested",
    "Pending",
    "Ready",
    "Report",
    "Runner",
    "SourceUnavailable",
    "Waiting",
    "capture_records",
    "ingest_capture",
    "readiness",
]
