"""Additional UN AKN4UN XML corpora from github.com/UNxml.

Covers Security Council resolutions and presidential statements, ECOSOC resolutions,
Human Rights Council resolutions, General Assembly decisions, and UN Environment
Assembly resolutions. Each repository is read once as a tarball during discovery so
adoption dates, titles, and multi-part collections come straight from the AKN XML
without per-file HTTP round-trips.
"""

from __future__ import annotations

import io
import json
import re
import tarfile
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, ClassVar, Literal

import httpx
import structlog
from lxml import etree

from codify.acquisition.adapters.un.akn4un import (
    API,
    LANGUAGE_DIRS,
    UnGaResolutionsAcquirer,
    _adopted,
    _component_parts,
    _parts,
    collection_parts,
)
from codify.acquisition.base import (
    AcquiredDocument,
    BaseAcquirer,
    DiscoveryQuery,
    DocumentRef,
)
from codify.acquisition.politeness import UNBUFFERED, make_polite_client
from codify.akn._schema import AKN_NS, document_element, parse_xml
from codify.jurisdictions import SourceAdapter

logger = structlog.get_logger()

UnXmlCorpus = Literal[
    "sc_resolutions",
    "sc_prst",
    "ecosoc_resolutions",
    "hrc_resolutions",
    "ga_decisions",
    "unea_resolutions",
]

_TARBALL_MAX = 256 * 1024 * 1024
_XML_MAX = 32 * 1024 * 1024
_LANG_ORDER: tuple[str, ...] = ("eng", "fra", "spa", "ara", "zho", "rus")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")

# Per-corpus filename patterns.
_SC_RES_FILE = re.compile(r"(?:S_RES[_ -]|SC_)(?P<num>\d+)(?=\D|$)", re.IGNORECASE)
_SC_PRST_FILE = re.compile(r"S_PRST_(?P<year>\d{4})_(?P<num>\d+)(?=\D|$)", re.IGNORECASE)
_ECOSOC_FILE = re.compile(
    r"E_RES_(?P<session>\d{4})_(?P<num>\d+)(?:[ _-]*(?P<part>[A-Z])(?=[ _.-]|$))?",
    re.IGNORECASE,
)
_HRC_FILE = re.compile(r"A_HRC_RES_(?P<session>\d+)_(?P<num>\d+)(?=\D|$)", re.IGNORECASE)
_GA_DEC_FILE = re.compile(
    r"GA decision[_ ](?P<session>\d+)[_ ](?P<num>\d+)"
    r"(?:\s+(?P<p1>[A-Z])(?:\s+and\s+(?P<p2>[A-Z])|-(?P<p3>[A-Z]))?)?",
    re.IGNORECASE,
)
_UNEA_FILE = re.compile(r"UNEP_EA\.(?P<session>\d+)_Res\.(?P<num>\d+)(?=\D|$)", re.IGNORECASE)
_SC_RECORD_SYMBOL = re.compile(r"S/RES/(?P<num>\d+)\s*\((?P<year>\d{4})\)")


@dataclass(frozen=True)
class ParsedPath:
    """Identity extracted from a single XML path inside a UNxml repository."""

    key: str
    language: str
    parts: str = ""
    fallback_year: int | None = None


@dataclass(frozen=True)
class CorpusSpec:
    """Layout and URI rules for one UNxml corpus."""

    corpus: UnXmlCorpus
    repository: str
    doctype: str
    parse_path: Callable[[str], ParsedPath | None]
    symbol_for: Callable[[str, int, str], str]
    number_for: Callable[[str, str], str]
    uses_sc_records: bool = False


def _dir_language(segments: list[str]) -> str | None:
    return LANGUAGE_DIRS.get(segments[-2]) if len(segments) >= 2 else None


def _parse_sc_resolution(path: str) -> ParsedPath | None:
    if path.startswith(("PRST/", "Not adopted/")):
        return None
    segments = path.split("/")
    name = segments[-1]
    if name.upper().startswith("S_PRST_"):
        return None
    m = _SC_RES_FILE.match(name)
    if m is None:
        return None
    if segments[0] == "Pre-2020":
        language: str | None = "eng"
        year = int(segments[1]) if len(segments) >= 2 and segments[1].isdigit() else None
    else:
        language = _dir_language(segments)
        year = int(segments[0]) if segments[0].isdigit() else None
    if language is None:
        return None
    return ParsedPath(key=m["num"], language=language, fallback_year=year)


