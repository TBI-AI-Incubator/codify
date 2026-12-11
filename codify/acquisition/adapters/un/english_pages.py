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
_CLOSING = re.compile(r"in witness whereof|in faith whereof|done at|done in|hereby certify", re.I)
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
_LATIN = re.compile(r"[A-Za-zÀ-ɏ]")
# Pages with fewer stopwords than this (signature lists, tables) say nothing about language.
_MIN_EVIDENCE = 8
_COVER_CHARS = 120
_BLANK_CHARS = 3
DOMINANCE = 3
_MAX_COVER = 2
_MAX_UNCLASSIFIED = 2


class EnglishBlockError(ValueError):
    """The pages hold no single English block."""


class EnglishBlockNotFound(EnglishBlockError):
    """No page reads as English."""


class UnclassifiedPageAfterEnglish(EnglishBlockError):
    """A page with substantial text after the English block cannot be told apart from its end."""

    def __init__(self, page: int) -> None:
        super().__init__(f"page {page + 1} follows the English text and cannot be classified")
        self.page = page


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


def _is_cover(text: str) -> bool:
    """A language's title page: a short run of capitals that is not a closing formula."""
    letters = [c for c in text if c.isalpha()]
    caps = bool(letters) and sum(c.isupper() for c in letters) >= 0.7 * len(letters)
    return caps and not _CLOSING.search(text)


def english_blocks(page_texts: Sequence[str]) -> list[range]:
    """Runs of English pages; short pages may sit between English ones.

    Another language, or more than `_MAX_UNCLASSIFIED` unclassifiable pages with text in a
    row (a garbled scan), ends a run; fewer, followed by English, are an annex inside it.
    """
    blocks: list[range] = []
    start: int | None = None
    last = -1
    garbled = 0
    for i, text in enumerate(page_texts):
        label = _classify(text)
        garbled = garbled + 1 if label == "unknown" and _chars(text) >= _COVER_CHARS else 0
        if label == "en":
            start = i if start is None else start
            last = i
        elif start is not None and (label == "other" or garbled > _MAX_UNCLASSIFIED):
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
    start = main.start
    # The cover is at most the two short unclassifiable pages just before the text.
    while (
        main.start - start < _MAX_COVER
        and start > 0
        and _classify(page_texts[start - 1]) == "unknown"
        and _chars(page_texts[start - 1]) < _COVER_CHARS
    ):
        start -= 1
    while start < main.start and _chars(page_texts[start]) < _BLANK_CHARS:
        start += 1
    return range(start, _closing_stop(page_texts, main.stop))


def _closing_stop(page_texts: Sequence[str], stop: int) -> int:
    """End of the pages that close the English text, before the next language begins.

    Short pages stay unless they are the next language's cover. A page with text that cannot
    be classified stays only when more English or a closing formula follows it, and only a
    couple of them do: more is another language's scan.
    """
    end = stop
    while end < len(page_texts) and _classify(page_texts[end]) == "unknown":
        end += 1
    follows_english = end < len(page_texts) and _classify(page_texts[end]) == "en"
    for i in range(stop, end):
        if _chars(page_texts[i]) < _COVER_CHARS and _is_cover(page_texts[i]):
            end, follows_english = i, False
            break
    text_pages = [i for i in range(stop, end) if _chars(page_texts[i]) >= _COVER_CHARS]
    if len(text_pages) > _MAX_UNCLASSIFIED:
        raise UnclassifiedPageAfterEnglish(text_pages[0])
    closing = False
    for i in range(end - 1, stop - 1, -1):
        closing = closing or bool(_CLOSING.search(page_texts[i]))
        if _chars(page_texts[i]) >= _COVER_CHARS and not (follows_english or closing):
            raise UnclassifiedPageAfterEnglish(i)
    return end
