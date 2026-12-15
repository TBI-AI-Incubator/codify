"""Find the English pages in a certified treaty copy that holds several languages."""

from __future__ import annotations

import re
from collections.abc import Sequence
from difflib import SequenceMatcher
from typing import Literal

Label = Literal["en", "other", "mixed", "unknown", "filler"]

_ENGLISH = frozenset(
    "the of and to in shall which that for with this by be as is are or on any its has have "
    "from not an at each other such".split()
)
_OTHER = frozenset(
    (
        "le la les des du et de que pour dans par sur au aux est sont qui une un ou ne pas ces "
        "cette leur leurs avec sera seront peut entre "
        "el los las del para por una se en su sus al lo sobre como esta este dicho dicha "
        "der das und von zu im mit nicht ist "
        "il gli di che nel della "
        "dos das uma pelo pela "
    ).split()
)
# Words that title pages print in one language only, as "UNITED NATIONS" or "NATIONS UNIES".
_ENGLISH_TITLE = frozenset("united agreement treaty amendment amendments charter statute".split())
_FOREIGN_TITLE = frozenset(
    "unies unidas accord acuerdo convenio relative relatif concernant portant".split()
)
_ACCENTED = re.compile(r"[àâçèéêëîïôùûüñáíóú]")
# Cyrillic read as Latin letters flips case inside words; I and l are too often confused to count.
_GARBLED = re.compile(r"[a-z][A-HJ-Z]")
_GARBLED_SHARE = 0.5
_MIN_GARBLED = 3
_SURNAME = re.compile(r"(Mc|Mac|O|D)[A-Z][a-z]+$")
# Sheets the depositary adds to a copy, opening with a file note, certificate or notification.
_BOILERPLATE = re.compile(
    r"document\s+information\W+file\s+name|\bvol-[12li]\b|hereby\s+certify"
    r"|\(\s*depositary\s+notifi",
    re.I,
)
_CERTIFIED = re.compile(r"\W*(certified\s+true\s+copy\b|copie\s+certifi)", re.I)
_BOILERPLATE_LEAD = 400
_CJK_PER_WORD = 2
_COVER_LETTER = re.compile(r"attention:\s*treaty\s+services", re.I)
_BOILERPLATE_CHARS = 1500
_CLOSING = re.compile(r"in witness whereof|in faith whereof|done at|done in|hereby certify", re.I)
_TESTIMONIUM = re.compile(r"in witness whereof|in faith whereof|hereby certify", re.I)
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
_LATIN = re.compile(r"[A-Za-zÀ-ɏ]")
_OTHER_SCRIPT = re.compile(r"[\u0250-\u02af\u0400-\u04ff\u0600-\u06ff]")
# Chinese and Japanese run words together, so their characters are counted instead.
_CJK = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
_TITLE_WORD = re.compile(r"[a-z]{3,}")
_HEADING_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)
_INSTRUMENT = re.compile(
    r"\b(CONVENTION|PROTOCOL|AGREEMENT|AMENDMENTS?|ARRANGEMENT|FINAL ACT|TREATY)\b"
)
_MARKUP = re.compile(r"<[^<>]*>")
_ROMAN = re.compile(r"[IVXLC]+")
_FURNITURE_WORD = re.compile(r"[^\W\d_]{3,}")
_LEADER = re.compile(r"[._\-…]{3,}")
_NUMERIC_MARK = re.compile(r"(?<=\d)[.,]|[.,](?=\d)")
_PLAIN_WORD = re.compile(r"[^\W\d_]+[.,;:]?")
_PROSE = 0.6
_REFERENCE = re.compile(r"\W*C\.\s?N\.\s?\d")
_LANGUAGE_LABEL = re.compile(
    r"\b(arabic|chinese|french|russian|spanish)\W+authentic\W+text\b|texte\W+authentique",
    re.I,
)
_SIGNATORY_EN = re.compile(r"\bFOR\b")
_SIGNATORY_FR = re.compile(r"\bPO\s*[UR]+\b")
_SIGNATORY_ES = re.compile(r"\bPOR\b")
_FRENCH_CLOSING = re.compile(r"en\s+foi\s+de\s+quoi|en\s+roi\s+de\s+quoi|fait\s+[àa]\b", re.I)
_PROVISION_HEAD = re.compile(r"\b(?:article|section)\s+(?:\d+|[IVXLC]+)\b", re.I)
_ANNEX = re.compile(r"\W*(annex|appendix|schedule)\b", re.I)
_MIN_EVIDENCE = 4
_MIXED_EVIDENCE = 20
_LEAD = 3
_OTHER_LEAD = 2
_FACING_OTHER_RATIO = 15
_EN_SHARE = 0.05
_OTHER_PARAGRAPH = 15
_TABLE_EN_FLOOR = 50
_MAX_TABLE_GAP = 6
_SHORT_CHARS = 120
_NOISE_CHARS = 20
_BLANK_CHARS = 3
DOMINANCE = 3
_TITLE_PAGES = 2
_MAX_UNCLASSIFIED = 2
_MIN_FACING_RUNS = 3
_TITLE_SLACK = 6
_DUPLICATE_OVERLAP = 0.8
# Running heads a page may print above the heading: the depositary, the series, a certificate.
_LETTERHEAD = frozenset(
    "unite natio unies treat serie recue trait certi true copy copie confo".split()
)
_RAW_WORD = re.compile(r"[a-z]+")
_LETTERHEAD_WORDS = frozenset(
    "united nations unies treaty series certified true copy copie certifiee certifiée conforme "
    "no".split()
)
_OTHER_INSTRUMENT = (
    ("protocol",),
    ("amendment",),
    ("amendments",),
    ("annex",),
    ("appendix",),
    ("final", "act"),
    ("conference",),
    ("resolution",),
)
_LINKS = frozenset("to of on for amending concerning relating".split())
_TITLE_MATCH = 0.8
_TITLE_HEAD = 0.7
_STEM = 5
_MIN_TEXT_CHARS = 400
_MIN_GAP = 10
_BLANK_RUN = 4
_STRONG_OTHER = 3
_FOREIGN_HITS = 2
_NOISE_SYMBOLS = 0.3
_HEADING_WORDS = 16
_TITLE_SPLIT = 0.3
_HEADING_LEAD = 3
_DIVISIONS = frozenset("PART CHAPTER ARTICLE SECTION ANNEX APPENDIX SCHEDULE TITLE".split())