def _parse_sc_prst(path: str) -> ParsedPath | None:
    if path.startswith("Not adopted/"):
        return None
    segments = path.split("/")
    m = _SC_PRST_FILE.match(segments[-1])
    if m is None:
        return None
    language = _dir_language(segments) or ("eng" if segments[0] == "PRST" else None)
    if language is None:
        return None
    year = int(m["year"])
    return ParsedPath(key=f"{year}-{m['num']}", language=language, fallback_year=year)


def _parse_ecosoc(path: str) -> ParsedPath | None:
    segments = path.split("/")
    language = _dir_language(segments)
    m = _ECOSOC_FILE.match(segments[-1])
    if language is None or m is None:
        return None
    part = (m["part"] or "").upper()
    # Guard against a trailing language letter (A/C/E/F/R/S) immediately before `.xml`.
    if part and segments[-1].upper().endswith(f"_{part}.XML"):
        part = ""
    session = m["session"]
    return ParsedPath(
        key=f"{session}-{m['num']}",
        language=language,
        parts=part,
        fallback_year=int(session),
    )


def _parse_hrc(path: str) -> ParsedPath | None:
    segments = path.split("/")
    language = _dir_language(segments)
    m = _HRC_FILE.match(segments[-1])
    if language is None or m is None:
        return None
    return ParsedPath(key=f"{m['session']}-{m['num']}", language=language)


def _parse_ga_decision(path: str) -> ParsedPath | None:
    segments = path.split("/")
    language = _dir_language(segments)
    m = _GA_DEC_FILE.match(segments[-1])
    if language is None or m is None:
        return None
    p1 = (m["p1"] or "").upper()
    p2 = (m["p2"] or m["p3"] or "").upper()
    parts = f"{p1}-{p2}" if p1 and p2 else p1
    return ParsedPath(key=f"{m['session']}-{m['num']}", language=language, parts=parts)


def _parse_unea(path: str) -> ParsedPath | None:
    segments = path.split("/")
    language = _dir_language(segments)
    m = _UNEA_FILE.match(segments[-1])
    if language is None or m is None:
        return None
    return ParsedPath(key=f"{m['session']}-{m['num']}", language=language)


UN_XML_CORPORA: dict[UnXmlCorpus, CorpusSpec] = {
    "sc_resolutions": CorpusSpec(
        corpus="sc_resolutions",
        repository="UNxml/SCresolutions",
        doctype="resolution",
        parse_path=_parse_sc_resolution,
        symbol_for=lambda key, year, part: f"S/RES/{key} ({year})",
        number_for=lambda key, part: f"sc-{key}{part.lower()}",
        uses_sc_records=True,
    ),
    "sc_prst": CorpusSpec(
        corpus="sc_prst",
        repository="UNxml/SCresolutions",
        doctype="statement",
        parse_path=_parse_sc_prst,
        symbol_for=lambda key, year, part: f"S/PRST/{key.replace('-', '/')}",
        number_for=lambda key, part: f"sc-prst-{key}",
    ),
    "ecosoc_resolutions": CorpusSpec(
        corpus="ecosoc_resolutions",
        repository="UNxml/ECOSOCresolutions",
        doctype="resolution",
        parse_path=_parse_ecosoc,
        symbol_for=lambda key, year, part: (
            f"E/RES/{key.replace('-', '/')}" + (f" {part}" if part else "")
        ),
        number_for=lambda key, part: f"ecosoc-{key}{part.lower()}",
    ),
    "hrc_resolutions": CorpusSpec(
        corpus="hrc_resolutions",
        repository="UNxml/HRCresolutions",
        doctype="resolution",
        parse_path=_parse_hrc,
        symbol_for=lambda key, year, part: f"A/HRC/RES/{key.replace('-', '/')}",
        number_for=lambda key, part: f"hrc-{key}",
    ),
    "ga_decisions": CorpusSpec(
        corpus="ga_decisions",
        repository="UNxml/GAdecisions",
        doctype="decision",
        parse_path=_parse_ga_decision,
        symbol_for=lambda key, year, part: (
            f"A/DEC/{key.replace('-', '/')}" + (f" {part}" if part else "")
        ),
        number_for=lambda key, part: f"{key}{part.lower()}",
    ),
    "unea_resolutions": CorpusSpec(
        corpus="unea_resolutions",
        repository="UNxml/UNEAresolutions",
        doctype="resolution",
        parse_path=_parse_unea,
        symbol_for=lambda key, year, part: f"UNEP/EA.{key.split('-')[0]}/Res.{key.split('-')[1]}",
        number_for=lambda key, part: f"unea-{key}",
    ),
}


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def _xml_date(elem: etree._Element) -> str:
    node = elem.find(
        f".//{{{AKN_NS}}}meta/{{{AKN_NS}}}identification/{{{AKN_NS}}}FRBRWork/{{{AKN_NS}}}FRBRdate"
    )
    raw = (node.get("date") or "").strip() if node is not None else ""
    m = _ISO_DATE.match(raw)
    return m.group(0) if m else ""


