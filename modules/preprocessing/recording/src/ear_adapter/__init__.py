"""Native recording recognition and publication."""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ear_adapter.config import ADAPTER_VERSION, AdapterConfig
    from ear_adapter.convert import FileRef
    from ear_adapter.publication import AlreadyIngested, Failed, Ingested, Pending


_EXPORTS = {
    "ADAPTER_VERSION": "ear_adapter.config",
    "AdapterConfig": "ear_adapter.config",
    "AlreadyIngested": "ear_adapter.publication",
    "Failed": "ear_adapter.publication",
    "FileRef": "ear_adapter.convert",
    "Ingested": "ear_adapter.publication",
    "Pending": "ear_adapter.publication",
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
    "Failed",
    "FileRef",
    "Ingested",
    "Pending",
]
