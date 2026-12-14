"""Feminine heading numbers written as units, tens and a following hundred."""

from __future__ import annotations

from functools import cache


def feminine_ordinals() -> dict[str, int]:
    """Build the 1..299 series. The compound form of one differs from the standalone."""
    units = "الحادية الثانية الثالثة الرابعة الخامسة السادسة السابعة الثامنة التاسعة".split()
    tens = "العشرون الثلاثون الأربعون الخمسون الستون السبعون الثمانون التسعون".split()
    words = {"الأولى": 1, "العاشرة": 10}
    for i, unit in enumerate(units, 1):
        if i > 1:
            words[unit] = i
        words[f"{unit} عشرة"] = 10 + i
    for multiple, ten in enumerate(tens, 2):
        # Both nominative and oblique endings occur in printed headings.
        for form in (ten, ten.removesuffix("ون") + "ين"):
            words[form] = 10 * multiple
            for i, unit in enumerate(units, 1):
                words[f"{unit} و{form}"] = 10 * multiple + i
    for word, value in list(words.items()):
        words[f"{word} بعد المائة"] = 100 + value
        words[f"{word} بعد المئة"] = 100 + value
        words[f"{word} بعد المائتين"] = 200 + value
        words[f"{word} بعد المئتين"] = 200 + value
    words.update({"المائة": 100, "المئة": 100, "المئتان": 200, "المائتان": 200})
    return words


@cache
def _compact_ordinals() -> dict[str, str]:
    return {k.replace(" ", ""): str(n) for k, n in feminine_ordinals().items()}


def feminine_number(word: str) -> str | None:
    """Bluebell removes spaces in identifiers. A scanned heading may wrap."""
    if not word.startswith("ال"):
        return None
    return _compact_ordinals().get("".join(word.split()))
