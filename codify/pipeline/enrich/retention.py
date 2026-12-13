"""How much of a source's prose an output carries, judged word by word."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter

# Scripts written without spaces count a character as a word.
_UNSPACED = "\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff"
_WORD_RE = re.compile(rf"[{_UNSPACED}]|[^\W{_UNSPACED}]+")
_PARAGRAPH_RE = re.compile(r"\n[^\S\n]*\n")
_SHINGLE = 5


def _runs(words: list[str]) -> list[tuple[str, ...]]:
    return [tuple(words[i : i + _SHINGLE]) for i in range(len(words) - _SHINGLE + 1)]


# A hyphen joining two words, wrapped or not, so either spelling reads alike.
_HYPHEN_RE = re.compile(r"(\w)-\s*(\w)")


def missing_share(source: str, output: str) -> float:
    """Share of the source's prose words that no five-word run of the output covers.

    Each output run covers one source occurrence, so a repeated paragraph needs repeating.
    Both sides are compared in NFKC form, with hyphens between words dropped.
    Paragraphs shorter than one run are markers and headings, and are not counted.
    """
    source, output = (
        _HYPHEN_RE.sub(r"\1\2", unicodedata.normalize("NFKC", t)) for t in (source, output)
    )
    have = Counter(_runs(_WORD_RE.findall(output.lower())))
    total = missing = 0
    for paragraph in _PARAGRAPH_RE.split(source):
        words = _WORD_RE.findall(paragraph.lower())
        if len(words) < _SHINGLE:
            continue
        covered = [False] * len(words)
        for i, run in enumerate(_runs(words)):
            if have[run] > 0:
                have[run] -= 1
                covered[i : i + _SHINGLE] = [True] * _SHINGLE
        total += len(words)
        missing += covered.count(False)
    return missing / total if total else 0.0
