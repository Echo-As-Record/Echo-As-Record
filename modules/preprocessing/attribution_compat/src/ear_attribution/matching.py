"""Deterministic matching of synthetic or authorized raw inputs; no model calls."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Literal, TypeGuard

from ear_contracts import SemanticRecord, VersionRef
from ear_contracts.sequential import SequentialRecord
from ear_location_attribution.gps_input import InvalidLocationInput
from ear_location_attribution.gps_input import coordinates as gps_coordinates
from ear_location_attribution.gps_input import distance_m as distance_m
from ear_location_attribution.gps_matching import include_candidate, match_gps
from ear_recording_attribution.voice_matching import VoiceOptions, match_voice
from ear_recording_attribution.voice_scoring import ScoreDiagnostic
from ear_recording_attribution.voiceprint_input import InvalidVoiceprint
from ear_recording_attribution.voiceprint_input import vector as voice_vector
from ear_storage_client import DependencyInput, PermissionDenied, Query, Reader, iter_query

from ear_attribution.payloads import PAIRS, DomainError, references

# Well below the wire limit; bound the number of full reference payloads per read.
REFERENCE_READ_SIZE = 32


class _Omitted(Enum):
    VALUE = auto()


_OMITTED = _Omitted.VALUE


def _finite(value: object) -> TypeGuard[float]:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


@dataclass(frozen=True)
class MatchConfig:
    cosine_threshold: float
    gps_threshold_m: float
    unnamed_margin: float | _Omitted = _OMITTED
    named_threshold: float | _Omitted = _OMITTED
    named_margin: float | _Omitted = _OMITTED
    aggregation: Literal["max", "top_k_mean"] | _Omitted = _OMITTED
    top_k: int | _Omitted | None = _OMITTED
    safe_anonymous_reuse: bool | _Omitted = _OMITTED
    _voice: VoiceOptions | None = field(init=False, default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not _finite(self.cosine_threshold) or not -1 <= self.cosine_threshold <= 1:
            raise ValueError("cosine_threshold must be finite in [-1, 1]")
        if not _finite(self.gps_threshold_m) or self.gps_threshold_m < 0:
            raise ValueError("gps_threshold_m must be finite and nonnegative")

        u, n, m = self.unnamed_margin, self.named_threshold, self.named_margin
        aggregation, top_k, safe = self.aggregation, self.top_k, self.safe_anonymous_reuse
        options = (u, n, m, aggregation, top_k, safe)
        if all(value is _OMITTED for value in options):
            return
        if any(value is _OMITTED for value in options):
            raise ValueError("voice options must all be explicitly supplied")
        if not _finite(u) or u < 0:
            raise ValueError("unnamed_margin must be finite and nonnegative")
        if not _finite(n) or not -1 <= n <= 1:
            raise ValueError("named_threshold must be finite in [-1, 1]")
        if not _finite(m) or m < 0:
            raise ValueError("named_margin must be finite and nonnegative")
        if not isinstance(aggregation, str) or aggregation not in {"max", "top_k_mean"}:
            raise ValueError("invalid voice aggregation")
        if (aggregation == "top_k_mean" and (type(top_k) is not int or top_k < 1)) or (
            aggregation == "max" and top_k is not None
        ):
            raise ValueError("top_k must match aggregation")
        if type(safe) is not bool:
            raise ValueError("safe_anonymous_reuse must be bool")
        # At this point top_k can only be the validated int or None.
        object.__setattr__(
            self,
            "_voice",
            VoiceOptions(u, n, m, aggregation, top_k if type(top_k) is int else None, safe),
        )


def vector(record: SequentialRecord) -> tuple[str, tuple[float, ...]]:
    try:
        return voice_vector(record)
    except InvalidVoiceprint as exc:
        raise DomainError(str(exc)) from None


def coordinates(record: SequentialRecord) -> tuple[float, float]:
    try:
        return gps_coordinates(record)
    except InvalidLocationInput as exc:
        raise DomainError(str(exc)) from None


def reference_dependency(record: SemanticRecord) -> DependencyInput:
    fields = ("references", "is_unknown") if record.data_type == "place" else ("references",)
    return DependencyInput(
        VersionRef(data_type=record.data_type, id=record.id, version=record.version), fields
    )


@dataclass(frozen=True)
class Match:
    target_id: str | None
    dependencies: tuple[DependencyInput, ...]
    diagnostic: ScoreDiagnostic | None = None


def _reference_batches(
    reader: Reader,
    kind: str,
    dependencies: list[DependencyInput],
    include: Callable[[SemanticRecord, list[str]], bool] | None,
) -> Iterator[list[tuple[SemanticRecord, str]]]:
    pending: list[tuple[SemanticRecord, str]] = []
    try:
        for item in iter_query(reader, Query(kind, order="id")):
            if not isinstance(item, SemanticRecord):
                raise DomainError("invalid_candidate")
            refs = references(item)
            # Include empty and nonmatching candidates: their reference field was read.
            dependencies.append(reference_dependency(item))
            if include is not None and not include(item, refs):
                continue
            for id in refs:
                pending.append((item, id))
                if len(pending) == REFERENCE_READ_SIZE:
                    yield pending
                    pending = []
    except DomainError:
        # Preserve error precedence: validate the earlier refs before reporting
        # a later candidate's malformed payload.
        if pending:
            yield pending
        raise
    if pending:
        yield pending


def match(reader: Reader, subject: SequentialRecord, config: MatchConfig, unknown_id: str) -> Match:
    kind = PAIRS[subject.data_type]
    query_vector = vector(subject) if kind == "person" else None
    query_point = coordinates(subject) if kind == "place" else None
    candidates: list[tuple[SemanticRecord, SequentialRecord]] = []
    dependencies: list[DependencyInput] = []
    owners: dict[str, str] = {}

    def include_place(item: SemanticRecord, refs: list[str]) -> bool:
        try:
            return include_candidate(item, refs, unknown_id)
        except InvalidLocationInput as exc:
            raise DomainError(str(exc)) from None

    for group in _reference_batches(
        reader, kind, dependencies, include_place if kind == "place" else None
    ):
        try:
            rows = reader.get_many(list(dict.fromkeys(id for _, id in group)))
        except PermissionDenied as exc:
            if type(exc) is not PermissionDenied:
                raise
            # Bulk reads deny the whole group. On this exceptional path use the
            # same snapshot/ACL, in order, to preserve the first failing input.
            rows = None
        for owner, id in group:
            raw = reader.get(id) if rows is None else rows.get(id)
            if not isinstance(raw, SequentialRecord) or raw.data_type not in PAIRS:
                raise DomainError("invalid_subject")
            if raw.data_type != subject.data_type:
                raise DomainError("reference_type_mismatch")
            if id in owners:
                raise DomainError("reference_owner_conflict")
            owners[id] = owner.id
            candidates.append((owner, raw))
    # Being a reference takes precedence over distance/similarity.
    if subject.id in owners:
        return Match(owners[subject.id], tuple(dependencies))
    if query_vector is not None:
        try:
            return Match(
                *match_voice(
                    query_vector, candidates, dependencies, config.cosine_threshold, config._voice
                )
            )
        except InvalidVoiceprint as exc:
            raise DomainError(str(exc)) from None
    assert query_point is not None
    try:
        target = match_gps(query_point, candidates, config.gps_threshold_m)
    except InvalidLocationInput as exc:
        raise DomainError(str(exc)) from None
    return Match(target, tuple(dependencies))
