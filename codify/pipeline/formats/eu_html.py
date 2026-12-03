"""EUR-Lex legacy HTML → AKN4EU.

Acts published before FORMEX exist at Cellar only as an HTML 4.01 rendering of
the Official Journal text: one `<p>` per block inside `div#TexteOnly`, with the
title first, the preamble up to the enacting formula, `Article N` on a line of
its own before each article, and the signature block from `Done at`. The
structure is regular enough to segment deterministically, so these acts take
the same enrichment and validation as a FORMEX act rather than the LLM lane,
which reads every cross-reference to an article as an article.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from itertools import islice
from typing import Self

from lxml import etree, html

AKN_NS = "http://docs.oasis-open.org/legaldocml/ns/akn/3.0"

# A heading is `Article N` or `ARTICLE N`, alone or with a short capitalised
# title; a sentence starting "Article 1 shall apply" and a lowercase "article 2" are prose.
_ARTICLE = re.compile(
    r"^(?:Article|ARTICLE)[\s\u2013\u2014-]+(\d+)([A-Za-z]{0,2})(?:\s*[-:\u2013]?\s+([A-Z][^.;:]{0,80}))?$"
)
_ANNEX = re.compile(r"^ANNEX(?:\s+([IVXLC]+|\d+|[A-Z]))?$")
_ENACTING = re.compile(
    r"^(HAS|HAVE)\s+(ADOPTED|DECIDED|MADE)\b.*:$|^HAS DECIDED AS FOLLOWS:$", re.IGNORECASE
)
_DONE_AT = re.compile(r"^Done at\b", re.IGNORECASE)
_NUMBERED_PARA = re.compile(r"^(\d{1,3})\.\s+(.*)$", re.DOTALL)
_MONTHS = {
    m: i
    for i, m in enumerate(
        (
            "january", "february", "march", "april", "may", "june", "july",
            "august", "september", "october", "november", "december",
        ),
        start=1,
    )
}  # fmt: skip
_LONG_DATE = re.compile(r"\b(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})\b")
_OJ_SOURCE = re.compile(
    r"Official Journal\s+(?:L\s*)?(\w+)\s*,\s*(\d{2})/(\d{2})/(\d{4})\s+P\.\s*(\d+)"
)


class EurlexHtmlError(ValueError):
    """The HTML is not an act this converter can segment."""


@dataclass
class _Act:
    title: str
    preamble: list[str] = field(default_factory=list)
    formula: str | None = None
    postamble: list[str] = field(default_factory=list)
    articles: list[tuple[str, str | None, list[str]]] = field(default_factory=list)
    conclusions: list[str] = field(default_factory=list)
    annexes: list[tuple[str, list[str]]] = field(default_factory=list)
    oj: dict[str, str] = field(default_factory=dict)
    duplicate_paragraphs: int = 0


# Older renderings drop the `oj-` prefix from these classes.
_HEADER_CLASS = re.compile(r"^(?:oj-)?hd-")
_XML_DECLARATION = re.compile(r"^\ufeff?\s*<\?xml[^>]*\?>", re.IGNORECASE)


def is_eurlex_html(text: str) -> bool:
    """HTML 4.01 or XHTML, with or without an XML declaration in front."""
    head = _XML_DECLARATION.sub("", text[:300]).lstrip("\ufeff \t\r\n").lower()
    return head.startswith("<!doctype html") or head.startswith("<html")


def _blocks(text: str) -> tuple[list[str], dict[str, str], dict[str, int]]:
    """The act's text blocks in order, and the OJ reference from the page's metadata."""
    # Already decoded: lxml refuses a str that still declares its encoding.
    root = html.fromstring(_XML_DECLARATION.sub("", text, count=1))
    oj: dict[str, str] = {}
    for meta in root.iter("meta"):
        if meta.get("name") == "DC.source":
            m = _OJ_SOURCE.search(meta.get("content") or "")
            if m:
                number, day, month, year, page = m.groups()
                oj = {"number": number, "date": f"{year}-{month}-{day}", "page": page}
    container = root.get_element_by_id("TexteOnly", None)
    if container is None:
        container = root.find("body")
        if container is None:
            raise EurlexHtmlError("no body in the HTML")
    # The XHTML rendering's running header (date, OJ page) is a table, not the title.
    for table in list(container.iter("table")):
        if any(_HEADER_CLASS.match(p.get("class") or "") for p in table.iter("p")):
            table.drop_tree()
    # Cellar's older pages open `<p><TXT_TE>` and never close the `<p>`, so the parser
    # nests the whole act inside it; a paragraph holding paragraphs is unwrapped.
    for outer in [p for p in container.iter("p") if next(p.iterdescendants("p"), None) is not None]:
        outer.drop_tag()
    # A line break is a space, so `Effective<br>immediately` keeps its two words.
    for br in container.iter("br"):
        br.tail = " " + (br.tail or "")
    # An image is content the page holds only as pixels: named in place, and counted.
    images = 0
    for img in list(container.iter("img")):
        images += 1
        src = img.get("src") or ""
        # An inline image's src is the whole picture in base64; its alt names it.
        alt = img.get("alt") or ""
        name = alt if src[:5].lower() == "data:" else (src or alt)
        marker = f"[image not transcribed: {name}]"
        if _inside_block(img, container):
            img.tail = f" {marker} " + (img.tail or "")
        else:
            p = img.makeelement("p")
            p.text = marker
            img.addprevious(p)
    blocks: list[str] = []
    previous_title = False
    for el in container.iter(*_BLOCK_TAGS):
        if _inside_block(el, container):
            continue  # a nested block's text is already in its outer block
        # The XHTML rendering splits the title over several lines; it is one block.
        is_title = el.get("class") in ("oj-doc-ti", "doc-ti")
        if is_title and previous_title:
            blocks[-1] += " " + " ".join(el.text_content().split())
            continue
        joined = _row_block(el) if el.tag == "tr" else _text(el)
        if joined:
            blocks.append(joined)
        previous_title = is_title and bool(joined)
    tables = sum(1 for _ in container.iter("table"))
    return (
        blocks,
        oj,
        {
            "tables": tables,
            "images": images,
            "discarded_chars": _uncaptured_chars(container),
        },
    )


_BLOCK_TAGS = ("p", "h1", "h2", "h3", "li", "tr")


def _inside_block(el: etree._Element, container: etree._Element) -> bool:
    parent = el.getparent()
    while parent is not None and parent is not container:
        if parent.tag in _BLOCK_TAGS:
            return True
        parent = parent.getparent()
    return False


def _text(el: etree._Element) -> str:
    return " ".join(el.text_content().split())


def _cells(tr: etree._Element) -> list[etree._Element]:
    return [c for c in tr if c.tag in ("td", "th")]


_POINT_NUM = r"[a-z]{1,2}|[ivxl]+"
_POINT_LABEL = re.compile(rf"^\(({_POINT_NUM})\)$")
# A list's label cell: `(a)`, `(12)`, `3.`, `2.1.`, a dash, or one opening a quotation.
_LIST_LABEL = re.compile(
    r"^\u2018?(?:\([0-9A-Za-z]{1,4}\)|\d{1,3}(?:\.\d{1,3})*\.|[\u2013\u2014\u2022-])$"
)


@dataclass
class _Point:
    """A point whose sub-points the XHTML nests as tables inside its text cell."""

    num: str
    lead: list[str] = field(default_factory=list)
    points: list[_Point] = field(default_factory=list)
    wrap: list[str] = field(default_factory=list)

    def add_text(self, blocks: list[str]) -> None:
        (self.wrap if self.points else self.lead).extend(blocks)

    def raw(self) -> str:
        """Every source character the tree holds, without the separators it adds."""
        lines = [*self.lead, *(p.raw() for p in self.points), *self.wrap]
        return " ".join([f"({self.num})", *(getattr(t, "raw", t) for t in lines)])


class _Line(str):
    """A block's text as emitted, and its characters as the source holds them."""

    raw: str

    def __new__(cls, text: str, raw: str) -> _Line:
        line = super().__new__(cls, text)
        line.raw = raw
        return line


