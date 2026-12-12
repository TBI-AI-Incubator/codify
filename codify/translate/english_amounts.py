"""Conservative consistency checks on English monetary clauses.

These are review signals, never edits. A contradiction in the English alone
cannot tell us which amount, if either, agrees with the original.
"""

from __future__ import annotations

import re
from typing import NamedTuple

_SMALL = {
    word: n
    for n, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve "
        "thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
    )
}
_TENS = {
    word: 10 * n
    for n, word in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)
}
_SCALES = {"thousand": 1000, "million": 10**6, "billion": 10**9}


def _group(words: list[str]) -> int | None:
    """One non-zero group of up to three digits."""
    value = 0
    if len(words) >= 2 and words[1] == "hundred":
        hundreds = _SMALL.get(words[0], 0)
        if not 1 <= hundreds <= 9:
            return None
        value = hundreds * 100
        words = words[2:]
        if not words:
            return value
        if words[0] == "and":
            words = words[1:]
    if len(words) == 1:
        tail = _SMALL.get(words[0]) or _TENS.get(words[0])
        if tail:
            return value + tail
    if len(words) == 2 and words[0] in _TENS:
        ones = _SMALL.get(words[1], 0)
        if 1 <= ones <= 9:
            return value + _TENS[words[0]] + ones
    return None


def _cardinal(phrase: str) -> int | None:
    if phrase == "zero":
        return 0
    words = phrase.replace("-", " ").split()
    total = start = 0
    previous = 10**12
    for i, word in enumerate(words):
        if word not in _SCALES:
            continue
        scale = _SCALES[word]
        group = _group(words[start:i])
        if group is None or scale >= previous:
            return None
        total += group * scale
        previous = scale
        start = i + 1
    if start == len(words):
        return total
    if start and words[start] == "and":
        start += 1
    tail = _group(words[start:])
    return None if tail is None else total + tail


# Match a whole integer and an explicit currency, never a suffix of a decimal
# or just the number in an unrelated duration. Spaces are normalised first.
_INTEGER = r"(?:[0-9]{1,3}(?:[,٬ ][0-9]{3}){1,4}|[0-9]{1,15})"
_WORD = "(?:" + "|".join((*_SMALL, *_TENS, *_SCALES, "hundred", "and")) + ")"
_PHRASE = rf"{_WORD}(?:[ -]{_WORD}){{0,31}}"
_UNIT = (
    r"(?:(?:us |u\.s\. |american )?dollars?|(?:jordanian |iraqi |kuwaiti )?dinars?"
    r"|(?:(?:new israeli |israeli new |israeli )?shekels?|nis)"
    r"|(?:british |egyptian )?pounds?|euros?|usd|jod|ils|eur)"
)
_AMOUNT = re.compile(
    r"(?<![\w.,٫٬(\-])(?<!\d )"
    rf"(?:\((?P<bracketed>{_INTEGER})\)(?: (?P<after>{_PHRASE}))? (?P<unit>{_UNIT})"
    rf"|(?P<digits>{_INTEGER}) (?:\((?P<inside>{_PHRASE}) (?P<inner_unit>{_UNIT})\)"
    rf"|(?:\((?P<words>{_PHRASE})\) )?(?P<outer_unit>{_UNIT})))"
    r"(?!\w)"
)
_RATE = re.compile(
    r"(?: (?:per|an?|each|for each) | ?/ ?)(?P<period>second|minute|hour|day|week|month|year)\b"
    r"| (?:per|an?|each|for|every|hourly|daily|weekly|monthly|annually|yearly)\b| ?/"
)
_LOWER = r"(?:(?:not (?:be )?|no )less than|at least|a minimum of)"
_UPPER = r"(?:(?:not (?:be )?|no )more than|not exceeding|at most|a maximum of)"
_BOUND = re.compile(rf"\b(?:(?P<minimum>{_LOWER})|{_UPPER}) $")
# Avoid treating an enumerator followed by a price as a contradiction.
_AMOUNT_CONTEXT = re.compile(
    r"\b(?:(?:fine|amount|deposit|fee|payment|penalty|sum) of|"
    r"equal to|amounting to|pay|paid|worth) $"
)
_CITATION = re.compile(r"\b(?:section|article|paragraph|item|chapter|schedule|part|annex) $")
_CONNECTOR = re.compile(r",? (?:and|but) ")
# A second rate must end the clause. Extra words can change the basis,
# e.g. "per hour per employee" or "per hour worked".
# Without a clause boundary the second amount may be a partial
# amount ("and fifty cents") or have a different basis ("each day").
_BOUND_END = re.compile(
    r"(?:[.;:!?)](?: |$)|, (?!per |for |each |every |a |an )| or (?:its |the )?equivalent\b|$)"
)
_RATE_END = re.compile(r"(?:[.;:!?)](?: |$)|$)")

# Leave unqualified dollars and dinars distinct from specific currencies.
_ALIASES = {
    "us dollar": "usd",
    "u.s. dollar": "usd",
    "american dollar": "usd",
    "jordanian dinar": "jod",
    "new israeli shekel": "ils",
    "israeli new shekel": "ils",
    "euro": "eur",
}


def _currency(name: str) -> str:
    if name == "nis":
        return "ils"
    if name == "ils":
        return name
    singular = name.removesuffix("s")
    return _ALIASES.get(singular, singular)


class _Bound(NamedTuple):
    minimum: bool
    value: int
    unit: str
    start: int
    end: int


def amount_conflicts(paragraph: str) -> tuple[list[str], list[str]]:
    """Return inverted ranges and numeral/word conflicts in one paragraph."""
    text = " ".join(paragraph.lower().split())
    inverted: list[str] = []
    mismatched: list[str] = []
    previous: _Bound | None = None
    for match in _AMOUNT.finditer(text):
        digits = match["bracketed"] or match["digits"]
        if " " in digits and _CITATION.search(text, max(0, match.start() - 32), match.start()):
            continue
        value = int(digits.replace(",", "").replace("٬", "").replace(" ", ""))
        unit = _currency(match["unit"] or match["inner_unit"] or match["outer_unit"])
        phrase = match["after"] or match["inside"] or match["words"]
        bound = _BOUND.search(text, max(0, match.start() - 32), match.start())
        if phrase:
            # "(2) Five dollars" can start a numbered list. Only pair a
            # bracketed numeral with bare words in an explicit money context.
            if (
                match["after"]
                and not bound
                and not _AMOUNT_CONTEXT.search(text, max(0, match.start() - 32), match.start())
            ):
                continue
            spelled = _cardinal(phrase)
            if spelled is None:
                continue
            if spelled != value:
                mismatched.append(match[0])
        if not bound:
            continue
        # Rate qualifiers affect comparisons, never digit/word agreement.
        # Only pair explicit matching periods. Other rates are ambiguous.
        end_of_amount = match.end()
        rate = _RATE.match(text, end_of_amount)
        if rate:
            if not rate["period"]:
                continue
            unit += "/" + rate["period"]
            end_of_amount = rate.end()
        current = _Bound(bool(bound["minimum"]), value, unit, bound.start(), end_of_amount)
        if (
            previous
            and current.minimum != previous.minimum
            and current.unit == previous.unit
            and _CONNECTOR.fullmatch(text, previous.end, current.start)
            and (_BOUND_END if rate is None else _RATE_END).match(text, current.end)
        ):
            minimum, maximum = (current, previous) if current.minimum else (previous, current)
            if minimum.value > maximum.value:
                inverted.append(text[previous.start : current.end])
        previous = current
    return inverted, mismatched
