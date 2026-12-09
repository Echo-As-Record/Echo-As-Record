"""Authorized relation types for the recording and location domains."""

from ear_contracts import Registry

from ear_storage_client import ProtocolError

DOMAINS = {
    "person": ("recording_attribution", "person_attribution"),
    "place": ("location_attribution", "place_attribution"),
}


def relation_for(registry: Registry, entity: str) -> str:
    owner, split_relation = DOMAINS[entity]
    spec = registry.data_types.get(entity)
    if spec is None or entity not in registry.core_types or spec.kind != "semantic":
        raise ProtocolError("attribution_profile_unavailable")
    if spec.writer != owner:
        raise ProtocolError("attribution_profile_invalid")
    relation = split_relation
    registered = registry.data_types.get(relation)
    if (
        registered is None
        or relation not in registry.core_types
        or registered.kind != "semantic"
        or registered.writer != spec.writer
    ):
        raise ProtocolError("attribution_profile_invalid")
    return relation


def relations_for(registry: Registry) -> tuple[str, str]:
    return relation_for(registry, "person"), relation_for(registry, "place")