def _xml_title(elem: etree._Element) -> str:
    node = elem.find(f".//{{{AKN_NS}}}preface//{{{AKN_NS}}}docTitle")
    if node is None:
        return ""
    return _clean_text("".join(node.itertext()))


def _xml_language(root: etree._Element) -> str:
    node = root.find(f".//{{{AKN_NS}}}FRBRExpression/{{{AKN_NS}}}FRBRlanguage")
    return (node.get("language") or "").strip().lower() if node is not None else ""


def _sc_records_from_tar(tf: tarfile.TarFile) -> dict[str, dict[str, Any]]:
    """Index `data_extract/*.json` Security Council records by resolution number."""
    out: dict[str, dict[str, Any]] = {}
    for member in tf.getmembers():
        if not member.isfile():
            continue
        rel = member.name.split("/", 1)[1] if "/" in member.name else member.name
        if not (rel.startswith("data_extract/") and rel.endswith(".json")):
            continue
        extracted = tf.extractfile(member)
        if extracted is None:
            continue
        text = extracted.read().decode("utf-8", errors="replace")
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, str):
                    obj = json.loads(obj)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            m = _SC_RECORD_SYMBOL.fullmatch(_clean_text(str(obj.get("symbol") or "")))
            if m is not None:
                out.setdefault(m["num"], obj)
    return out


