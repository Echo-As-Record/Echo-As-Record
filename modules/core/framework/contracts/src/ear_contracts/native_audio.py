"""Legacy import location for the recording contract and common ID helper."""

from ear_contract_primitives.ids import deterministic_id
from ear_recording_contracts.native_audio import (
    NATIVE_ADAPTER_VERSION,
    NATIVE_PROFILE,
    NPU_MODEL_VERSION,
    NPU_PLACEMENT,
    native_input_key,
    parse_task_placement,
)

__all__ = [
    "NATIVE_ADAPTER_VERSION",
    "NATIVE_PROFILE",
    "NPU_MODEL_VERSION",
    "NPU_PLACEMENT",
    "deterministic_id",
    "native_input_key",
    "parse_task_placement",
]
