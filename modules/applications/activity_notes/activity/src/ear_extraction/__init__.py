"""Ear module ④. Inject a StorageClient and a module-⑦ ModelGateway."""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ear_extraction.domain import Command, Interval, Rule
    from ear_extraction.orchestration import ExtractionService

# A schema/validator submodule must not start unrelated service or legacy stacks.
_EXPORTS = {
    "Command": "ear_extraction.domain",
    "ExtractionService": "ear_extraction.orchestration",
    "Interval": "ear_extraction.domain",
    "Rule": "ear_extraction.domain",
}


def __getattr__(name: str):
    if name not in _EXPORTS:
        raise AttributeError(name)
    value = getattr(import_module(_EXPORTS[name]), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))


__all__ = ["Command", "ExtractionService", "Interval", "Rule"]