class UnXmlCorpusAcquirer(BaseAcquirer):
    """Acquirer for one non-GA `github.com/UNxml` AKN4UN corpus."""

    JURISDICTION: ClassVar[str] = "un"
    DEFAULT_RATE: ClassVar[int] = 60
    _CONCURRENCY: ClassVar[int] = 2
    _client: httpx.AsyncClient

    def __init__(
        self,
        adapter: SourceAdapter,
        *,
        corpus: UnXmlCorpus,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(adapter, client=client)
        self._source_adapter = adapter
        self._spec = UN_XML_CORPORA[corpus]
        self._client = client or make_polite_client(adapter)

    async def _get(self, url: str) -> httpx.Response:
        resp = await self._client.get(url)
        resp.raise_for_status()
        return resp

    async def _bounded(self, url: str, limit: int) -> bytes:
        chunks: list[bytes] = []
        size = 0
        async with self._client.stream("GET", url, extensions={UNBUFFERED: True}) as resp:
            resp.raise_for_status()
            async for chunk in resp.aiter_bytes():
                size += len(chunk)
                if size > limit:
                    raise ValueError(f"{url} exceeds the size bound")
                chunks.append(chunk)
        return b"".join(chunks)

    async def discover(self, query: DiscoveryQuery) -> AsyncIterator[DocumentRef]:
        """Discover every valid AKN document in this corpus from one pinned tarball."""
        spec = self._spec
        if query.doctype not in (None, spec.doctype):
            return
        commit = (await self._get(f"{API}/repos/{spec.repository}/commits/HEAD")).json()["sha"]
        tarball = await self._bounded(
            f"{API}/repos/{spec.repository}/tarball/{commit}", _TARBALL_MAX
        )

        with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as tf:
            sc_records = _sc_records_from_tar(tf) if spec.uses_sc_records else {}
            # Group valid XML files by (key, parts) -> {language: (rel_path, raw_bytes)}.
            indexed: dict[tuple[str, str], dict[str, tuple[str, bytes]]] = {}
            fallback_years: dict[tuple[str, str], int] = {}
            skipped_xml = 0
            for member in tf.getmembers():
                if not member.isfile() or not member.name.endswith(".xml"):
                    continue
                if member.size <= 0 or member.size > _XML_MAX:
                    continue
                rel = member.name.split("/", 1)[1] if "/" in member.name else member.name
                parsed = spec.parse_path(rel)
                if parsed is None:
                    continue
                extracted = tf.extractfile(member)
                if extracted is None:
                    continue
                raw = extracted.read()
                try:
                    root = parse_xml(raw, huge_tree=True)
                except etree.XMLSyntaxError as exc:
                    skipped_xml += 1
                    logger.warning(
                        "un_xml_corpus_malformed_xml",
                        corpus=spec.corpus,
                        path=rel,
                        error=str(exc),
                    )
                    continue
                doc = document_element(root)
                if doc is None:
                    skipped_xml += 1
                    continue
                declared_lang = _xml_language(root)
                if declared_lang and declared_lang != parsed.language:
                    skipped_xml += 1
                    logger.warning(
                        "un_xml_corpus_language_mismatch",
                        corpus=spec.corpus,
                        path=rel,
                        folder_language=parsed.language,
                        xml_language=declared_lang,
                    )
                    continue
                effective_parts = (
                    collection_parts(raw)
                    if etree.QName(doc).localname == "documentCollection"
                    else parsed.parts
                )
                group_key = (parsed.key, effective_parts)
                bucket = indexed.setdefault(group_key, {})
                bucket.setdefault(parsed.language, (rel, raw))
                if parsed.fallback_year is not None:
                    fallback_years.setdefault(group_key, parsed.fallback_year)

        emitted = 0
        seen_works: set[tuple[int, str]] = set()
        for (key, filename_parts), lang_map in sorted(indexed.items()):
            langs = [lang for lang in _LANG_ORDER if lang in lang_map]
            if not langs:
                continue
            lead_lang = "eng" if "eng" in lang_map else langs[0]
            _, lead_bytes = lang_map[lead_lang]
            lead_root = parse_xml(lead_bytes, huge_tree=True)
            lead_doc = document_element(lead_root)
            if lead_doc is None:
                continue

            is_collection = etree.QName(lead_doc).localname == "documentCollection"
            parts_str = collection_parts(lead_bytes) if is_collection else filename_parts
            component_by_part = (
                {p: elem for elem, p in _component_parts(lead_root).items() if p}
                if is_collection
                else {}
            )
            outer_title = _xml_title(lead_doc)
            outer_date = _xml_date(lead_doc)
            record = sc_records.get(key, {})
            record_date = _adopted(_clean_text(str(record.get("adoption_date") or "")))

            for part in _parts(parts_str):
                part_elem = component_by_part.get(part) if part else None
                adopted = (
                    (_xml_date(part_elem) if part_elem is not None else "")
                    or record_date
                    or outer_date
                )
                year = int(adopted[:4]) if adopted else fallback_years.get((key, filename_parts), 0)
                if not year:
                    logger.warning(
                        "un_xml_corpus_missing_year",
                        corpus=spec.corpus,
                        key=key,
                        part=part,
                    )
                    continue
                if (query.year_from and year < query.year_from) or (
                    query.year_to and year > query.year_to
                ):
                    continue

                number = spec.number_for(key, part)
                if (year, number) in seen_works:
                    continue
                seen_works.add((year, number))

                symbol = spec.symbol_for(key, year, part)
                title = self._title_for(
                    spec=spec,
                    symbol=symbol,
                    key=key,
                    year=year,
                    record=record,
                    part_elem=part_elem,
                    outer_title=outer_title,
                )
                extra: dict[str, str] = {
                    "corpus": spec.corpus,
                    "repo": spec.repository,
                    "symbol": symbol,
                    "part": part,
                    "adopted": adopted,
                    "title": title,
                    "commit": commit,
                    **{f"path_{lang}": lang_map[lang][0] for lang in langs},
                }
                for src_key, dst_key in (
                    ("adoption_meeting", "meeting"),
                    ("adoption_type", "adoption"),
                    ("agenda_item_name", "agenda_item"),
                ):
                    val = _clean_text(str(record.get(src_key) or ""))
                    if val:
                        extra[dst_key] = val

                yield DocumentRef(
                    jurisdiction_code=self.JURISDICTION,
                    doctype=spec.doctype,
                    year=year,
                    number=number,
                    languages=langs,
                    extra=extra,
                )
                emitted += 1
                if query.limit and emitted >= query.limit:
                    return

        logger.info(
            "un_xml_corpus_discovered",
            corpus=spec.corpus,
            documents=emitted,
            skipped_xml=skipped_xml,
        )

    @staticmethod
    def _title_for(
        *,
        spec: CorpusSpec,
        symbol: str,
        key: str,
        year: int,
        record: dict[str, Any],
        part_elem: etree._Element | None,
        outer_title: str,
    ) -> str:
        if spec.corpus == "sc_resolutions":
            subject = _clean_text(str(record.get("agenda_item_name") or "")).rstrip(".")
            return f"Security Council resolution {key} ({year}): {subject}" if subject else symbol
        if spec.corpus == "sc_prst":
            return f"Statement by the President of the Security Council ({symbol})"
        xml_title = (_xml_title(part_elem) if part_elem is not None else "") or outer_title
        return xml_title or symbol

    async def fetch(self, ref: DocumentRef) -> AcquiredDocument:
        """Delegate to `UnGaResolutionsAcquirer.fetch`, which honours `ref.extra['repo']`
        and `ref.doctype`."""
        return await UnGaResolutionsAcquirer(self._source_adapter, client=self._client).fetch(ref)