class EnglishBlockError(ValueError):
    """The pages hold no single English text."""


class EnglishBlockNotFound(EnglishBlockError):
    """No page reads as English."""


class UnclassifiedPageAfterEnglish(EnglishBlockError):
    """A page with substantial text after the English block cannot be told apart from its end."""

    def __init__(self, page: int) -> None:
        super().__init__(f"page {page + 1} follows the English text and cannot be classified")
        self.page = page


class UnclassifiedPageBeforeEnglish(EnglishBlockError):
    """A page next to the start of the English text is neither clearly English nor foreign."""

    def __init__(self, page: int) -> None:
        super().__init__(f"page {page + 1} precedes the English text and cannot be classified")
        self.page = page


class AmbiguousEnglishBlocks(EnglishBlockError):
    """English pages sit in several blocks separated by other languages."""

    def __init__(self, blocks: Sequence[Sequence[int]]) -> None:
        spans = [range(b[0], b[-1] + 1) for b in blocks]
        super().__init__(f"English pages form {len(spans)} blocks: {spans}")
        self.blocks = spans


class MixedLanguagePages(EnglishBlockError):
    """English shares its pages with another language, so no page cut can separate them."""

    def __init__(self, pages: Sequence[int]) -> None:
        super().__init__(f"pages {[p + 1 for p in pages]} print English beside another language")
        self.pages = list(pages)


class UnconfirmedEnglishPages(EnglishBlockError):
    """Most pages of the English text carry too little text to confirm their language."""

    def __init__(self, english: int, pages: int) -> None:
        super().__init__(f"only {english} of the {pages} pages cut read as English")


def _chars(text: str) -> int:
    return len("".join(text.split()))


def _evidence(text: str) -> tuple[int, int, int]:
    lower = [w.lower() for w in _WORD.findall(text)]
    en = sum(w in _ENGLISH for w in lower)
    other = (
        sum(w in _OTHER for w in lower)
        + sum(1 for w in lower if _ACCENTED.search(w))
        + sum(1 for w in lower if len(w) > 1 and _OTHER_SCRIPT.search(w))
        + len(_CJK.findall(text)) // _CJK_PER_WORD
    )
    return en, other, len(lower)


def _garbled(text: str) -> bool:
    long = [w for w in _WORD.findall(text) if len(w) >= 4]
    flips = sum(bool(_GARBLED.search(w)) and not _SURNAME.match(w) for w in long)
    return flips >= _MIN_GARBLED and flips >= _GARBLED_SHARE * len(long)


def _other_script(text: str) -> bool:
    """Mostly another script, or another script read as garbled Latin."""
    letters = [c for c in text if c.isalpha()]
    latin = sum(1 for c in letters if _LATIN.match(c))
    return bool(letters) and latin < len(letters) / 2 or _garbled(text)


def _sheet(text: str) -> bool:
    """A depositary's file note, certificate, notification, emblem cover or cover letter."""
    lead = _BOILERPLATE.search(text[:_BOILERPLATE_LEAD]) or (
        _CERTIFIED.match(text) and not _titled(text)
    )
    if _COVER_LETTER.search(text) or (lead and _chars(text) < _BOILERPLATE_CHARS):
        return True
    # Depositary rectification / correction / entry-into-force procés-verbal.
    if re.search(
        r"proc[èe]s-verbal\s+(?:of|de)\s+(?:rectification|correction|entry\s+into\s+force)"
        r"|no\s+objection\s+to\s+the\s+proposed\s+corrections",
        text,
        re.I,
    ):
        return True
    # Emblem-only UN depositary cover ("UNITED NATIONS NATIONS UNIES" + globe OCR noise).
    head = text[:160].lower()
    if "united nations" in head and "nations unies" in head:
        visible = "".join(text.split())
        if (
            visible and sum(not c.isalnum() for c in visible) >= _NOISE_SYMBOLS * len(visible)
        ) or _REFERENCE.search(text):
            return True
    return False


def _strongly_other(text: str) -> bool:
    """Plainly not all English: a depositary sheet, another script or its OCR noise, or
    several different foreign stopwords, which one stray token or a name never supplies.
    """
    if _sheet(text) or _other_script(text) or _LANGUAGE_LABEL.search(text):
        return True
    visible = "".join(_NUMERIC_MARK.sub("", _LEADER.sub("", text)).split())
    if visible and sum(not c.isalnum() for c in visible) >= _NOISE_SYMBOLS * len(visible):
        return True
    words = _WORD.findall(text)
    lower = [w.lower() for w in words]
    script = sum(1 for w in lower if len(w) > 1 and _OTHER_SCRIPT.search(w))
    script += len(_CJK.findall(text)) // _CJK_PER_WORD
    script += sum(1 for w in words if len(w) >= 4 and _GARBLED.search(w) and not _SURNAME.match(w))
    stops = _stops(text)
    foreign = len(stops) + sum(1 for w in lower if _ACCENTED.search(w) or w in _FOREIGN_TITLE)
    english = sum(w in _ENGLISH or w in _ENGLISH_TITLE for w in lower)
    return (
        len(set(stops)) >= _STRONG_OTHER
        or script >= _MIN_EVIDENCE
        or (not english and foreign >= _FOREIGN_HITS)
    )