class _Item(str):
    """A list item's own table row, and where in its text each nested item's text
    starts: an article or signature run in there is that item's text, not a heading."""

    starts: frozenset[int]

    def __new__(cls, text: str, starts: frozenset[int] = frozenset()) -> Self:
        item = super().__new__(cls, text)
        item.starts = starts
        return item


class _Block(_Item):
    """A point row's flat text, which every pass reads, and the tree of its sub-points."""

    point: _Point

    def __new__(cls, text: str, point: _Point, starts: frozenset[int] = frozenset()) -> _Block:
        block = super().__new__(cls, text, starts)
        block.point = point
        return block


# Marks where a nested list item's text starts while a row is flattened; see `_unmark`.
_MARK = "\x00"  # Parsed element text cannot contain NUL.


def _unmark(text: str) -> tuple[str, frozenset[int]]:
    """The text without its marks, and the offsets they stood at."""
    pieces = text.split(_MARK)
    starts: set[int] = set()
    at = 0
    for piece in pieces[:-1]:
        at += len(piece)
        starts.add(at)
    return "".join(pieces), frozenset(starts)


def _is_list_label(text: str) -> bool:
    return bool(_LIST_LABEL.match(text) or _POINT_LABEL.match(text.removeprefix("\u2018")))


def _rows(table: etree._Element) -> Iterator[etree._Element]:
    """A table's own rows, lazily, whether or not the page wraps them in `<tbody>`."""
    for child in table:
        if child.tag == "tr":
            yield child
        elif child.tag in ("thead", "tbody", "tfoot"):
            yield from child.iterchildren("tr")


