"""Find the English block in a certified treaty copy that runs language by language."""

from __future__ import annotations

import re
from collections.abc import Sequence

_ENGLISH = frozenset(
    "the of and to in shall which that for with this by be as is are or on any its has have "
    "from not an at each other such".split()
)
_OTHER = frozenset(
    (
        "le la les des du et de que pour dans par sur au aux est sont qui une un "
        "el los las del y que para por con una se en su sus "
        "der die das und von zu den im mit nicht ist "
        "il lo gli di che per con una nel della "
        "o os as do da dos das em uma "
    ).split()
)
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
_LATIN = re.compile(r"[A-Za-zÀ-ɏ]")
# Pages with fewer stopwords than this (signature lists, tables) say nothing about language.
_MIN_EVIDENCE = 8


class EnglishBlockError(ValueError):
    """The pages hold no single English block."""


class EnglishBlockNotFound(EnglishBlockError):
    """No page reads as English."""


class AmbiguousEnglishBlocks(EnglishBlockError):
    """English pages sit in several blocks separated by other languages."""

    def __init__(self, blocks: list[range]) -> None:
        super().__init__(f"English pages form {len(blocks)} blocks: {blocks}")
        self.blocks = blocks


def _classify(text: str) -> str:
    """`en`, `other`, or `unknown` for a page with too little text to tell."""
    letters = [c for c in text if c.isalpha()]
    if letters and sum(1 for c in letters if _LATIN.match(c)) < len(letters) / 2:
        return "other"
    words = [w.lower() for w in _WORD.findall(text)]
    en = sum(1 for w in words if w in _ENGLISH)
    other = sum(1 for w in words if w in _OTHER)
    if en + other < _MIN_EVIDENCE:
        return "unknown"
    return "en" if en > other else "other"


def english_pages(page_texts: Sequence[str]) -> range:
    """Zero-based page range of the one English block.

    Pages too short to classify stay when inside it or trailing it up to the next language.

    Raises `EnglishBlockNotFound` or `AmbiguousEnglishBlocks` rather than guess.
    """
    labels = [_classify(t) for t in page_texts]
    # A text ends with its signature pages, which carry too little to classify, so
    # unreadable pages after the last English page belong to it until another language starts.
    blocks: list[range] = []
    start: int | None = None
    for i, label in enumerate(labels):
        if label == "en":
            if start is None:
                start = i
        elif label == "other" and start is not None:
            blocks.append(range(start, i))
            start = None
    if start is not None:
        blocks.append(range(start, len(labels)))
    if not blocks:
        raise EnglishBlockNotFound("no page reads as English")
    if len(blocks) > 1:
        raise AmbiguousEnglishBlocks(blocks)
    return blocks[0]