def _stops(text: str) -> list[str]:
    """Foreign stopwords, leaving out particles inside proper names."""
    words = _WORD.findall(text)
    return [
        w.lower() for k, w in enumerate(words) if w.lower() in _OTHER and not _in_name(words, k)
    ]


def _in_name(words: list[str], k: int) -> bool:
    """A particle inside a proper name, as "de la Cruz" or "El Salvador"."""
    following = next((w for w in words[k + 1 :] if w.lower() not in _OTHER), "")
    return following[:1].isupper() and not following.isupper()


def _furniture(text: str) -> bool:
    """No words to read: blank, page numbers, a lone OCR smudge, or a lone document reference."""
    chars = _chars(text)
    short = chars < _SHORT_CHARS
    words = _FURNITURE_WORD.findall(text)
    if not words or (short and bool(_REFERENCE.match(text))):
        return True
    return chars < _NOISE_CHARS and len(words) == 1 and _evidence(text)[:2] == (0, 0)


def classify(text: str) -> Label:
    """`en`, `other`, `mixed` (running text in both), `unknown` text, or `filler` (little or none).

    Any page leading on non-English evidence, including OCR of another script, is `other`.
    """
    if _chars(text) < _BLANK_CHARS:
        return "filler"
    if _sheet(text) or _other_script(text):
        return "other"
    en, other, words = _evidence(text)
    if en + other >= _MIN_EVIDENCE:
        # OCR of another script yields a scatter of short English-looking tokens.
        single_loanword = en >= _TABLE_EN_FLOOR and len(set(_stops(text))) <= 1
        if (
            en >= _LEAD * other
            and en >= _EN_SHARE * words
            and (other < _OTHER_PARAGRAPH or single_loanword)
        ):
            return "en"
        if other >= _OTHER_LEAD * en:
            return "other"
        if en >= _MIXED_EVIDENCE:
            return "mixed"
    return "unknown" if _chars(text) >= _SHORT_CHARS else "filler"


def _table_or_diagram(text: str, label: Label) -> bool:
    """A numeric table, coordinate schedule or diagram between two English runs: not
    depositary boilerplate, not a language label, and no genuine foreign running prose."""
    if label in ("unknown", "filler"):
        return True
    if label != "other" or _sheet(text) or _LANGUAGE_LABEL.search(text):
        return False
    chars = _chars(text)
    digits = sum(c.isdigit() for c in text)
    if not chars or digits < 0.10 * chars:
        return False
    stops = _stops(text)
    if _running(text) and stops:
        return False
    letters = [c for c in text if c.isalpha()]
    latin = sum(1 for c in letters if _LATIN.match(c))
    if letters and latin < 0.15 * len(letters):
        return False
    return len(set(stops)) <= 2


def _bridge_tables(texts: Sequence[str], labels: Sequence[Label], runs: list[range]) -> list[range]:
    """Merge consecutive English runs separated by a short internal table or diagram."""
    if len(runs) < 2:
        return runs
    merged = [runs[0]]
    for run in runs[1:]:
        prev = merged[-1]
        gap = range(prev.stop, run.start)
        if (
            1 <= len(gap) <= _MAX_TABLE_GAP
            and (len(prev) >= 2 and len(run) >= 2 or len(prev) >= 5)
            and all(_table_or_diagram(texts[i], labels[i]) for i in gap)
        ):
            merged[-1] = range(prev.start, run.stop)
        else:
            merged.append(run)
    return merged


def _runs(labels: Sequence[Label]) -> list[range]:
    """Runs of English pages, with filler and up to `_MAX_UNCLASSIFIED` unknown pages inside.

    Another language, a mixed page or a longer unknown stretch (a garbled scan) ends a run.
    """
    runs: list[range] = []
    start: int | None = None
    last = -1
    garbled = 0
    for i, label in enumerate(labels):
        garbled = garbled + 1 if label == "unknown" else 0
        if label == "en":
            start = i if start is None else start
            last = i
        elif start is not None and (label in ("other", "mixed") or garbled > _MAX_UNCLASSIFIED):
            runs.append(range(start, last + 1))
            start = None
    if start is not None:
        runs.append(range(start, last + 1))
    return runs


def _facing(texts: Sequence[str], labels: Sequence[Label], runs: list[range]) -> list[list[range]]:
    """Runs grouped where single English pages alternate with single plainly foreign pages.

    Anything looser, such as three languages in rotation or a page without text, is not.
    """
    groups: list[list[range]] = [[runs[0]]] if runs else []
    for run in runs[1:]:
        prev = groups[-1][-1]
        gap = range(prev.stop, run.start)
        alternating = (
            len(gap) == 1
            and all(
                labels[i] == "other" and _strongly_other(texts[i]) and not _shows_english(texts[i])
                for i in gap
            )
            and len(prev) == 1
            and len(run) == 1
        )
        if alternating:
            groups[-1].append(run)
        else:
            groups.append([run])
    return groups