def _only_row(tr: etree._Element) -> bool:
    section = tr.getparent()
    table = section if section.tag == "table" else section.getparent()
    return len(list(islice(_rows(table), 2))) == 1  # a second row settles it


def _list_item(tr: etree._Element, cells: list[etree._Element]) -> bool:
    """A list item's own table: one row of a label cell and a text cell, no header."""
    if len(cells) != 2 or any(c.tag != "td" for c in cells):
        return False
    return _is_list_label(_text(cells[0])) and _only_row(tr)


def _flat_row(tr: etree._Element, mark: bool = False) -> str:
    """A row on one line. The XHTML gives each list item a table of its own, so a
    lone row with a list label reads as the label then its text; other rows keep
    their cells apart."""
    elements = _cells(tr)
    cells = [_cell_text(c, mark) for c in elements]
    if all(cells) and _list_item(tr, elements):
        return f"{cells[0]} {_MARK if mark else ''}{cells[1]}"
    return " | ".join(c for c in cells if c)


def _cell_text(cell: etree._Element, mark: bool = False) -> str:
    """A cell's text, a table inside it keeping its cell separators as one outside does.
    A cell with text outside its blocks reads as plain text, so none is lost."""
    blocks = [el for el in cell.iter(*_BLOCK_TAGS) if not _inside_block(el, cell)]
    raw = [_text(el) for el in blocks]
    text = _text(cell)
    if _SPACE.sub("", "".join(raw)) != _SPACE.sub("", text):
        return text
    lines = (
        _flat_row(el, mark) if el.tag == "tr" else line
        for el, line in zip(blocks, raw, strict=True)
    )
    return " ".join(line for line in lines if line)


def _quoted_item(tr: etree._Element) -> bool:
    cells = _cells(tr)
    return _list_item(tr, cells) and _text(cells[0]).startswith("\u2018")


def _point_tree(tr: etree._Element) -> _Point | None:
    """A point row as a tree: text before its first nested point row is the lead-in,
    and text after a nested point stays with it, except after the last."""
    cells = _cells(tr)
    m = _POINT_LABEL.match(_text(cells[0])) if len(cells) == 2 else None
    if m is None or not _list_item(tr, cells):
        return None  # a data table's rows are not sub-points, whatever their labels
    if any(_quoted_item(row) for row in cells[1].iter("tr") if not _inside_block(row, cells[1])):
        # A point quoting replacement points is amending text: they stay in its text.
        text = _text(cells[1])
        return _Point(m.group(1), lead=[_Line(_cell_text(cells[1]), text)] if text else [])
    point = _Point(m.group(1))
    after: list[str] = []
    for el in cells[1].iter(*_BLOCK_TAGS):
        if _inside_block(el, cells[1]):
            continue
        child = _point_tree(el) if el.tag == "tr" else None
        if child is None:
            text = _text(el)
            if text:
                line = _Line(_flat_row(el), text) if el.tag == "tr" else text
                (after if point.points else point.lead).append(line)
            continue
        if after:
            point.points[-1].add_text(after)
            after = []
        point.points.append(child)
    point.wrap = after
    return point


_SPACE = re.compile(r"\s")


def _row_block(tr: etree._Element) -> str:
    """A table row is one block; a point row holding point rows also keeps their tree."""
    text = _text(tr)
    flat, starts = _unmark(_flat_row(tr, mark=True))
    point = _point_tree(tr)
    # Only a tree holding every source character of the row, in order, replaces the
    # flat text: loose text between the nested tables, a bare `|` included, keeps it flat.
    if point and point.points and _SPACE.sub("", point.raw()) == _SPACE.sub("", text):
        return _Block(flat, point, starts)
    # A row of a longer list table still knows where its nested items start.
    return _Item(flat, starts) if starts or _list_item(tr, _cells(tr)) else flat


def _uncaptured_chars(container: etree._Element) -> int:
    """Text no block element wraps, so a page with content elsewhere is not silently thin."""
    total = 0
    for el in container.iter():
        if not isinstance(el.tag, str) or el.tag in ("script", "style"):
            continue
        if el.tag not in _BLOCK_TAGS and not _inside_block(el, container):
            total += len("".join((el.text or "").split()))
        parent = el.getparent()
        if (
            parent is not None
            and parent.tag not in _BLOCK_TAGS
            and not _inside_block(parent, container)
        ):
            total += len("".join((el.tail or "").split()))
    return total


