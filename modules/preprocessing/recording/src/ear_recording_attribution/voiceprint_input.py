"""Recording lane input and normalized voiceprint validation."""

import math

from ear_contracts.sequential import SequentialRecord

RECORDING_LANE = "recording"
RECORDING_KIND = "voiceprint"


class InvalidVoiceprint(ValueError):
    """A bounded voiceprint input error."""


def vector(record: SequentialRecord) -> tuple[str, tuple[float, ...]]:
    model = record.payload.get("model_version")
    embedding = record.payload.get("embedding")
    if not isinstance(model, str) or not model.strip() or not isinstance(embedding, dict):
        raise InvalidVoiceprint("invalid_embedding")
    values, shape = embedding.get("values"), embedding.get("shape")
    if (
        not isinstance(values, list)
        or not values
        or not isinstance(shape, list)
        or len(shape) != 1
        or type(shape[0]) is not int
        or shape[0] != len(values)
        or any(type(v) not in (int, float) for v in values)
    ):
        raise InvalidVoiceprint("invalid_embedding")
    try:
        v = tuple(float(x) for x in values)
    except (OverflowError, ValueError):
        raise InvalidVoiceprint("invalid_embedding") from None
    if not all(math.isfinite(x) for x in v) or max(map(abs, v)) == 0:
        raise InvalidVoiceprint("invalid_embedding")
    # Scale first: finite, very large/small vectors must not overflow/underflow.
    scale = max(map(abs, v))
    scaled = tuple(x / scale for x in v)
    norm = math.hypot(*scaled)
    return model, tuple(x / norm for x in scaled)