def _shows_english(text: str) -> bool:
    """English running text or an English closing formula; a few stray tokens on a long
    foreign page do not count."""
    en, other, _ = _evidence(text)
    if _CLOSING.search(text):
        return True
    return en >= _MIN_EVIDENCE and other < _FACING_OTHER_RATIO * en


def _stems(text: str) -> list[str]:
    """Content words cut to a prefix, so OCR slips at a word's end still match."""
    return [w[:_STEM] for w in _TITLE_WORD.findall(text.lower()) if w not in _ENGLISH]


def _title_match(
    title: list[str], texts: Sequence[str], first: int, lead: str = ""
) -> tuple[float, float]:
    """Share of the title's words near the top of the text at `first`, and the best share of
    one page's opening words, past letterhead, that are the title's.
    """
    words = set(title)
    if not words:
        return 0.0, 0.0
    after = next(
        (i for i in range(first + 1, len(texts)) if _chars(texts[i]) >= _BLANK_CHARS),
        None,
    )
    near: set[str] = set()
    head = 0.0
    for i in [
        *range(max(0, first - _TITLE_PAGES), first + 1),
        *([] if after is None else [after]),
    ]:
        opening = _stems(texts[i])
        lead_in = (
            k
            for k, w in enumerate(opening)
            if not (w in _LETTERHEAD or _ROMAN.fullmatch(w.upper())) or w in words
        )
        opening = opening[next(lead_in, 0) :]
        near |= set(opening[: 2 * len(words) + _TITLE_SLACK])
        if not _names_other_instrument(texts[i], lead):
            head = max(head, sum(w in words for w in opening[: len(words)]) / len(words))
            # A conference banner ("UNITED NATIONS CONFERENCE ON ...") may sit above the title.
            if opening[:4] and "confe" in opening[:4] and _chars(texts[i]) < _MIN_TEXT_CHARS:
                inst = next(
                    (
                        k
                        for k, w in enumerate(opening[:_HEADING_WORDS])
                        if k and lead and w == lead[:_STEM]
                    ),
                    None,
                )
                if inst:
                    head = max(
                        head,
                        sum(w in words for w in opening[inst : inst + len(words)]) / len(words),
                    )
    return len(words & near) / len(words), head


def _names_other_instrument(text: str, lead: str) -> bool:
    """An opening such as "PROTOCOL TO THE ..." or "FINAL ACT OF THE CONFERENCE ...": it
    names another instrument, even when the title follows, unless the title leads the same way.
    """
    words = [w for w in _RAW_WORD.findall(text.lower()) if w not in _LETTERHEAD_WORDS][:3]
    for kind in _OTHER_INSTRUMENT:
        n = len(kind)
        if words[:n] == list(kind) and len(words) > n and words[n] in _LINKS:
            return bool(words[0] != lead)
    return False


def _duplicate_copy(
    a: list[int], b: list[int], texts: Sequence[str], labels: Sequence[Label]
) -> bool:
    """Two same-length English blocks, separated by another language, carrying the same text."""
    lo, hi = (a[-1] + 1, b[0]) if a[0] < b[0] else (b[-1] + 1, a[0])
    if len(a) != len(b) or _gap(a, b) < 4 or not any(labels[i] == "other" for i in range(lo, hi)):
        return False
    for pa, pb in zip(a, b):
        ta = _HEADING_TOKEN.findall(texts[pa].lower())
        tb = _HEADING_TOKEN.findall(texts[pb].lower())
        if not ta or not tb:
            return False
        if (
            ta[:12] != tb[:12]
            and SequenceMatcher(None, ta[:12], tb[:12]).ratio() < _DUPLICATE_OVERLAP
        ):
            return False
        if [t for t in ta if t.isdigit() and len(t) >= 2] != [
            t for t in tb if t.isdigit() and len(t) >= 2
        ]:
            return False
        if SequenceMatcher(None, ta, tb).ratio() < _DUPLICATE_OVERLAP:
            return False
    return True


def _deduplicate(
    candidates: list[list[int]], texts: Sequence[str], labels: Sequence[Label]
) -> list[list[int]]:
    """Drop later identical copies of an earlier English block bound into the same file."""
    if len(candidates) > 12:
        return candidates
    unique: list[list[int]] = []
    for c in candidates:
        if not any(_duplicate_copy(prev, c, texts, labels) for prev in unique):
            unique.append(c)
    return unique