# Older Cellar pages run a heading into the text around it: `... loading. Article 2`,
# `Article 3 The Member States shall ...`, `TITLE I General provisions Article 1 ...`.
_RUN_IN = re.compile(r"(?<!\w)(?:Article|ARTICLE)[ \u00a0]+(\d+)([A-Za-z]{0,2})(?!\w)")
_BODY_START = re.compile(r"[A-Z]|\d{1,3}\.\s")
_SENTENCE_END = ".:;)'\"\u00b4\u2019\u201d"
_DIVISION = re.compile(r"^(?:(?:TITLE|SECTION|CHAPTER|PART)\s+[IVXLC\d]+\b|[IVXLC]+\.\s)")
# The OJ page's running head, `31. 12. 88No L 374/`, left in the text at a page break.
_RUNNING_HEAD = re.compile(r"\d{1,2}\.\s?\d{1,2}\.\s?\d{2}\s*No [LC] \d+/")
_SPLIT_NUMBER = re.compile(r"^\d{1,3}[A-Za-z]{0,2}$")
_RUN_IN_DONE_AT = re.compile(r"(?<=[.:;)])\s+(?=Done at\b)", re.IGNORECASE)


def _may_precede_heading(text: str, after_division: bool) -> bool:
    """A sentence end, or a division heading or its title; prose runs on."""
    text = _RUNNING_HEAD.sub("", text).strip()
    if _is_list_label(text):
        return False  # `2. Article 5 ...` is an item citing an article
    return not text or after_division or text[-1] in _SENTENCE_END or bool(_DIVISION.match(text))


def _join_split_headings(blocks: list[str]) -> list[str]:
    """`Article` and its number in two blocks, as some pages print them, make one heading."""
    out: list[str] = []
    for block in blocks:
        if out and out[-1] in ("Article", "ARTICLE") and _SPLIT_NUMBER.match(block):
            out[-1] = f"{out[-1]} {block}"
        else:
            out.append(block)
    return out


def _split_run_in(blocks: list[str]) -> list[str]:
    """Each run-in heading becomes its own block. Only the next article number in
    sequence qualifies, between a sentence end and a capital, so references stay prose.
    Skipping one number lets a missed heading surface as a gap, not swallow the rest."""
    blocks = _join_split_headings(blocks)
    out = blocks[:1]
    last = 0
    quiet: list[bool] = []  # filled once, on the first item whose own "Done at" comes first

    def signatory_after(index: int, inline: str) -> bool:
        """Whether the blocks after `index` are a signatory's lines: `For the Council` next."""
        if not quiet:
            quiet.extend(_quiet_from(blocks))
        following = blocks[index + 1] if index + 1 < len(blocks) else ""
        signatories = (inline or following).split(" | ")
        return quiet[index + 1] and all(_SIGNATORY.fullmatch(cell) for cell in signatories)

    for index, block in enumerate(blocks[1:], start=1):
        if _ANNEX.match(block) or _DONE_AT.match(out[-1]):
            out.extend(blocks[index:])  # nothing past the annex or the signature splits
            break
        strict = _ARTICLE.match(block)
        if strict and (strict.group(3) is None or _is_title(strict.group(3))):
            last = int(strict.group(1))
            out.append(block)
            continue
        starts = block.starts if isinstance(block, _Item) else frozenset()
        # `SECTION IV` alone, then `Its title Article 19 ...`: the title may run in.
        after_division = bool(_DIVISION.match(out[-1])) and len(out[-1].split()) <= 3
        start = 0
        for m in _RUN_IN.finditer(block):
            number = int(m.group(1))
            if number not in (last + 1, last + 2) and not (number == last and m.group(2)):
                continue
            if m.start() in starts:
                continue  # `(b) a record of: (i) Article 2 ...`: a nested item cites it
            before = block[start : m.start()].strip()
            after = block[m.end() :].lstrip()
            if not _may_precede_heading(before, after_division and start == 0):
                continue
            if after and not _BODY_START.match(after):
                continue
            before = _RUNNING_HEAD.sub("", before).strip()  # page furniture, not text
            if before:
                out.append(before)
            out.append(m.group(0))
            start, last = m.end(), number
        rest = block[start:].strip()
        signature = None
        if last:
            signature = _run_in_signature(
                block,
                rest,
                starts,
                lambda: _heading_ahead(blocks[index + 1 :], last),
                last,
                lambda inline: signatory_after(index, inline),
            )
        parts = list(signature) if signature else [rest]
        if start == 0 and len(parts) == 1:
            out.append(block)  # unsplit, so a point row keeps its tree
            continue
        if start == 0 and isinstance(block, _Block):
            head, tail = parts[0].strip(), parts[1].strip()
            point = _without_tail(block.point, tail)
            if head and point is not None:  # the signature ended the last sub-point's text
                out.extend([_Block(head, point, frozenset(block.starts)), tail])
                continue
        out.extend(p.strip() for p in parts if p.strip())
    return out


