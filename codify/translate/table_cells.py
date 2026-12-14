"""Translate table text that cannot be written as a whole paragraph."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import batched, count, pairwise
from typing import cast

import regex
from lxml import etree
from pydantic import BaseModel, StrictInt

from codify.akn import AKN_NS
from codify.akn.vocabulary import BORROWED_ANCESTORS, local_name
from codify.core.llm import LLMClient, is_connection_class_error
from codify.translate.audit import _has_alien_letters, alien_patterns_for
from codify.translate.translate_bodies import _UNTRANSLATED_MARKER
from codify.translate.write import _length_implausible, _sanitise_target_text

_NS = f"{{{AKN_NS}}}"
_EXCLUDED = BORROWED_ANCESTORS | {"authorialNote", "table"}
_SYSTEM = (
    "Translate legislative table cells. Each group contains the text fragments of one "
    "paragraph in reading order, including the labels of links. Return one translation "
    "per key, keeping each fragment in its original place. Copy numbers, signs, "
    "parentheses, percentages, times, ratios and literal tags exactly. Return plain text "
    "without commentary."
)
# Keep literal tags out of the script check. Inequalities such as "< 5" are prose.
_TAG = re.compile(r"""</?[a-zA-Z!?](?:"[^"]*"|'[^']*'|[^"'<>])*>""")
# Compare each fragment separately so even moving an amount into a link fails.
# Parentheses can carry the sign of an accounting amount, even across a link.
_PROTECTED = regex.compile(
    _TAG.pattern
    + r"|(?:[+−-]\s*)?[.,٫．，﹒﹐]?\d+"
    + r"(?:(?:[.,٬٫．，﹒﹐’'\u00a0\u202f]|\s*[:：﹕/／⁄xX]\s*)\d+)*"
    + r"(?:[eE][+−-]?\d+)?"
    # ASCII multiplication and exponentiation fall outside Unicode Sm.
    + r"|[\p{N}\p{Sm}\p{Sc}\p{Pd}*^＊＾%٪％﹪‰‱()（）﹙﹚]"
)
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


class _Fragment(BaseModel):
    key: StrictInt
    text: str


class _Translations(BaseModel):
    fragments: list[_Fragment]


@dataclass(frozen=True)
class _Slot:
    key: int
    node: etree._Element
    field: str
    source: str


def _paragraphs(root: etree._Element) -> Iterator[etree._Element]:
    """Ordinary body and annex paragraphs already belong to the per-eId writer."""
    for table in root.iter(_NS + "table"):
        parent = table.getparent()
        if parent is None or any(local_name(a.tag) in _EXCLUDED for a in table.iterancestors()):
            continue
        preface = parent.tag == _NS + "preface"
        if not preface and parent.tag not in {
            _NS + "intro",
            _NS + "content",
            _NS + "wrapUp",
            _NS + "mainBody",
        }:
            continue
        for row in table.iterchildren(_NS + "tr"):
            for cell in row.iterchildren(_NS + "th", _NS + "td"):
                for p in cell.iterchildren(_NS + "p"):
                    # Only flat references are supported. A nested note or other
                    # inline structure must never be flattened or partly patched.
                    if (preface or len(p)) and all(c.tag == _NS + "ref" and len(c) == 0 for c in p):
                        yield p


def _slots(p: etree._Element, keys: Iterator[int]) -> Iterator[_Slot]:
    for node in (p, *p):
        for field in ("text",) if node is p else ("text", "tail"):
            text = getattr(node, field)
            if text and any(c.isalpha() for c in _TAG.sub("", text)):
                yield _Slot(next(keys), node, field, text)