def _choose(
    candidates: list[list[int]],
    texts: Sequence[str],
    labels: Sequence[Label],
    title: str,
) -> list[int]:
    """The candidate the title opens, else one dominant by English pages, else raise.

    Raises too when a candidate within a few pages, or an annex next after, may continue it.
    """
    candidates = _deduplicate(candidates, texts, labels)
    texts_of = [c for c in candidates if sum(_chars(texts[i]) for i in c) >= _MIN_TEXT_CHARS]
    if texts_of and not _named(texts_of, texts, title) and _named(candidates, texts, title):
        # Only a short block carries the title: a brief instrument, or its title page.
        raise AmbiguousEnglishBlocks(candidates)
    pick = _pick(texts_of or candidates, texts, labels, title)
    if _contradicts(pick, texts, labels, title):
        raise AmbiguousEnglishBlocks(candidates)
    is_later_annex = {
        id(c)
        for c in candidates
        if title
        and c[0] > pick[-1]
        and (_opens_annex(texts, labels, c[0]) or bool(_ANNEX.search(texts[c[0]][:120])))
        and not re.search(
            r"\b(?:optional\s+protocol|protocol\s+of\s+signature|final\s+act)\b",
            texts[c[0]][:200],
            re.I,
        )
    }
    scores = _title_scores(candidates, texts, title)
    # Another block of any size opening with the title leaves the choice open,
    # unless it is a later annex/appendix whose heading names the parent treaty.
    rivals = [
        c
        for c, (near, head) in zip(candidates, scores)
        if c is not pick
        and id(c) not in is_later_annex
        and near >= _TITLE_MATCH
        and head >= _TITLE_HEAD
    ]
    if rivals:
        raise AmbiguousEnglishBlocks(sorted([pick, *rivals]))
    size = sum(labels[i] == "en" for i in pick)
    if not _named([pick], texts, title) and any(
        c is not pick
        and id(c) not in is_later_annex
        and DOMINANCE * sum(labels[i] == "en" for i in c) > size
        for c in candidates
    ):
        raise AmbiguousEnglishBlocks(candidates)
    later = [c for c in candidates if c[0] > pick[-1]]
    near = [c for c in candidates if c is not pick and _gap(c, pick) < _MIN_GAP]
    if later and _opens_annex(texts, labels, later[0][0]) and later[0] not in near:
        near.append(later[0])
    # An earlier Final Act block immediately preceding the named treaty is a separate
    # conference instrument, not a continuation of the treaty.
    near = [
        c
        for c in near
        if not (
            c[-1] < pick[0]
            and _named([pick], texts, title)
            and not re.search(r"\bfinal\s+act\b", title, re.I)
            and bool(re.search(r"\bfinal\s+act\b", texts[c[0]][:200], re.I))
        )
    ]
    # A later block past a bilingual testimonium or signatory list belongs to a following
    # instrument (e.g. a Protocol of Signature or Optional Protocol) when it names one,
    # or is a continuation of the treaty's own signatory list.
    near = [
        c
        for c in near
        if not (
            c[0] > pick[-1]
            and not _named([c], texts, title)
            and (
                any(
                    _signature_list(texts[i]) or _bilingual_closing(texts[i])
                    for i in range(pick[-1] + 1, c[0])
                )
                or bool(_CLOSING.search(texts[pick[-1]]))
            )
            and (
                bool(_INSTRUMENT.search(texts[c[0]][:200]))
                or all(
                    (
                        len(_SIGNATORY_EN.findall(texts[i])) >= 3
                        and not _PROVISION_HEAD.search(texts[i])
                    )
                    or bool(
                        re.search(
                            r"\b(?:in\s+signing|on\s+signing|upon\s+signing)\b",
                            texts[i],
                            re.I,
                        )
                    )
                    for i in c
                    if labels[i] == "en"
                )
            )
        )
    ]
    # Join trailing English annex/appendix blocks separated from `pick` by other languages
    # when `title` identifies the instrument, `pick` is the sole main English block, and
    # every remaining near/later annex block opens an annex/appendix (not separated by a
    # bilingual signatory list).
    later_annexes: list[list[int]] = []
    if (
        title
        and near
        and all(id(c) in is_later_annex for c in near)
        and all(
            any(labels[i] == "other" for i in range(prev[-1] + 1, nxt[0]))
            and not any(_signature_list(texts[i]) for i in range(prev[-1] + 1, nxt[0]))
            for prev, nxt in zip([pick, *near[:-1]], near)
        )
    ):
        later_annexes = list(near)
        near = []
    if near:
        spans = [range(min(c[-1], pick[-1]) + 1, max(c[0], pick[0])) for c in near]
        mixed = sorted(
            {
                i
                for span in spans
                for i in span
                if labels[i] == "mixed"
                and not _signature_list(texts[i])
                and not _bilingual_closing(texts[i])
            }
        )
        if mixed:
            raise MixedLanguagePages(mixed)
        raise AmbiguousEnglishBlocks(sorted([pick, *near]))
    if later_annexes:
        return [i for block in (pick, *later_annexes) for i in block]
    return pick


def _contradicts(
    pick: list[int], texts: Sequence[str], labels: Sequence[Label], title: str
) -> bool:
    """The pick opens with a heading naming another instrument than `title`."""
    lead = next(iter(_RAW_WORD.findall(_MARKUP.sub(" ", title).lower())), "")
    first = pick[0]
    for j in range(first, max(-1, first - 1 - _TITLE_PAGES), -1):
        if j < first and labels[j] != "filler":
            break
        if _heading(texts[j]) is not None:
            return bool(title) and _names_other_instrument(texts[j], lead)
    return False


def _gap(a: list[int], b: list[int]) -> int:
    return a[0] - b[-1] - 1 if a[0] > b[-1] else b[0] - a[-1] - 1


def _title_scores(
    candidates: list[list[int]], texts: Sequence[str], title: str
) -> list[tuple[float, float]]:
    plain = _MARKUP.sub(" ", title)
    words = list(dict.fromkeys(_stems(plain)))
    lead = next(iter(_RAW_WORD.findall(plain.lower())), "")
    return [_title_match(words, texts, c[0], lead) for c in candidates]


def _named(candidates: list[list[int]], texts: Sequence[str], title: str) -> bool:
    return any(near >= _TITLE_MATCH for near, _ in _title_scores(candidates, texts, title))