# A signature names a place and a date: `Done at Brussels, 4 February 2042`.
_SIGNATURE = re.compile(r"(?i:Done at) [A-Z][^,.;:]{0,40}, (?:on )?\d{1,2} [A-Z][a-z]+ \d{4}\.?")
_ANY_DONE_AT = re.compile(r"\bDone at\b", re.IGNORECASE)
# `c)`, `A)` or `c.` written for `(c)`.
_HALF_LABEL = re.compile(r"^(?:[A-Za-z]{1,2}|[ivxlIVXL]{1,5}|\d{1,3})[.)]$")
# `For the Council`, `For the European Parliament The President`: no clause, no full stop.
_SIGNATORY = re.compile(r"^For the [A-Z][\w .'\u2019-]{0,80}[^\W\d_]$")
# `(1) OJ L 1, 1.1.2042, p. 1.`, `(2) Position of ...`, and the page's `ELI:` and `ISSN` lines.
_FOOTNOTE = re.compile(
    r"^(?:\(\d{1,3}\)\s+[A-Z]|ELI: https?://\S+$|ISSN \d{4}-\d{3}[\dX](?: \([a-z]+ edition\))?$)"
)
# A signatory's lines may hold these lowercase words: `On behalf of the President`, `della`.
_ON_BEHALF = re.compile(r"^On behalf of the President\b(?:.*[^.])?$")
_SIGNATORY_WORDS = frozenset({"della", "delle", "dello", "degli"})
_OPENING = "\u2018\u201c\"'"


def _run_in_signature(
    block: str,
    rest: str,
    starts: frozenset[int],
    heading_later: Callable[[], bool],
    last: int,
    signatory_later: Callable[[str], bool],
) -> tuple[str, str] | None:
    """Where a signature run into `rest`, the end of `block`, splits it, if anywhere.

    A signature starts the conclusions only after the last article. The first run-in
    "Done at" is it unless it is a list item's own text, after a bare label or opening
    a nested item. Only then may the last one be the act's signature run into the
    act's last item: one shaped like a signature, after no label, with no nested item,
    article or other "Done at" after it, and a signatory's lines in the blocks that
    follow. A wrong split would move an item's text out of the body.
    """
    candidates = _RUN_IN_DONE_AT.finditer(rest)
    first = next(candidates, None)
    if first is None:
        return None
    end = len(block.rstrip())
    head, tail = rest[: first.start()], rest[first.end() :]
    if not (_is_list_label(head.strip()) or end - len(tail) in starts):
        if _heading_ahead([tail], last) or heading_later():
            return None
        return head, tail
    final = None
    for final in candidates:
        pass
    if final is None:
        return None
    head, tail = rest[: final.start()], rest[final.end() :]
    date_line, separator, name = tail.partition(" For the ")
    inline = (separator + name).lstrip()
    if not _SIGNATURE.fullmatch(date_line) or any(map(_is_prose_word, inline.split())):
        return None
    at = end - len(tail)
    if any(s >= at for s in starts) or _ends_in_item_label(head):
        return None
    if _RUN_IN.search(tail) or not signatory_later(inline):
        return None
    return head, tail


def _without_tail(point: _Point, tail: str) -> _Point | None:
    """The tree with `tail`, the end of its last line, cut off; None if `tail` runs past
    that line, so a cut that would cross sub-points leaves the row flat."""
    if point.points and not point.wrap:
        last = _without_tail(point.points[-1], tail)
        return None if last is None else replace(point, points=[*point.points[:-1], last])
    lines = point.wrap or point.lead
    if not lines or not lines[-1].endswith(tail):
        return None
    kept = lines[-1][: -len(tail)].rstrip()
    trimmed = [*lines[:-1], *([kept] if kept else [])]
    return replace(point, wrap=trimmed) if point.wrap else replace(point, lead=trimmed)


def _ends_in_item_label(head: str) -> bool:
    """Whether `head` ends in an item's label: a bracketed one such as `(c)` anywhere,
    or a bare one such as `c)` or `1.` opening the text or after `;` or `:`, with `or`
    or `and` between. `... by the EU.` and `... p. 1.` end sentences instead."""
    words = head.rsplit(maxsplit=3)
    if not words:
        return False
    label = words[-1]
    if label.removeprefix("\u2018").startswith("(") and _is_list_label(label):
        return True
    if not (_is_list_label(label) or _HALF_LABEL.match(label.removeprefix("\u2018"))):
        return False
    before = words[:-1]
    if before and before[-1] in ("or", "and"):
        before = before[:-1]
    return not before or before[-1][-1] in ";:"


def _is_prose_word(word: str) -> bool:
    word = word.lstrip(_OPENING)
    return len(word) > 3 and word[0].islower() and word not in _SIGNATORY_WORDS


