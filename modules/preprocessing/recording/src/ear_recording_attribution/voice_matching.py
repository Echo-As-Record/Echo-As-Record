"""Recording-specific matching and unmatched-person planning on a read-only view."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from ear_contracts import SemanticRecord, VersionRef, new_id
from ear_contracts.sequential import SequentialRecord
from ear_storage_client import Create, DependencyInput

from ear_recording_attribution.voice_scoring import (
    Reference,
    ScoreDiagnostic,
    decide,
    rank_identity_matches,
)
from ear_recording_attribution.voiceprint_input import vector


@dataclass(frozen=True)
class VoiceOptions:
    unnamed_margin: float
    named_threshold: float
    named_margin: float
    aggregation: Literal["max", "top_k_mean"]
    top_k: int | None
    safe_anonymous_reuse: bool


def match_voice(
    query_vector: tuple[str, tuple[float, ...]],
    candidates: list[tuple[SemanticRecord, SequentialRecord]],
    dependencies: list[DependencyInput],
    cosine_threshold: float,
    options: VoiceOptions | None,
) -> tuple[str | None, tuple[DependencyInput, ...], ScoreDiagnostic | None]:
    if options is not None:
        return _score_voice(query_vector, candidates, dependencies, cosine_threshold, options)

    # Exact legacy ordering and arithmetic.
    best: tuple[float, str] | None = None
    for owner, raw in candidates:
        model, values = vector(raw)
        if model != query_vector[0] or len(values) != len(query_vector[1]):
            continue
        similarity = math.fsum(a * b for a, b in zip(values, query_vector[1], strict=True))
        if similarity < cosine_threshold:
            continue
        proposal = (-similarity, owner.id)
        if best is None or proposal < best:
            best = proposal
    return best[1] if best is not None else None, tuple(dependencies), None


def _score_voice(
    query_vector: tuple[str, tuple[float, ...]],
    candidates: list[tuple[SemanticRecord, SequentialRecord]],
    dependencies: list[DependencyInput],
    cosine_threshold: float,
    options: VoiceOptions,
) -> tuple[str | None, tuple[DependencyInput, ...], ScoreDiagnostic]:
    model, query = query_vector
    scored: list[Reference] = []
    named: dict[str, bool] = {}
    # Don't depend on sibling attributions: the ordinary candidates can depend on
    # one another when rejudged, and the deployed worker cannot read local speakers.
    for owner, raw in candidates:
        ref_model, values = vector(raw)
        if ref_model != model or len(values) != len(query):
            continue
        if owner.id not in named:
            named[owner.id] = bool(owner.payload.get("name"))
        scored.append(Reference(owner.id, raw.id, values, named[owner.id]))
    ranked = rank_identity_matches(
        query,
        scored,
        aggregation=options.aggregation,
        top_k=options.top_k,
        support_bonus=0.0,  # production stays raw until offline calibration
        support_min_score=1.0,  # bonus is disabled; this is an explicit sentinel
        score_mode="raw",
    )
    diagnostic = decide(
        ranked,
        named_threshold=options.named_threshold,
        named_margin=options.named_margin,
        unnamed_threshold=cosine_threshold,
        unnamed_margin=options.unnamed_margin,
        safe_anonymous_reuse=options.safe_anonymous_reuse,
        score_mode_used="raw",
        score_mode_reason="production_matching_uses_raw_only",
    )
    return (
        diagnostic.best.identity_id if diagnostic.accepted and diagnostic.best else None,
        tuple(
            DependencyInput(dep.ref, ("name", "references")) if dep.id in named else dep
            for dep in dependencies
        ),
        diagnostic,
    )


def plan_unnamed_person(
    subject: SequentialRecord, generation: str, allocate_person: Callable[[], int]
) -> tuple[str, Create, DependencyInput]:
    target = new_id()
    number = allocate_person()
    return (
        target,
        Create(
            "person",
            target,
            {"name": None, "display_number": number, "references": [subject.id]},
            dedup_key=f"unnamed_person:{subject.id}:{generation}",
        ),
        DependencyInput(VersionRef(data_type="person", id=target, version=1), ("references",)),
    )
