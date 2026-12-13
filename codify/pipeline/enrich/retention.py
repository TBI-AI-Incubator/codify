"""How much of a source's prose an output carries, judged paragraph by paragraph."""

from __future__ import annotations

import re

_WORD_RE = re.compile(r"\w+")
_PARAGRAPH_RE = re.compile(r"\n[^\S\n]*\n")
_SHINGLE = 5
# Shorter paragraphs are markers, headings and page furniture, which output may drop.
_MIN_WORDS = 8
_CARRIED = 0.5


def _shingles(words: list[str]) -> set[tuple[str, ...]]:
    return {tuple(words[i : i + _SHINGLE]) for i in range(len(words) - _SHINGLE + 1)}


def missing_share(source: str, output: str) -> float:
    """Share of the source's paragraph words in paragraphs the output does not carry.

    A paragraph is carried when half its five-word runs appear in the output.
    """
    have = _shingles(_WORD_RE.findall(output.lower()))
    total = missing = 0
    for paragraph in _PARAGRAPH_RE.split(source):
        words = _WORD_RE.findall(paragraph.lower())
        if len(words) < _MIN_WORDS:
            continue
        runs = [tuple(words[i : i + _SHINGLE]) for i in range(len(words) - _SHINGLE + 1)]
        total += len(words)
        if sum(run in have for run in runs) / len(runs) < _CARRIED:
            missing += len(words)
    return missing / total if total else 0.0
