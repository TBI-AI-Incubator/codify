"""Candidate selection by cosine similarity over unit-normalised vectors."""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from uuid import UUID

from codify.akn.elements import BodyElement
from codify.compare.scaffold import provision_text
from codify.embed.client import EmbeddingClient


@dataclass(frozen=True)
class Candidate:
    provision: BodyElement
    score: float  # cosine similarity (vectors are unit-normalised → dot product)
    frbr: str = ""  # source law (the pool may span several domestic laws)


# Return (pool index, similarity) pairs. Only the comparator constructs candidates,
# so a reranker cannot accidentally substitute another source for a provision.
CandidateReranker = Callable[
    [BodyElement, Sequence[float], Sequence[Candidate], int],
    Awaitable[Sequence[tuple[int, float]]],
]


def apply_ranking(
    pool: Sequence[Candidate], ranking: Sequence[tuple[int, float]], k: int
) -> list[Candidate]:
    if not 0 < len(ranking) <= k:
        raise ValueError("reranker must select between one and k candidates")
    seen: set[int] = set()
    selected = []
    for index, score in ranking:
        if index in seen or not 0 <= index < len(pool) or not -1 <= score <= 1:
            raise ValueError("invalid candidate index or similarity")
        seen.add(index)
        selected.append(replace(pool[index], score=score))
    return selected


async def embed_provisions(
    provisions: list[BodyElement],
    *,
    embedding_client: EmbeddingClient,
    title: str = "",
    markers: tuple[str, ...] | None = None,
    marked: frozenset[UUID] = frozenset(),
) -> list[list[float]]:
    if not provisions:
        return []
    items = [(title or (p.heading or ""), provision_text(p, markers, marked)) for p in provisions]
    return await embedding_client.embed_documents(items)


def _dot(a: list[float], b: list[float]) -> float:
    score = math.sumprod(a, b)  # raises ValueError when the lengths differ
    if not math.isfinite(score):
        raise ValueError("non-finite candidate similarity")
    # Even a unit vector dotted with itself can round above one. A caller
    # returning the supplied cosine unchanged must pass ranking validation.
    return max(-1.0, min(1.0, score))


def select_candidates(
    directive_vec: list[float],
    domestic: list[BodyElement],
    domestic_vecs: list[list[float]],
    *,
    k: int,
    sources: list[str] | None = None,
) -> list[Candidate]:
    if len(domestic) != len(domestic_vecs):
        raise ValueError("domestic and domestic_vecs must have the same length")
    if sources is not None and len(sources) != len(domestic):
        raise ValueError("sources must match domestic length")
    scored = [
        Candidate(
            provision=p,
            score=_dot(directive_vec, v),
            frbr=sources[i] if sources is not None else "",
        )
        for i, (p, v) in enumerate(zip(domestic, domestic_vecs, strict=True))
    ]
    scored.sort(key=lambda c: c.score, reverse=True)
    return scored[:k]


__all__ = [
    "Candidate",
    "CandidateReranker",
    "apply_ranking",
    "embed_provisions",
    "select_candidates",
]
