"""Legacy import location for the recording contract and common ID helper."""

from ear_contract_primitives.ids import deterministic_id
from ear_recording_contracts.native_audio import (
    NATIVE_ADAPTER_VERSION,
    NATIVE_PROFILE,
    native_input_key,
)

__all__ = ["NATIVE_ADAPTER_VERSION", "NATIVE_PROFILE", "deterministic_id", "native_input_key"]
