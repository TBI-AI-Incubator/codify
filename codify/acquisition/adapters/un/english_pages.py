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
_COVER_CHARS = 120
_BLANK_CHARS = 3
DOMINANCE = 3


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


def _chars(text: str) -> int:
    return len("".join(text.split()))


def english_blocks(page_texts: Sequence[str]) -> list[range]:
    """Runs of English pages; pages too short to classify may sit between English ones."""
    blocks: list[range] = []
    start: int | None = None
    last = -1
    for i, text in enumerate(page_texts):
        label = _classify(text)
        if label == "en":
            start = i if start is None else start
            last = i
        elif label == "other" and start is not None:
            blocks.append(range(start, last + 1))
            start = None
    if start is not None:
        blocks.append(range(start, last + 1))
    return blocks


def english_pages(page_texts: Sequence[str]) -> range:
    """Zero-based page range of the treaty's English text.

    Stray English pages (certificates, OCR noise, an annexed final act) are ignored when
    the main block is at least `DOMINANCE` times the size of each. Otherwise raises
    `EnglishBlockNotFound` or `AmbiguousEnglishBlocks` rather than guess.
    """
    blocks = english_blocks(page_texts)
    if not blocks:
        raise EnglishBlockNotFound("no page reads as English")
    main = max(blocks, key=len)
    if any(b is not main and len(main) < DOMINANCE * len(b) for b in blocks):
        raise AmbiguousEnglishBlocks(blocks)
    start, stop = main.start, main.stop
    # A language's cover (a title and a blank page) precedes its text and is unclassifiable.
    while (
        start > 0
        and _classify(page_texts[start - 1]) == "unknown"
        and _chars(page_texts[start - 1]) < _COVER_CHARS
    ):
        start -= 1
    while start < main.start and _chars(page_texts[start]) < _BLANK_CHARS:
        start += 1
    # Blank pages after the text close it; a page with text there opens the next language.
    while (
        stop < len(page_texts)
        and _classify(page_texts[stop]) == "unknown"
        and _chars(page_texts[stop]) < _BLANK_CHARS
    ):
        stop += 1
    return range(start, stop)