def _quiet_from(blocks: list[str]) -> list[bool]:
    """For each index, whether the blocks from there to any annex are a signatory's
    lines or footnotes: no article, no "Done at", and, footnotes aside, no list item
    and no prose, a lowercase word of four letters or more. One extra entry, the end."""
    annex = next(
        (
            i
            for i, b in enumerate(blocks)
            if _ANNEX.match(b) or (b.startswith("ANNEX ") and b.isupper())
        ),
        len(blocks),
    )
    quiet = [True] * (len(blocks) + 1)
    for i in range(annex - 1, -1, -1):
        block = blocks[i]
        first = block.split(maxsplit=1)[:1]
        footnote = bool(_FOOTNOTE.match(block))
        prose = not _ON_BEHALF.match(block) and any(map(_is_prose_word, block.split()))
        loud = bool(_ANY_DONE_AT.search(block)) or (
            not footnote
            and (bool(first and _is_list_label(first[0])) or prose or bool(_RUN_IN.search(block)))
        )
        quiet[i] = quiet[i + 1] and not loud
    return quiet


def _heading_ahead(blocks: list[str], last: int) -> bool:
    """Whether the next article's number still appears before any annex."""
    for block in blocks:
        if _ANNEX.match(block):
            return False
        if any(int(m.group(1)) in (last + 1, last + 2) for m in _RUN_IN.finditer(block)):
            return True
    return False


def _segment(blocks: list[str], oj: dict[str, str]) -> _Act:
    if not blocks:
        raise EurlexHtmlError("no text blocks in the HTML")
    blocks = _split_run_in(blocks)
    act = _Act(title=blocks[0], oj=oj)
    i = 1
    # The OJ rendering repeats the title as the first body line.
    if i < len(blocks) and blocks[i] == act.title:
        i += 1
    # Preamble runs to the enacting formula; an act with none starts at Article 1.
    while i < len(blocks) and not _ARTICLE.match(blocks[i]) and not _ANNEX.match(blocks[i]):
        if _ENACTING.match(blocks[i]):
            act.formula = blocks[i]
            i += 1
            break
        act.preamble.append(blocks[i])
        i += 1
    current: list[str] | None = None
    section: str = "body"
    while i < len(blocks):
        block = blocks[i]
        i += 1
        if _DONE_AT.match(block) and not act.conclusions:
            section = "conclusions"
            act.conclusions.append(block)
            continue
        if _ANNEX.match(block):
            section = "annex"
            current = []
            act.annexes.append((block, current))
            continue
        if section == "conclusions":
            act.conclusions.append(block)
            continue
        m = _ARTICLE.match(block)
        if m and section == "body" and (m.group(3) is None or _is_title(m.group(3))):
            current = []
            act.articles.append((m.group(1) + m.group(2), m.group(3), current))
            continue
        if current is None:
            # Text between the formula and the first article: preamble, after the formula.
            act.postamble.append(block)
            continue
        current.append(block)
    if not act.articles:
        raise EurlexHtmlError("no `Article N` blocks: not an act, or not the OJ rendering")
    return act


_TITLE_WORDS = 10


def _is_title(text: str) -> bool:
    """Short, capitalised, unpunctuated: a heading such as "Scope", not a sentence."""
    return len(text.split()) <= _TITLE_WORDS and not text.rstrip().endswith((",", ";"))


def _date_in(text: str) -> str | None:
    for day, month, year in _LONG_DATE.findall(text):
        num = _MONTHS.get(month.lower())
        if num:
            return f"{year}-{num:02d}-{int(day):02d}"
    return None


def expression_date(act: _Act) -> str | None:
    """The act's own date from its title, else from the signature, else the OJ date."""
    return (
        _date_in(act.title)
        or next((d for d in (_date_in(b) for b in act.conclusions) if d), None)
        or act.oj.get("date")
    )


def _akn(parent: etree._Element, tag: str, **attrs: str) -> etree._Element:
    el = etree.SubElement(parent, f"{{{AKN_NS}}}{tag}")
    for k, v in attrs.items():
        if v is not None:
            el.set(k, v)
    return el


# A chapeau and its first item run together in one block: `... shall apply: 1. to ...`.
_INLINE_FIRST_ITEM = re.compile(r"^(.*?:)\s+(1\.\s+.*)$", re.DOTALL)
_POINT = re.compile(rf"^\(({_POINT_NUM})\)\s+(.*)$", re.DOTALL)


def _split_inline_first_item(blocks: list[str]) -> list[str]:
    out: list[str] = []
    for block in blocks:
        # A list item's `Choose: 1. Main` is its own text, not the paragraph's first item.
        first = block.split(maxsplit=1)[:1]
        m = None if first and _is_list_label(first[0]) else _INLINE_FIRST_ITEM.match(block)
        out.extend([m.group(1), m.group(2)] if m else [block])
    return out


def _point_leaf(letter: str, seen: dict[str, int]) -> str:
    seen[letter] = seen.get(letter, 0) + 1
    return f"point_{letter}" if seen[letter] == 1 else f"point_{letter}_dup{seen[letter]}"