def _pick(
    candidates: list[list[int]],
    texts: Sequence[str],
    labels: Sequence[Label],
    title: str,
) -> list[int]:
    if len(candidates) == 1:
        return candidates[0]
    size = [sum(labels[i] == "en" for i in c) for c in candidates]
    scores = _title_scores(candidates, texts, title)
    named = [i for i, (near, _) in enumerate(scores) if near >= _TITLE_MATCH]
    main = size.index(max(size))
    dominant = all(j == main or size[main] >= DOMINANCE * s for j, s in enumerate(size))
    if named:
        heads = sorted(((scores[i][1], i) for i in named), reverse=True)
        best = heads[0][1]
        lone = len(heads) == 1 and all(
            j == best or size[best] >= DOMINANCE * s for j, s in enumerate(size)
        )
        lead = next(iter(_RAW_WORD.findall(_MARKUP.sub(" ", title).lower())), "")
        first_text = texts[candidates[best][0]]
        conference_banner = (
            _chars(first_text) < _MIN_TEXT_CHARS and "confe" in _stems(first_text)[:4]
        )
        clear_sole = (
            len(heads) == 1
            and not (dominant and best != main)
            and scores[best][0] >= 1.0
            and all(j == best or scores[j][0] <= _TITLE_MATCH - 0.1 for j in range(len(candidates)))
            and not _contradicts(candidates[best], texts, labels, title)
            and (conference_banner or not _names_other_instrument(first_text, lead))
        )
        if lone or clear_sole or heads[0][0] >= _TITLE_HEAD:
            return candidates[best]
        if named == [main] and dominant:
            return candidates[main]
        raise AmbiguousEnglishBlocks(
            candidates if len(named) == 1 else [candidates[i] for i in named]
        )
    if dominant:
        return candidates[main]
    raise AmbiguousEnglishBlocks(candidates)


def _settle_edges(
    texts: Sequence[str],
    labels: Sequence[Label],
    pages: list[int],
    facing: bool,
    title: str = "",
) -> list[int]:
    """`pages` with a short neighbour that shows English and nothing else taken in, else raise.

    A page beside the English text, or in a facing layout the English-side page beyond the
    other language's, is left out only when plainly foreign or without words.
    """
    title_stems = set(_stems(_MARKUP.sub(" ", title)))
    pages = list(pages)
    for step in (-1, 1):
        foreign = 0
        taken = 0
        blank = 0
        i = (pages[0] if step < 0 else pages[-1]) + step
        while 0 <= i < len(texts) and foreign < (2 if facing else 1):
            if _furniture(texts[i]):
                # A long stretch without words ends the text on this side.
                blank += 1
                if blank > _BLANK_RUN:
                    break
                i += step
                continue
            blank = 0
            english_side = facing and foreign == 1
            english = _evidence(texts[i])[0] >= _MIN_EVIDENCE or _CLOSING.search(texts[i])
            # An English closing formula beside another language is the treaty's own end,
            # except a purely bilingual testimonium or signatory list after the text.
            bilingual = bool(english) and not _sheet(texts[i])
            bilingual_cover = step < 0 and _strongly_other(texts[i]) and not _running(texts[i])
            bilingual_end = step > 0 and (_signature_list(texts[i]) or _bilingual_closing(texts[i]))
            closing_re = _CLOSING if step > 0 else _TESTIMONIUM
            closing = (
                bool(closing_re.search(texts[i])) and not _sheet(texts[i]) and not bilingual_end
            )
            if bilingual_end or (
                _strongly_other(texts[i])
                and not (english_side and bilingual and not bilingual_cover)
                and not closing
                and not (_bilingual_prose(texts[i], labels[i]) and _running(texts[i]))
            ):
                foreign += 1
            elif (
                step < 0
                and labels[i] == "unknown"
                and _strongly_other(texts[i])
                and not _PROVISION_HEAD.search(texts[i])
                and bool(title_stems)
                and len(title_stems & set(_stems(texts[i]))) / len(title_stems) >= _TITLE_MATCH
            ):
                # Bilingual or multi-language title cover page before the English text.
                foreign += 1
            elif (
                labels[i] != "en"
                and _chars(texts[i]) < _SHORT_CHARS
                and (
                    _english_only(texts[i])
                    or (
                        step < 0
                        and bool(title_stems)
                        and len(title_stems & set(_stems(texts[i]))) / len(title_stems)
                        >= _TITLE_MATCH
                    )
                )
                and taken < _TITLE_PAGES
            ):
                taken += 1
                edge = pages[0] if step < 0 else pages[-1]
                span = range(i, edge) if step < 0 else range(edge + 1, i + 1)
                added = [p for p in span if not facing or p == i or _furniture(texts[p])]
                pages = sorted({*pages, *added})
                foreign = 0
            elif step < 0:
                raise UnclassifiedPageBeforeEnglish(i)
            else:
                raise UnclassifiedPageAfterEnglish(i)
            i += step
    return pages


def _heading(text: str) -> str | None:
    """A page's opening capitalised heading when it leads with an instrument's name.

    A conference title or a part heading does not count.
    """
    words = _HEADING_TOKEN.findall(" ".join(_past_letterhead(text)))[:_HEADING_WORDS]
    caps = next((k for k, w in enumerate(words) if not (w.isupper() or w.isdigit())), len(words))
    if caps < 2 or words[0] in _DIVISIONS:
        return None
    lead = " ".join(words[: min(caps, _HEADING_LEAD)])
    return " ".join(words[:caps]) if _INSTRUMENT.search(lead) else None


def _past_letterhead(text: str) -> list[str]:
    """Words after a running head such as "UNITED NATIONS Certified true copy XXVII-7 No. 12"."""
    words = text.split()
    keys = [w.strip("().,:;").lower() for w in words]
    # "TREATY" is letterhead only as "TREATY SERIES"; "TREATY ON ..." is a heading.
    k = next(
        (
            k
            for k, w in enumerate(words)
            if (keys[k] not in _LETTERHEAD_WORDS or keys[k : k + 2] == ["treaty", "on"])
            and any(c.isalpha() for c in w)
            and not any(c.isdigit() for c in w)
        ),
        len(words),
    )
    return words[k:]


