"""Read-side compatibility for the two storage ownership profiles.

An ACL-filtered registry is positive evidence only. An absent type is *never*
permission to guess a writer or retry the query against a different type.
This adapter selects reader shapes only; storage owns the authenticated profile
and grants, and the respective preprocessors own all business writes.
"""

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
    if spec.writer == "attribution":
        relation = "attribution"
    elif spec.writer == owner:
        relation = split_relation
    else:
        raise ProtocolError("attribution_profile_invalid")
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
    person, place = (relation_for(registry, domain) for domain in DOMAINS)
    if (person == "attribution") != (place == "attribution"):
        raise ProtocolError("attribution_profile_invalid")
    return person, place
