"""Read the multilateral treaties deposited with the UN Secretary-General.

`treaties.un.org` lists each chapter of the collection at
`/Pages/Treaties.aspx?id={chapter}&subid=A`, with `mtdsg_no=IV-4`-style ids in its links.
A small status XML per treaty under `/doc/Publication/MTDSG/` gives the title, the place
and date of conclusion and the entry into force; the treaty's `ViewDetails` page links the
certified text PDF, which holds every authentic language in one file. The primary body is
the English pages cut from it.
"""

from __future__ import annotations

import asyncio
import io
import re
import shutil
import subprocess
import tempfile
from collections.abc import AsyncIterator
from typing import ClassVar
from urllib.parse import urljoin, urlsplit

import httpx
import structlog
from lxml import etree
from pypdf import PageObject, PdfReader, PdfWriter
from pypdf.generic import RectangleObject

from codify.acquisition.adapters.un.english_pages import (
    AmbiguousEnglishBlocks,
    EnglishBlockError,
    EnglishBlockNotFound,
    MixedLanguagePages,
    classify,
    english_pages,
)
from codify.acquisition.base import (
    AcquiredDocument,
    BaseAcquirer,
    Body,
    DiscoveryQuery,
    DocumentRef,
)
from codify.acquisition.politeness import make_polite_client
from codify.frbr import build_frbr_work_uri
from codify.jurisdictions import SourceAdapter
from codify.provenance import OfficialRef

logger = structlog.get_logger()

CHAPTERS = range(1, 30)
# Chapters I to XI sit in Volume I of the status publication, the rest in Volume II.
LAST_VOLUME_I_CHAPTER = 11
_ID = re.compile(r"mtdsg_no=([IVXL]+-[0-9A-Za-z-]+)", re.IGNORECASE)
# The certified text is the anchor whose id ends hypCTC; not every one is under /doc/Treaties.
_PDF = re.compile(r"""hypCTC["'][^>]*href=["']([^"']+\.pdf)["']""", re.IGNORECASE)
_YEAR = re.compile(r"\b(1[6-9]\d\d|20\d\d)\b")
_ROMAN = {"I": 1, "V": 5, "X": 10, "L": 50}
_FIELDS = {
    "title": ("titlesect", "subtitlesect"),
    "conclusion": ("conclusion",),
    "entry_into_force": ("eif",),
    "registration": ("registration",),
    "treaty_text": ("treatytext",),
}


_MAX_REDIRECTS = 5
# No Russian or Arabic: their models read dot-leader tables as their own script.
_SCAN_LANGUAGES = ("eng", "fra", "spa", "chi_sim")
_SCAN_DPI = 150
_SCAN_TIMEOUT = 120


class UnTreatyMissing(KeyError):
    """The site holds no status record or certified text for that treaty."""


def roman_to_int(numeral: str) -> int:
    total = 0
    values = [_ROMAN[c] for c in numeral.upper()]
    for i, v in enumerate(values):
        total += -v if i + 1 < len(values) and v < values[i + 1] else v
    return total


def chapter_ids(html: str) -> list[str]:
    """Treaty ids linked from a chapter list, in page order without repeats."""
    seen: dict[str, None] = {}
    for found in _ID.findall(html):
        seen.setdefault(_canonical(found), None)
    return list(seen)


def _canonical(mtdsg: str) -> str:
    head, *rest = mtdsg.split("-")
    return "-".join([head.upper(), *(p.lower() for p in rest)])


def _local(tag: object) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def parse_status(xml: bytes) -> dict[str, str]:
    """Title, conclusion, entry into force, registration and text citation from a status XML."""
    parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)
    root = etree.fromstring(xml, parser)
    out: dict[str, str] = {}
    if root is None:
        return out
    # Participant tables and declarations follow; the treaty's own fields sit in ExternalData.
    scope = next((el for el in root.iter() if _local(el.tag) == "externaldata"), None)
    if scope is None:
        return out
    for el in scope:
        for field, names in _FIELDS.items():
            if _local(el.tag) not in names or field in out:
                continue
            body = next((c for c in el if _local(c.tag) in ("labeltext", "text")), el)
            text = " ".join("".join(body.itertext()).split())
            if field == "title":
                # The status page marks some titles with a footnote asterisk.
                text = text.rstrip("* ")
            if text:
                out[field] = text
    return out