def _titled(text: str) -> bool:
    """Capitals right after the letterhead, as a title opens."""
    words = _HEADING_TOKEN.findall(" ".join(_past_letterhead(text)))[:2]
    return len(words) == 2 and all(w.isupper() for w in words)


def _number(heading: str) -> str | None:
    """The number or numeral right after the instrument's name, as in "PROTOCOL II"."""
    words = heading.split()
    kind = next((k for k, w in enumerate(words) if _INSTRUMENT.match(w)), None)
    nxt = words[kind + 1] if kind is not None and kind + 1 < len(words) else ""
    return nxt if nxt.isdigit() or _ROMAN.fullmatch(nxt) else None


def _opens_annex(texts: Sequence[str], labels: Sequence[Label], first: int) -> bool:
    """An annex heading on the block's first page or a short title page just before it."""
    pages = [
        first,
        *(i for i in range(first - 1, max(-1, first - 1 - _TITLE_PAGES), -1)),
    ]
    for i in pages:
        if i != first and labels[i] != "filler":
            break
        if _ANNEX.match(texts[i]):
            return True
    return False


def _split(
    pages: list[int],
    texts: Sequence[str],
    labels: Sequence[Label],
    title: str,
    strict: bool = False,
) -> list[list[int]]:
    """`pages` cut where an English page, or its short title page, opens another instrument.

    Only where the title names the heading on one side clearly better than the other: a
    running head repeats, and OCR slips can make one heading read as two.
    """
    words = set(_stems(_MARKUP.sub(" ", title)))
    position = {p: k for k, p in enumerate(pages)}
    cuts: list[int] = []
    last: float | None = None
    previous: str | None = None
    for k, i in enumerate(pages):
        if labels[i] != "en":
            continue
        for j in range(i, max(-1, i - 1 - _TITLE_PAGES), -1):
            if j < i and labels[j] != "filler":
                break
            head = _heading(texts[j])
            if head is None:
                continue
            named = len(words & set(_stems(head))) / len(words) if words else 0.0
            clear = (
                last is not None
                and max(named, last) >= _TITLE_MATCH
                and abs(named - last) >= _TITLE_SPLIT
            )
            renumbered = previous is not None and _number(head) != _number(previous)
            changed = strict and previous is not None and head != previous
            if k and (clear or renumbered or changed):
                cuts.append(position.get(j, k))
            last, previous = named, head
            break
    bounds = [0, *sorted(set(cuts) - {0}), len(pages)]
    return [pages[a:b] for a, b in zip(bounds, bounds[1:])]


def _accents(text: str) -> tuple[int, int, int]:
    """English hits, accented words, and other non-English hits, title words included."""
    lower = [w.lower() for w in _WORD.findall(text)]
    accented = sum(1 for w in lower if _ACCENTED.search(w))
    en, other, _ = _evidence(text)
    en += sum(w in _ENGLISH_TITLE for w in lower)
    other += sum(w in _FOREIGN_TITLE for w in lower)
    return en, accented, other - accented


def _english_only(text: str) -> bool:
    """Some English and nothing else, allowing accented names no more often than English."""
    en, accented, other = _accents(text)
    return en > 0 and other == 0 and accented <= en and not _other_script(text)


def _closing_stop(texts: Sequence[str], labels: Sequence[Label], stop: int) -> int:
    """End of the English text, looking past blank pages: following pages stay while they
    show only English, and through a closing formula; unread text before the next language raises.
    """
    end = stop
    while (
        end < len(texts)
        and (labels[end] in ("unknown", "filler") or _english_only(texts[end]))
        and not _signature_list(texts[end])
        and not _bilingual_closing(texts[end])
    ):
        end += 1
    text_pages = [i for i in range(stop, end) if _chars(texts[i]) >= _SHORT_CHARS]
    if len(text_pages) > _MAX_UNCLASSIFIED:
        raise UnclassifiedPageAfterEnglish(text_pages[0])
    if end < len(texts) and labels[end] == "en":
        return end
    keep = stop
    for i in range(stop, end):
        if _english_only(texts[i]):
            keep = i + 1
        elif _chars(texts[i]) >= _BLANK_CHARS:
            break
    foreign = next(
        (
            i
            for i in range(stop, end)
            if _evidence(texts[i])[1] or _signature_list(texts[i]) or _bilingual_closing(texts[i])
        ),
        end,
    )
    closings = [i for i in range(stop, foreign) if _CLOSING.search(texts[i])]
    keep = max(keep, closings[-1] + 1) if closings else keep
    # A page leaning to another language with no English, or a bilingual signatory/closing
    # page, opens the post-text section.
    opens = (
        foreign
        if foreign < end
        and (
            not _evidence(texts[foreign])[0]
            or _signature_list(texts[foreign])
            or _bilingual_closing(texts[foreign])
        )
        else end
    )
    unclassified = [i for i in text_pages if keep <= i < opens]
    if unclassified:
        raise UnclassifiedPageAfterEnglish(min(unclassified))
    return keep


def _signature_list(text: str) -> bool:
    """Signatory headings in two languages ("FOR FRANCE: POUR LA FRANCE:") or an
    English signatory list with a foreign footnote/note and no articles."""
    fr = len(_SIGNATORY_FR.findall(text))
    en = len(_SIGNATORY_EN.findall(text))
    if fr and (en >= 2 or (fr >= 2 and len(_SIGNATORY_ES.findall(text)) >= 2)):
        return True
    return (
        en >= 3
        and _chars(text) >= _SHORT_CHARS
        and _strongly_other(text)
        and not _PROVISION_HEAD.search(text)
    )


