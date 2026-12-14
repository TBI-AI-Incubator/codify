"""Offline review of Arabic article text between transcription and final AKN.

Run with `python -m codify.quality.arabic_retention --help`. Findings are leads
for inspection against the page. This does not change the document or its grade.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path

import structlog
from lxml import etree

from codify.akn._schema import AKN_NS, NS, main_body, parse_xml
from codify.akn.vocabulary import BORROWED_ANCESTORS, is_lifted_note, local_name
from codify.jurisdictions import JurisdictionConfigError, load_config
from codify.lang import normalise_digits, number_run
from codify.pipeline.enrich.anchors import (
    anchor_coverage,
    cached_regex,
    scan_anchors_with_ambiguity,
)
from codify.pipeline.enrich.arabic_normalise import fold_arabic_for_match
from codify.pipeline.enrich.closing import bound_body_at_closing, closing_phrases_for
from codify.pipeline.enrich.kinds import KIND_RANK
from codify.pipeline.enrich.structure import (
    basic_unit_kind,
    normalise_for_scan,
    normalise_rtl_extract,
)

_NUMBER = re.compile(r"(?P<bracket>\([^\S\n]*)?(?P<value>\d+(?:[.,]\d+)*)(?(bracket)[^\S\n]*\))")
_PREFIX = re.compile(r"%[^\S\n]*")
_SUFFIX = re.compile(r"[^\S\n]*%")
_NEGATION = re.compile(r"\b[وف]?(?:ب(?=لا|غير|دون))?(لا|لم|لن|ليس|ليست|غير|دون|الا)\b")
_NUMBER_LABEL = re.compile(r"^(?:ال)?مادة\s*")
_BLOCKS = {"p", "num", "heading", "subheading", "td", "th", "br", "eol"}


@dataclass(frozen=True)
class Loss:
    article: str
    eid: str | None
    kind: str
    token: str
    source_count: int
    akn_count: int


@dataclass
class Report:
    stage: str = "transcription_to_akn"
    source_articles: int = 0
    compared: int = 0
    unsupported_numbers: int = 0
    empty_source: list[str] = field(default_factory=list)
    unanchored: list[str] = field(default_factory=list)
    ambiguous: list[str] = field(default_factory=list)
    ambiguous_rates: list[str] = field(default_factory=list)
    missing_articles: list[str] = field(default_factory=list)
    empty_articles: list[str] = field(default_factory=list)
    losses: list[Loss] = field(default_factory=list)


def _rates(text: str, numbers: list[re.Match[str]]) -> tuple[set[int], bool]:
    """Match each sign once. Prefer an attached value over a spaced neighbour.

    In a flattened row, "(20) %5" means 5 percent. A tie like "20 % 5"
    needs the page unless another sign already accounts for one value.
    """
    choices: dict[int, list[tuple[int, int]]] = {m.start(): [] for m in re.finditer("%", text)}
    starts = {m.start(): i for i, m in enumerate(numbers)}
    for prefix in _PREFIX.finditer(text):
        if (index := starts.get(prefix.end())) is not None:
            choices[prefix.start()].append((int(len(prefix[0]) > 1), index))
    for i, number in enumerate(numbers):
        if suffix := _SUFFIX.match(text, number.end()):
            choices[suffix.end() - 1].append((int(len(suffix[0]) > 1), i))

    rates: set[int] = set()
    ties: list[tuple[int, int]] = []
    for options in choices.values():
        if len(options) == 2 and options[0][0] == options[1][0]:
            ties.append((options[0][1], options[1][1]))
        elif options:
            rates.add(min(options)[1])
    # Propagate an unambiguous endpoint through adjacent rates in either direction.
    for sequence in (ties, reversed(ties)):
        for left, right in sequence:
            if left in rates or right in rates:
                rates.update((left, right))
    return rates, len(rates) != len(choices)


def _tokens(text: str) -> tuple[Counter[tuple[str, str]], bool]:
    text = normalise_digits(normalise_rtl_extract(unicodedata.normalize("NFKC", text)))
    text = text.translate(str.maketrans("٪٫٬", "%.,"))
    tokens: Counter[tuple[str, str]] = Counter()
    numbers = list(_NUMBER.finditer(text))
    rates, uncertain = _rates(text, numbers)
    for i, match in enumerate(numbers):
        value = match["value"]
        tokens["number", value] += 1
        if i in rates:
            tokens["percentage", value] += 1
    for word in _NEGATION.findall(fold_arabic_for_match(text)):
        tokens["negation", word] += 1
    return tokens, uncertain


def _article_text(el: etree._Element, *, prose_only: bool = False) -> str:
    """Join inline text, keeping neighbouring paragraphs and table cells apart."""
    parts = [el.text or ""]
    for child in el:
        label = local_name(child.tag) in {"num", "heading", "subheading"}
        if isinstance(child.tag, str) and not is_lifted_note(child) and not (prose_only and label):
            text = _article_text(child, prose_only=prose_only)
            parts.append(f" {text} " if local_name(child.tag) in _BLOCKS else text)
        parts.append(child.tail or "")
    return "".join(parts)


def _outside_body(el: etree._Element, body: etree._Element) -> bool:
    """Check wrappers inside the body only. The instrument itself can be a schedule."""
    for parent in el.iterancestors():
        if parent is body:
            break
        tag = local_name(parent.tag)
        if tag in BORROWED_ANCESTORS or tag in {"attachments", "attachment", "schedule", "annex"}:
            return True
        if tag in {"doc", "hcontainer", "blockContainer"} and (
            parent.get("name") or ""
        ).strip().casefold() in {"schedule", "annex", "attachment"}:
            return True
    return False


def _akn_articles(xml: str | bytes) -> dict[str, list[etree._Element]]:
    body = main_body(parse_xml(xml))
    if body is None:
        raise ValueError("No AKN body found")
    language = body.getparent().find(
        "akn:meta/akn:identification/akn:FRBRExpression/akn:FRBRlanguage", NS
    )
    if language is not None and language.get("language") not in {"ar", "ara"}:
        raise ValueError("The AKN expression must be Arabic")
    articles: dict[str, list[etree._Element]] = defaultdict(list)
    for el in body.iter(f"{{{AKN_NS}}}article"):
        if _outside_body(el, body):
            continue
        num = el.find("akn:num", NS)
        if num is None:
            continue
        label = _NUMBER_LABEL.sub("", normalise_rtl_extract(_article_text(num)).strip(), count=1)
        value = normalise_digits(label).strip(" \n\t()[]:.")
        if value.isdecimal():
            articles[number_run(value)].append(el)
    return articles


def _source_articles(
    source: str, jurisdiction: str, doctype: str
) -> tuple[Report, dict[str, list[str]], set[str]]:
    """Repeat the configured scan, retaining evidence of dropped duplicate markers."""
    config = load_config(jurisdiction)
    if basic_unit_kind(config, doctype) != "article":
        raise ValueError("This check requires a document class numbered by article")
    text = normalise_for_scan(source, jurisdiction)
    scan = scan_anchors_with_ambiguity(
        text, cached_regex(jurisdiction, doctype), country=jurisdiction, doctype=doctype
    )
    bound = bound_body_at_closing(
        text, scan.anchors, closing_phrases_for(jurisdiction), country=jurisdiction
    )
    # Ambiguity offsets index the original scan, before the closing span was cut.
    end = bound.cut_at if bound.cut_at is not None else len(text)
    anchors = []
    for anchor in bound.source_anchors:
        if anchor.char_offset >= end:
            break
        if anchor.kind == "schedule" and not anchor.quoted_amendment:
            end = anchor.char_offset
            break
        anchors.append(anchor)
    coverage = anchor_coverage(text[:end], anchors, config, doctype, "article")
    report = Report(unanchored=sorted(coverage.missing))
    duplicates = [
        span
        for span in scan.ambiguity
        if span.start < end
        and span.kind == "duplicate_number"
        and span.detail.get("kind") == "article"
    ]
    repeated = {number_run(normalise_digits(str(span.detail["number"]))) for span in duplicates}
    # The fallback points at the number below the heading. Its keyword holds
    # the whole preceding heading, which belongs with this article's text.
    headings: dict[int, int] = {}
    for anchor in anchors:
        if anchor.source_pass == "numbered_heading_fallback":  # noqa: S105
            pos = anchor.char_offset
            while pos and text[pos - 1].isspace():
                pos -= 1
            headings[anchor.char_offset] = pos - len(anchor.keyword)
    # Even a discarded marker closes the preceding article's text.
    stops = sorted(
        [
            headings.get(a.char_offset, a.char_offset)
            for a in anchors
            if not a.quoted_amendment and KIND_RANK.get(a.kind, 99) <= KIND_RANK["article"]
        ]
        + [span.start for span in duplicates]
        + [end]
    )
    bodies: dict[str, list[str]] = defaultdict(list)
    for anchor in anchors:
        if anchor.kind != "article" or anchor.quoted_amendment:
            continue
        report.source_articles += 1
        number = normalise_digits(anchor.number or "")
        if not number.isdecimal():
            report.unsupported_numbers += 1
            continue
        stop = stops[bisect_right(stops, anchor.char_offset)]
        section = text[anchor.char_offset : stop].lstrip()
        if anchor.char_offset in headings:
            body = re.sub(r"^\d+\s*[-–—]", "", section, count=1)
            section = f"{anchor.keyword} {body}"
        else:
            section = section.removeprefix(anchor.matched_text)
        bodies[number_run(number)].append(section)

    return report, bodies, repeated


def audit_arabic_retention(
    source: str, xml: str | bytes, *, jurisdiction: str, doctype: str = "act"
) -> Report:
    """Align decimal article numbers in the main body, abstaining on collisions."""
    target = _akn_articles(xml)
    report, bodies, repeated = _source_articles(source, jurisdiction, doctype)
    for number, spans in bodies.items():
        matches = target.get(number, [])
        if number in repeated or len(spans) > 1 or len(matches) > 1:
            report.ambiguous.append(number)
            continue
        if not matches:
            report.missing_articles.append(number)
            continue
        if not any(c.isalnum() for c in spans[0]):
            report.empty_source.append(number)
            continue
        article = matches[0]
        if not any(c.isalnum() for c in _article_text(article, prose_only=True)):
            report.empty_articles.append(number)
            continue
        # Child labels count towards token retention, but cannot establish prose.
        content = [
            _article_text(child)
            for child in article
            if isinstance(child.tag, str)
            and local_name(child.tag) != "num"
            and not is_lifted_note(child)
        ]
        report.compared += 1
        before, source_uncertain = _tokens(spans[0])
        after, target_uncertain = _tokens(" ".join(content))
        if source_uncertain or target_uncertain:
            report.ambiguous_rates.append(number)
        for key in before - after:
            if key[0] == "percentage" and target_uncertain:
                continue
            report.losses.append(Loss(number, article.get("eId"), *key, before[key], after[key]))
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("transcription", type=Path, help="UTF-8 source.txt from ingest-one")
    parser.add_argument("akn", type=Path, help="final.akn.xml in Arabic")
    parser.add_argument("--jurisdiction", required=True)
    parser.add_argument("--doctype", default="act")
    args = parser.parse_args()
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=sys.stderr))
    try:
        report = audit_arabic_retention(
            args.transcription.read_text(encoding="utf-8"),
            args.akn.read_bytes(),
            jurisdiction=args.jurisdiction,
            doctype=args.doctype,
        )
    except (OSError, ValueError, etree.XMLSyntaxError, JurisdictionConfigError) as exc:
        parser.error(str(exc))
    print(json.dumps(asdict(report), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