def conclusion_parts(conclusion: str) -> tuple[str, int]:
    """`"New York, 16 December 1966"` → place and year (year 0 when none is stated)."""
    years = _YEAR.findall(conclusion)
    place = re.split(r",?\s*\d{1,2}\s+[A-Za-z]+\s+\d{4}", conclusion, maxsplit=1)[0].strip(" ,;")
    return place, int(years[-1]) if years else 0


def pdf_link(html: str) -> str | None:
    match = _PDF.search(html)
    return match.group(1) if match else None


_TWO_COL_SPLITS = (0.48, 0.50, 0.46, 0.52)


def cut_english(pdf: bytes, title: str = "") -> tuple[bytes, dict[str, int]]:
    """The English pages of a multi-language certified copy as a new PDF, with page counts.

    `title` picks the instrument when the copy holds several.
    """
    reader = PdfReader(io.BytesIO(pdf))
    pages = reader.pages
    texts = [p.extract_text() or "" for p in pages]
    scanned: dict[int, str] = {}
    crop: tuple[str, float] | None = None
    try:
        kept = english_pages(texts, title=title)
    except EnglishBlockNotFound as missing:
        unread = [i for i, text in enumerate(texts) if not text.strip()]
        binary = _tesseract() if unread else None
        if binary is None:
            raise
        try:
            scanned = _read_scans(binary, pdf, unread)
        except Exception as error:
            logger.warning("un_treaty_tesseract_failed", error=str(error)[:300])
            raise missing from error
        kept = english_pages([scanned.get(i, text) for i, text in enumerate(texts)], title=title)
    except (MixedLanguagePages, AmbiguousEnglishBlocks):
        if not any(classify(t) == "mixed" for t in texts):
            raise
        two_col = _cut_two_column(list(pages), title=title)
        if two_col is None:
            raise
        kept, side, frac = two_col
        crop = (side, frac)
    writer = PdfWriter()
    blank = 0
    for i in kept:
        page = writer.add_page(pages[i])
        if crop is not None:
            _crop_half(page, side=crop[0], frac=crop[1])
        blank += not texts[i].strip()
    buf = io.BytesIO()
    writer.write(buf)
    stats = {
        "total_pages": len(pages),
        "english_first_page": kept[0] + 1,
        "english_last_page": kept[-1] + 1,
        "english_pages": len(kept),
        "english_pages_without_text": blank,
        "pages_read_by_tesseract": len(scanned),
        "two_column_cropped": 1 if crop is not None else 0,
    }
    return buf.getvalue(), stats