def _bilingual_closing(text: str) -> bool:
    """A bilingual testimonium ("EN FOI DE QUOI ... IN FAITH WHEREOF ...") with no articles."""
    return (
        bool(_FRENCH_CLOSING.search(text))
        and bool(_CLOSING.search(text))
        and not _PROVISION_HEAD.search(text)
    )


def _mixed_beside(
    texts: Sequence[str], labels: Sequence[Label], pages: list[int], *, joined: bool = False
) -> list[int]:
    """Mixed pages next to the English text, past pages without text, and mixed running
    text (not a certificate, signature list or bilingual closing) within a few pages, which
    may continue it."""
    page_set = set(pages)
    if joined:
        found = {i for i in pages if labels[i] == "mixed"}
    else:
        found = {
            i
            for i in range(pages[0], pages[-1] + 1)
            if labels[i] == "mixed"
            and not (
                i not in page_set and (_signature_list(texts[i]) or _bilingual_closing(texts[i]))
            )
        }
    for step, edge in ((-1, pages[0]), (1, pages[-1])):
        i = edge + step
        while 0 <= i < len(labels) and labels[i] in ("mixed", "filler", "unknown"):
            if (
                labels[i] == "mixed"
                and not _signature_list(texts[i])
                and not (step > 0 and _bilingual_closing(texts[i]))
            ):
                found.add(i)
            i += step
    lo, hi = max(0, pages[0] - _MIN_GAP), min(len(labels), pages[-1] + 1 + _MIN_GAP)
    found |= {
        i
        for i in range(lo, hi)
        if labels[i] == "mixed"
        and not _BOILERPLATE.search(texts[i][:_BOILERPLATE_LEAD])
        and not _signature_list(texts[i])
        and not _bilingual_closing(texts[i])
    }
    return sorted(found)


def _bilingual_prose(text: str, label: Label) -> bool:
    """Foreign stopwords in clean prose on a page read as neither language; garbled OCR is
    not prose.
    """
    words = text.split()
    prose = sum(bool(_PLAIN_WORD.fullmatch(w)) for w in words) >= _PROSE * len(words)
    stops = _stops(text)
    en, other, _ = _evidence(text)
    return (
        label == "unknown"
        and bool(stops)
        and prose
        and (other >= en or len(stops) >= _STRONG_OTHER)
    )


def _running(text: str) -> bool:
    """Mostly lower-case words, as running text is and a title page is not."""
    words = text.split()
    return 2 * sum(w[:1].islower() for w in words) > len(words)


def _foreign_inside(text: str, label: Label, title_stems: set[str] | None = None) -> bool:
    """A kept page not read as English that shows another language."""
    if label == "filler":
        if (
            title_stems
            and not _strongly_other(text)
            and len(title_stems & set(_stems(text))) / len(title_stems) >= _TITLE_MATCH
        ):
            return False
        return bool(_stops(text)) or _strongly_other(text)
    return _bilingual_prose(text, label)


def english_pages(page_texts: Sequence[str], *, title: str = "") -> list[int]:
    """Zero-based indices of the treaty's English pages; facing pages lose the other language.

    Of several English texts, `title` or a `DOMINANCE`-fold size picks one; else raises.
    """
    labels = [classify(t) for t in page_texts]
    runs = _bridge_tables(page_texts, labels, _runs(labels))
    if not runs:
        mixed = [i for i, label in enumerate(labels) if label == "mixed"]
        if mixed:
            raise MixedLanguagePages(mixed)
        unread = sum(_chars(t) < _BLANK_CHARS for t in page_texts)
        raise EnglishBlockNotFound(
            f"no page reads as English; {unread} of {len(page_texts)} pages carry no text"
        )
    facing: list[list[int]] = []
    candidates: list[list[int]] = []
    for group in _facing(page_texts, labels, runs):
        if len(group) >= _MIN_FACING_RUNS:
            en_pages = [i for run in group for i in run]
            for part in _split(en_pages, page_texts, labels, title, strict=True):
                facing.append(part)
                candidates.append(part)
        else:
            candidates += [
                part for run in group for part in _split(list(run), page_texts, labels, title)
            ]
    pages = _choose(candidates, page_texts, labels, title)
    is_facing = any(pages is part for part in facing)
    is_joined = not is_facing and pages != list(range(pages[0], pages[-1] + 1))
    if not is_facing:
        stop = _closing_stop(page_texts, labels, pages[-1] + 1)
        if is_joined:
            pages = sorted({*pages, *range(pages[-1] + 1, stop)})
        else:
            pages = list(range(pages[0], stop))
    pages = _settle_edges(page_texts, labels, pages, is_facing, title)
    title_stems = set(_stems(_MARKUP.sub(" ", title)))
    mixed = _mixed_beside(page_texts, labels, pages, joined=is_joined)
    mixed += [i for i in pages if _foreign_inside(page_texts[i], labels[i], title_stems)]
    if mixed:
        raise MixedLanguagePages(sorted(set(mixed)))
    english = sum(labels[i] == "en" for i in pages)
    blank = [_chars(page_texts[i]) < _BLANK_CHARS for i in pages]
    # One page without text between English ones is a blank verso; more is an unread scan.
    if 2 * english < len(pages) or any(a and b for a, b in zip(blank, blank[1:])):
        raise UnconfirmedEnglishPages(english, len(pages))
    return pages