def _emit_sub_points(point: etree._Element, eid: str, tree: _Point) -> None:
    """The lead-in as `intro`, each nested point a `point`, and text after them `wrapUp`."""
    if not tree.points:
        content = _akn(point, "content")
        for block in tree.lead or [""]:
            _akn(content, "p").text = block
        return
    if tree.lead:
        intro = _akn(point, "intro")
        for block in tree.lead:
            _akn(intro, "p").text = block
    seen: dict[str, int] = {}
    for sub in tree.points:
        leaf = _point_leaf(sub.num, seen)
        child = _akn(point, "point", eId=f"{eid}__{leaf}")
        _akn(child, "num").text = f"({sub.num})"
        _emit_sub_points(child, f"{eid}__{leaf}", sub)
    if tree.wrap:
        wrap_up = _akn(point, "wrapUp")
        for block in tree.wrap:
            _akn(wrap_up, "p").text = block


def _continuation(point: etree._Element) -> etree._Element:
    """Where text after a point goes: its `content`, or a `wrapUp` after its points."""
    if point[-1].tag in (f"{{{AKN_NS}}}content", f"{{{AKN_NS}}}wrapUp"):
        return point[-1]
    return _akn(point, "wrapUp")


def _fill_paragraph(para: etree._Element, eid: str, blocks: list[str]) -> None:
    """Prose into `content`; lettered points make it the `intro` and follow as `point`s."""
    holder: etree._Element | None = None
    point: etree._Element | None = None
    seen: dict[str, int] = {}
    for block in blocks:
        m = _POINT.match(block)
        if m:
            if holder is not None:
                holder.tag = f"{{{AKN_NS}}}intro"
            letter = m.group(1)
            leaf = _point_leaf(letter, seen)
            point = _akn(para, "point", eId=f"{eid}__{leaf}")
            _akn(point, "num").text = f"({letter})"
            if isinstance(block, _Block):
                _emit_sub_points(point, f"{eid}__{leaf}", block.point)
            else:
                _akn(_akn(point, "content"), "p").text = m.group(2)
        elif point is not None:
            _akn(_continuation(point), "p").text = block  # a continuation stays with its point
        else:
            if holder is None:
                holder = _akn(para, "content")
            _akn(holder, "p").text = block


def _emit_paragraphs(article: etree._Element, eid: str, blocks: list[str]) -> int:
    """Numbered blocks (`1. text`) become numbered paragraphs, any prose before the
    first of them the article's intro; an article with no numbering shares one."""
    blocks = _split_inline_first_item(blocks)
    matches = [_NUMBERED_PARA.match(b) for b in blocks]
    first = next((i for i, m in enumerate(matches) if m), None)
    if first is None:
        _fill_paragraph(_akn(article, "paragraph", eId=f"{eid}__para_1"), f"{eid}__para_1", blocks)
        return 0
    if first:
        intro = _akn(article, "intro")
        for block in blocks[:first]:
            _akn(intro, "p").text = block
    seen: dict[str, int] = {}
    groups: list[tuple[str, list[str]]] = []
    for block, m in zip(blocks[first:], matches[first:], strict=True):
        if m is not None:
            groups.append((m.group(1), [m.group(2)]))
        else:
            groups[-1][1].append(block)
    for num, body in groups:
        seen[num] = seen.get(num, 0) + 1
        # A repeated number keeps a unique eId, as a repeated article does.
        leaf = f"para_{num}" if seen[num] == 1 else f"para_{num}_dup{seen[num]}"
        para = _akn(article, "paragraph", eId=f"{eid}__{leaf}")
        _akn(para, "num").text = f"{num}."
        _fill_paragraph(para, f"{eid}__{leaf}", body)
    return sum(n - 1 for n in seen.values())


_PREAMBLE_KINDS = (
    ("having regard", "citations", "citation", "cit"),
    ("whereas", "recitals", "recital", "rec"),
)


def _preamble_kind(block: str) -> tuple[str, str, str] | None:
    lower = block.lower()
    return next((k[1:] for k in _PREAMBLE_KINDS if lower.startswith(k[0])), None)


def _emit_preamble(preamble: etree._Element, blocks: list[str]) -> None:
    """Blocks in source order; a run of citations or recitals shares one container."""
    container: etree._Element | None = None
    counts: dict[str, int] = {}
    for block in blocks:
        kind = _preamble_kind(block)
        if kind is None:
            _akn(preamble, "p").text = block
            container = None
            continue
        wrapper, leaf, abbr = kind
        if container is None or container.tag != f"{{{AKN_NS}}}{wrapper}":
            container = _akn(preamble, wrapper)
        counts[abbr] = counts.get(abbr, 0) + 1
        _akn(_akn(container, leaf, eId=f"{wrapper}__{abbr}_{counts[abbr]}"), "p").text = block


