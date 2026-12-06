"""Chat registration is opt-in; the provenance envelope confers no writer rights."""

from dataclasses import replace

import pytest
from ear_contracts import DEFAULT_REGISTRY, Registry
from ear_contracts.optional_sources import CHAT_TYPES, chat_specs
from librechat_adapter.registry import with_chat_types


def test_install_does_not_enable_chat_in_default_registry() -> None:
    assert not set(CHAT_TYPES).intersection(DEFAULT_REGISTRY.data_types)
    registry = with_chat_types()
    assert with_chat_types(registry) is registry
    for name in CHAT_TYPES:
        assert registry.is_core(name)
        assert registry.writer_of(name) == "adapter"
        assert registry.get(name).is_sequential_record


def test_chat_registration_cannot_adopt_untrusted_or_incompatible_spec() -> None:
    chat = chat_specs()[0]
    empty = Registry({})
    for registry in (
        empty.extend(chat),
        empty.extend_core(replace(chat, writer="api", is_sequential_record=False)),
        empty.extend_core(replace(chat, is_sequential_record=False)),
    ):
        with pytest.raises(ValueError):
            with_chat_types(registry)