def _cut_two_column(pages: list[PageObject], *, title: str) -> tuple[list[int], str, float] | None:
    """Split side-by-side bilingual pages at the centre gutter when one half is English
    and the opposite half is another language across the kept pages."""
    page_tokens: list[list[tuple[float, str]]] = []
    for page in pages:
        box = page.mediabox
        x0, width = float(box.left), float(box.width)
        if width <= 0:
            page_tokens.append([])
            continue
        tokens: list[tuple[float, str]] = []

        def _visit(
            text: str,
            _cm: list[float],
            tm: list[float],
            _font_dict: object,
            _font_size: float,
            _tokens: list[tuple[float, str]] = tokens,
            _x0: float = x0,
            _width: float = width,
        ) -> None:
            if text.strip():
                _tokens.append(((float(tm[4]) - _x0) / _width, text))

        page.extract_text(visitor_text=_visit)
        page_tokens.append(tokens)

    for frac in _TWO_COL_SPLITS:
        left = [" ".join(t for x, t in toks if x < frac) for toks in page_tokens]
        right = [" ".join(t for x, t in toks if x >= frac) for toks in page_tokens]
        for side, col, opposite in (("L", left, right), ("R", right, left)):
            try:
                kept = english_pages(col, title=title)
            except EnglishBlockError:
                continue
            if len(kept) < 2:
                continue
            other_non_en = sum(classify(opposite[i]) == "other" for i in kept)
            if other_non_en >= max(1, len(kept) // 3):
                crop_frac = frac
                if side == "R":
                    starts = [
                        min(x for x, _ in page_tokens[i] if x >= frac)
                        for i in kept
                        if any(x >= frac for x, _ in page_tokens[i])
                    ]
                    if starts:
                        crop_frac = max(0.43, min(frac, min(starts) - 0.03))
                return kept, side, crop_frac
    return None


def _crop_half(page: PageObject, *, side: str, frac: float) -> None:
    """Restrict a page's visible boxes to its left or right column."""
    box = page.mediabox
    x0, y0, x1, y1 = float(box.left), float(box.bottom), float(box.right), float(box.top)
    split_x = x0 + (x1 - x0) * frac
    rect = RectangleObject((x0, y0, split_x, y1) if side == "L" else (split_x, y0, x1, y1))
    page.mediabox = rect
    page.cropbox = rect


def _tesseract() -> str | None:
    """The Tesseract binary, if it has every language in `_SCAN_LANGUAGES`."""
    binary = shutil.which("tesseract")
    if binary is None:
        return None
    try:
        listed = subprocess.run(  # noqa: S603, fixed arguments
            [binary, "--list-langs"], capture_output=True, text=True, timeout=_SCAN_TIMEOUT
        ).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return None
    return binary if set(_SCAN_LANGUAGES) <= set(listed) else None


def _read_scans(binary: str, pdf: bytes, pages: list[int]) -> dict[int, str]:
    """Tesseract's text of each zero-based page, used only to tell the page's language."""
    from pdf2image import convert_from_path

    read = {}
    with tempfile.NamedTemporaryFile(suffix=".pdf") as file:
        file.write(pdf)
        file.flush()
        for i in pages:
            image = convert_from_path(
                file.name, dpi=_SCAN_DPI, first_page=i + 1, last_page=i + 1, grayscale=True
            )[0]
            png = io.BytesIO()
            image.save(png, format="PNG")
            read[i] = subprocess.run(  # noqa: S603, fixed arguments
                [binary, "stdin", "stdout", "-l", "+".join(_SCAN_LANGUAGES)],
                input=png.getvalue(),
                capture_output=True,
                check=True,
                timeout=_SCAN_TIMEOUT,
            ).stdout.decode()
    return read


class UnTreatyAcquirer(BaseAcquirer):
    JURISDICTION: ClassVar[str] = "un"
    DEFAULT_BASE_URL: ClassVar[str] = "https://treaties.un.org"
    DEFAULT_RATE: ClassVar[int] = 30
    _CONCURRENCY: ClassVar[int] = 1
    _client: httpx.AsyncClient

    def __init__(self, adapter: SourceAdapter, *, client: httpx.AsyncClient | None = None) -> None:
        super().__init__(adapter, client=client)
        self._client = client or make_polite_client(adapter, profile=self.politeness)

    async def _get(self, url: str) -> httpx.Response:
        """GET `url`, refusing it or any redirect that leaves the collection's https host:
        a link read from a page is not the page's say on where the official text lives."""
        host = urlsplit(self._base).hostname
        for _ in range(_MAX_REDIRECTS + 1):
            target = urlsplit(url)
            if target.scheme != "https" or target.hostname != host:
                raise UnTreatyMissing(f"{url} is off the UN Treaty Collection's https host")
            resp = await self._client.get(url, follow_redirects=False)
            if not resp.is_redirect:
                resp.raise_for_status()
                return resp
            url = str(resp.url.join(resp.headers.get("location", "")))
        raise UnTreatyMissing(f"{url}: too many redirects")

    def _status_urls(self, mtdsg: str) -> list[str]:
        numeral = mtdsg.split("-")[0].upper()
        first = "I" if roman_to_int(numeral) <= LAST_VOLUME_I_CHAPTER else "II"
        volumes = [first, "II" if first == "I" else "I"]
        return [
            f"{self._base}/doc/Publication/MTDSG/Volume%20{v}/Chapter%20{numeral}/{mtdsg}.en.xml"
            for v in volumes
        ]

    async def status(self, mtdsg: str) -> dict[str, str]:
        """The treaty's status record, trying the other volume when the first has none.

        A volume without the treaty answers 200 with a placeholder page, so a record
        with neither title nor conclusion counts as absent.
        """
        for url in self._status_urls(mtdsg):
            try:
                fields = parse_status((await self._get(url)).content)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
                continue
            if "title" in fields or "conclusion" in fields:
                return fields
        raise UnTreatyMissing(mtdsg)

    async def ids(self) -> list[str]:
        """Every treaty id the 29 chapter lists name, in list order, without status reads."""
        seen: dict[str, None] = {}
        for chapter in CHAPTERS:
            page = await self._get(
                f"{self._base}/Pages/Treaties.aspx?id={chapter}&subid=A&clang=_en"
            )
            seen.update(dict.fromkeys(chapter_ids(page.text)))
        return list(seen)

    async def discover(self, query: DiscoveryQuery) -> AsyncIterator[DocumentRef]:
        """Every treaty id in the 29 chapter lists, each with its status record; `limit` caps it.

        A treaty without a status record is yielded with year 0 and no title, so the
        gap shows in the listing rather than vanishing from it.
        """
        if query.doctype not in (None, "treaty"):
            return
        emitted = 0
        seen: set[str] = set()
        for chapter in CHAPTERS:
            page = await self._get(
                f"{self._base}/Pages/Treaties.aspx?id={chapter}&subid=A&clang=_en"
            )
            for mtdsg in chapter_ids(page.text):
                if mtdsg in seen:
                    continue
                seen.add(mtdsg)
                try:
                    fields = await self.status(mtdsg)
                except UnTreatyMissing:
                    fields = {}
                place, year = conclusion_parts(fields.get("conclusion", ""))
                if (query.year_from and year < query.year_from) or (
                    query.year_to and year > query.year_to
                ):
                    continue
                yield DocumentRef(
                    jurisdiction_code=self.JURISDICTION,
                    doctype="treaty",
                    year=year,
                    number=mtdsg.lower(),
                    languages=["eng"],
                    extra={
                        "mtdsg_no": mtdsg,
                        "chapter": str(roman_to_int(mtdsg.split("-")[0])),
                        "place": place,
                        **fields,
                    },
                )
                emitted += 1
                if query.limit and emitted >= query.limit:
                    return

    def _details_url(self, mtdsg: str, chapter: str) -> str:
        return (
            f"{self._base}/Pages/ViewDetails.aspx?src=TREATY&mtdsg_no={mtdsg}"
            f"&chapter={chapter}&clang=_en"
        )

    async def fetch(self, ref: DocumentRef) -> AcquiredDocument:
        mtdsg = ref.extra.get("mtdsg_no") or _canonical(ref.number)
        chapter = ref.extra.get("chapter") or str(roman_to_int(mtdsg.split("-")[0]))
        fields = {k: ref.extra[k] for k in _FIELDS if k in ref.extra} or await self.status(mtdsg)
        place, year = conclusion_parts(fields.get("conclusion", ""))
        year = year or ref.year
        details = self._details_url(mtdsg, chapter)
        href = pdf_link((await self._get(details)).text)
        if href is None:
            raise UnTreatyMissing(f"{mtdsg} links no certified text")
        pdf = (await self._get(urljoin(details, href))).content
        english, stats = await asyncio.to_thread(cut_english, pdf, fields.get("title", ""))
        number = mtdsg.lower()
        return AcquiredDocument(
            ref=ref.model_copy(update={"year": year, "number": number, "doctype": "treaty"}),
            source_url=details,
            bodies=[Body(content=english, media_type="application/pdf", language="eng")],
            frbr_work_uri=build_frbr_work_uri(self.JURISDICTION, "treaty", year, number),
            licence="un_attribution",
            # Certified copies are scans whose text layer is too unreliable to structure from.
            ocr_required=True,
            upstream_metadata={"mtdsg_no": mtdsg, "place": place, **fields, **stats},
            official=OfficialRef(
                publisher="un-treaty-collection",
                work_id=mtdsg,
                edition_id="en",
                edition_date=None,
            ),
        )


__all__ = [
    "UnTreatyAcquirer",
    "UnTreatyMissing",
    "chapter_ids",
    "conclusion_parts",
    "cut_english",
    "parse_status",
    "pdf_link",
    "roman_to_int",
]