def build_body(
    act: _Act,
    root_act: etree._Element,
    *,
    frbr_work_uri: str = "/akn/eu/act/dir/0000/0",
    language: str = "eng",
    expression_date: str = "0000-01-01",
) -> None:
    """Preface, preamble, body, conclusions and annexes onto the `<act>`."""
    from codify.pipeline.formats.eu_directive import _attachment_meta

    preface = _akn(root_act, "preface")
    _akn(_akn(preface, "longTitle"), "p").text = act.title
    if act.preamble or act.formula or act.postamble:
        preamble = _akn(root_act, "preamble")
        _emit_preamble(preamble, act.preamble)
        if act.formula:
            _akn(_akn(preamble, "formula", name="enactingFormula"), "p").text = act.formula
        for block in act.postamble:
            _akn(preamble, "p").text = block
    body = _akn(root_act, "body")
    seen: dict[str, int] = {}
    duplicate_paragraphs = 0
    for shown, heading, blocks in act.articles:
        number = shown.lower()  # the eId lower-cases an inserted article's letter; num keeps it
        seen[number] = seen.get(number, 0) + 1
        # A repeated number keeps a unique eId; the count reaches the run as a finding.
        eid = f"art_{number}" if seen[number] == 1 else f"art_{number}_dup{seen[number]}"
        article = _akn(body, "article", eId=eid)
        _akn(article, "num").text = f"Article {shown}"
        if heading:
            _akn(article, "heading").text = heading
        duplicate_paragraphs += _emit_paragraphs(article, eid, blocks)
    act.duplicate_paragraphs = duplicate_paragraphs
    if act.conclusions:
        conclusions = _akn(root_act, "conclusions")
        for block in act.conclusions:
            _akn(conclusions, "p").text = block
    if act.annexes:
        attachments = _akn(root_act, "attachments")
        for index, (heading, blocks) in enumerate(act.annexes, start=1):
            attachment = _akn(attachments, "attachment", eId=f"att_{index}")
            _akn(attachment, "heading").text = heading
            doc = _akn(attachment, "doc", name="ANNEX")
            doc.append(
                _attachment_meta(
                    frbr_work_uri=frbr_work_uri,
                    language=language,
                    expression_date=expression_date,
                    eid=f"att_{index}",
                )
            )
            main = _akn(doc, "mainBody")
            for block in blocks:
                _akn(main, "p").text = block


def html_to_akn4eu(
    text: str,
    *,
    frbr_work_uri: str,
    language: str = "eng",
    provenance: dict[str, object] | None = None,
) -> str:
    """Deterministic EUR-Lex HTML → AKN4EU, the FORMEX converter's meta and shape."""
    # Local: eu_directive imports this module for its sniff.
    from codify.pipeline.formats.eu_directive import (
        FormexDateMissingError,
        _doctype_from_frbr,
        _stub_meta,
    )

    blocks, oj, walk = _blocks(text)
    act = _segment(blocks, oj)
    date = expression_date(act)
    if date is None:
        raise FormexDateMissingError("no date in the title, the signature or the OJ reference")
    root = etree.Element(f"{{{AKN_NS}}}akomaNtoso", nsmap={None: AKN_NS})
    root_act = etree.SubElement(
        root, f"{{{AKN_NS}}}act", contains="originalVersion", name=_doctype_from_frbr(frbr_work_uri)
    )
    meta = _stub_meta(frbr_work_uri=frbr_work_uri, language=language, expression_date=date)
    if oj:
        publication = _akn(
            meta,
            "publication",
            date=oj["date"],
            name="OJ",
            showAs=f"Official Journal {oj['number']}",
            number=oj["number"],
        )
        meta.insert(1, publication)
        # The lifecycle's publication event records the same date as the publication.
        for event in meta.iterfind(f".//{{{AKN_NS}}}eventRef[@eId='evt_publication']"):
            event.set("date", oj["date"])
    elif provenance is not None:
        provenance["publication_missing"] = True
    root_act.append(meta)
    build_body(act, root_act, frbr_work_uri=frbr_work_uri, language=language, expression_date=date)
    if provenance is not None:
        if walk["discarded_chars"]:
            provenance["body_discarded_text"] = walk["discarded_chars"]
        if walk["images"]:
            provenance["html_images"] = walk["images"]
        numbers = [n.lower() for n, _, _ in act.articles]
        provenance["html_source"] = {
            "articles": len(act.articles),
            "duplicate_articles": len(numbers) - len(set(numbers)),
            "duplicate_paragraphs": act.duplicate_paragraphs,
            "tables": walk["tables"],
            "images": walk["images"],
            "recitals": sum(1 for b in act.preamble if b.lower().startswith("whereas")),
            "annexes": len(act.annexes),
        }
    serialised: bytes = etree.tostring(root, xml_declaration=True, encoding="UTF-8")
    return serialised.decode("utf-8")


__all__ = ["EurlexHtmlError", "expression_date", "html_to_akn4eu", "is_eurlex_html"]
