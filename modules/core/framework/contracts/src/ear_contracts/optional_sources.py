"""Trusted definitions of opt-in adapter sources (not in DEFAULT_REGISTRY)."""

from ear_librechat_contracts.chat import CHAT_DESCRIPTIONS
from ear_librechat_contracts.chat import CHAT_TYPES as CHAT_TYPES

from ear_contracts.registry import DataTypeSpec, Registry
from ear_contracts.source_evidence import SOURCE_EVIDENCE


def chat_specs() -> tuple[DataTypeSpec, ...]:
    return tuple(
        DataTypeSpec(
            name, "raw_record", "adapter", description=description, is_sequential_record=True
        )
        for name, description in CHAT_DESCRIPTIONS
    )


def chat_source_registry() -> Registry:
    """Add only the optional types; never rewrite existing core declarations."""
    return Registry({}).extend_core(*chat_specs())


SOURCE_EVIDENCE_SPEC = DataTypeSpec(SOURCE_EVIDENCE, "raw_record", "storage")


def source_evidence_registry() -> Registry:
    """Add the typed core evidence record without changing the default profile."""
    return Registry({}).extend_core(SOURCE_EVIDENCE_SPEC)