def _replacement(slot: _Slot, text: str, alien: list[re.Pattern[str]]) -> str | None:
    source = slot.source
    # Captured tags occupy the odd positions. Their attributes are literal data.
    parts = re.split(f"({_TAG.pattern})", text)
    parts[::2] = [_sanitise_target_text(part) for part in parts[::2]]
    target = "".join(parts).strip()
    prose = "".join(parts[::2])
    if (
        not any(c.isalpha() for c in prose)
        or _length_implausible(_TAG.sub("", source), prose)
        or _INVALID_XML.search(target)
        or _UNTRANSLATED_MARKER in target
        or _has_alien_letters(prose, alien)
        or _PROTECTED.findall(target) != _PROTECTED.findall(source)
    ):
        return None
    return source.replace(source.strip(), target, 1)


def _unsafe_boundary(
    p: etree._Element, slots: list[_Slot], replacements: list[str | None], target_language: str
) -> bool:
    """A reference can start inside a source word, decimal, time or fraction.

    Include untranslated numeric labels and punctuation between fragments. Inserting
    a space unconditionally could itself change a legal identifier.
    """
    changes = {(s.node, s.field): v for s, v in zip(slots, replacements, strict=True)}
    fragments = [changes.get((p, "text"), p.text)]
    for ref in p:
        fragments.extend(changes.get((ref, key), getattr(ref, key)) for key in ("text", "tail"))
    # A separator at the edge of a fragment may only be recognisable when
    # both digits are visible. Keep the per-fragment check against moving amounts.
    source = "".join(p.itertext())
    target = "".join(part for part in fragments if part)
    if _PROTECTED.findall(source) != _PROTECTED.findall(target):
        return True
    return target_language.strip().lower() in {"en", "eng", "english"} and any(
        left[-1].isalnum() and right[0].isalnum() and (left[-1].isalpha() or right[0].isalpha())
        for left, right in pairwise(part for part in fragments if part)
    )


async def translate_table_cells(
    akn_xml: str, *, target_language: str, notes_block: str, llm: LLMClient
) -> tuple[str, list[dict[str, str]]]:
    """Patch skipped cells on the translated clone, atomically per paragraph."""
    if "table" not in akn_xml:
        return akn_xml, []
    root = etree.fromstring(akn_xml.encode())
    alien = alien_patterns_for(target_language)
    flags: list[dict[str, str]] = []
    keys = count()
    groups = ((p, slots) for p in _paragraphs(root) if (slots := list(_slots(p, keys))))
    changed = False
    for batch in batched(groups, 20):
        payload = [[{"key": s.key, "text": s.source.strip()} for s in slots] for _, slots in batch]
        prompt = (
            f"{notes_block}\n\nTarget language: {target_language}\n\n"
            f"Cells:\n{json.dumps(payload, ensure_ascii=False)}"
        )
        try:
            response = await llm.chat_schema(prompt, _Translations, system=_SYSTEM)
        except Exception as exc:
            if is_connection_class_error(exc):
                raise
            response = _Translations(fragments=[])
        replies = {f.key: f.text for f in response.fragments}
        expected = {s.key for _, slots in batch for s in slots}
        if len(replies) != len(response.fragments) or not replies.keys() <= expected:
            replies.clear()
        for p, slots in batch:
            replacements = [_replacement(s, replies.get(s.key, ""), alien) for s in slots]
            # A name or abbreviation can legitimately stay unchanged. A complete
            # echo needs review even when the languages share a script.
            if (
                None in replacements
                or all(
                    value == slot.source for slot, value in zip(slots, replacements, strict=True)
                )
                or (len(p) and _unsafe_boundary(p, slots, replacements, target_language))
            ):
                flags.append(
                    {
                        "location": p.get("eId")
                        or next((a.get("eId") for a in p.iterancestors() if a.get("eId")), "table"),
                        "issue": "Table translation missing, unchanged or unsafe. Source retained.",
                        "code": "translate_table_cell_fallback",
                    }
                )
                continue
            changed = True
            for slot, value in zip(slots, replacements, strict=True):
                setattr(slot.node, slot.field, value)
    if not changed:
        return akn_xml, flags
    return cast(str, etree.tostring(root, encoding="unicode")), flags
