"""UN General Assembly resolutions from the UN's AKN4UN repository on GitHub.

Discovery joins the per-language files, loose or in zip archives, to the `data_extract/`
records by symbol; the fetch reshapes a file to one resolution whose preambular paragraphs
are recitals and whose links to resolutions the records date name their Codify works.
"""

from __future__ import annotations

import copy
import io
import json
import lzma
import re
import zipfile
import zlib
from collections.abc import AsyncIterator, Collection, Mapping
from datetime import datetime
from typing import Any, ClassVar
from urllib.parse import quote, urlsplit

import httpx
import structlog
from lxml import etree

from codify.acquisition.base import (
    AcquiredDocument,
    BaseAcquirer,
    Body,
    DiscoveryQuery,
    DocumentRef,
)
from codify.acquisition.politeness import UNBUFFERED, make_polite_client
from codify.akn._schema import AKN_NS, document_element, parse_xml
from codify.frbr import build_frbr_expression_uri, build_frbr_work_uri
from codify.jurisdictions import SourceAdapter
from codify.pipeline.formats.akn_native import canonicalise_identification
from codify.provenance import OfficialRef, parse_official_url

logger = structlog.get_logger()

REPOSITORY = "UNxml/GAresolutions"
API = "https://api.github.com"
RAW = "https://raw.githubusercontent.com"
LANGUAGE_DIRS: dict[str, str] = {
    "English": "eng",
    "French": "fra",
    "Spanish": "spa",
    "Arabic": "ara",
    "Chinese": "zho",
    "Russian": "rus",
}
# docs.un.org takes the two-letter code.
UN_SITE_LANGUAGE: dict[str, str] = {
    "eng": "en",
    "fra": "fr",
    "spa": "es",
    "ara": "ar",
    "zho": "zh",
    "rus": "ru",
}
_SESSION = r"(?P<session>ES-\d+|S-\d+|\d+)"
_SYMBOL = re.compile(rf"A/RES/{_SESSION}/(?P<num>\d+)(?: (?P<parts>[A-Z](?:-[A-Z])?))?")
# `75_101A-B_E.xml`, `A_RES_78_80AB-2324937E.xml`, `A_RES_76_23-2118258F_reisue.xml`.
_FILE = re.compile(
    rf"(?:A_RES_)?{_SESSION}_(?P<num>\d+)[ _-]?(?P<parts>[A-Z](?:-?[A-Z])?)?"
    r"(?:[-_]\d{5,})?[-_]?(?P<letter>[A-Za-z])(?:[-_]re[a-z]*)?\.xml"
)
# A file named with no language letter, as `74_1.xml`, takes its folder's language.
_BARE_FILE = re.compile(rf"{_SESSION}_(?P<num>\d+)\.xml")
_LETTERS = {"E": "eng", "F": "fra", "S": "spa", "A": "ara", "C": "zho", "R": "rus"}
_MEMBER_MAX = 32 * 1024 * 1024
_ARCHIVE_MAX = 256 * 1024 * 1024
_ARCHIVE_CACHE_MAX = 512 * 1024 * 1024
# What a corrupt archive or archived file raises on reading.
_UNREADABLE = (
    zipfile.BadZipFile,
    zlib.error,
    lzma.LZMAError,
    EOFError,
    OSError,
    ValueError,
    RuntimeError,
    etree.XMLSyntaxError,
)
_UN_DOCUMENT_HOSTS = {"docs.un.org", "undocs.org", "documents.un.org"}
_PART_URI = re.compile(r"-\d+(?P<part>[A-Z])/?$")

Key = tuple[str, str, str]

# Per commit, shared by the fresh acquirer each fetch builds.
_ARCHIVES: dict[str, bytes] = {}
_WORKS: dict[str, dict[str, str]] = {}


def _remember_works(commit: str, works: dict[str, str]) -> None:
    _WORKS.clear()
    _WORKS[commit] = works


class UnResolutionMissing(LookupError):
    """The repository holds no file for this resolution in the language asked for."""


def _parts(parts: str | None) -> list[str]:
    """`"A-C"` → `["A", "B", "C"]`, `"B"` → `["B"]`, none → `[""]`."""
    if not parts:
        return [""]
    first, _, last = parts.partition("-")
    return [chr(c) for c in range(ord(first), ord(last or first) + 1)]


def resolution_number(session: str, num: str, part: str = "") -> str:
    """`("80", "4")` → `80-4`; `("ES-11", "6")` → `es-11-6`; a part letter joins the number."""
    return f"{session.lower()}-{num}{part.lower()}"


def _adopted(text: str) -> str:
    """`29 October 2025` or `2025-10-29 00:00:00` → `2025-10-29`; empty where it is neither."""
    for form in ("%d %B %Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text.strip(), form).date().isoformat()
        except ValueError:
            continue
    return ""


def file_index(paths: list[str]) -> dict[Key, dict[str, str]]:
    """Each resolution file by (session, number, parts), then by language."""
    out: dict[Key, dict[str, str]] = {}
    for path in paths:
        segments = path.split("/")
        language = LANGUAGE_DIRS.get(segments[-2]) if len(segments) >= 2 else None
        m = _FILE.fullmatch(segments[-1]) or _BARE_FILE.fullmatch(segments[-1])
        letter = m.groupdict().get("letter") if m else None
        # A file filed under one language but lettered for another is left out.
        if (
            language is None
            or m is None
            or (letter and _LETTERS.get(letter.upper()) != language)
        ):
            continue
        parts = m.groupdict().get("parts") or ""
        key = (
            m["session"],
            m["num"],
            f"{parts[0]}-{parts[1]}" if len(parts) == 2 else parts,
        )
        held = out.setdefault(key, {})
        # A loose file wins over an archived copy of the same edition.
        if ".zip/" not in path or language not in held:
            held[language] = path
    return out


def _readable(info: zipfile.ZipInfo) -> bool:
    """An unencrypted, stored or deflated, non-empty XML file at a relative path, within the
    size bound."""
    name = info.filename
    unsafe = name.startswith("/") or "\\" in name or ".." in name.split("/")
    encrypted = bool(info.flag_bits & 0x1)
    return (
        not unsafe
        and not encrypted
        and info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
        and name.endswith(".xml")
        and 0 < info.file_size <= _MEMBER_MAX
    )


def archive_members(archive: bytes) -> list[str]:
    """The XML files a zip archive holds that `archive_member` will read."""
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        infos = zf.infolist()
    skipped = [
        i.filename for i in infos if i.filename.endswith(".xml") and not _readable(i)
    ]
    if skipped:
        logger.warning(
            "un_ga_archive_members_skipped", count=len(skipped), members=skipped[:20]
        )
    return [info.filename for info in infos if _readable(info)]


def archive_member(archive: bytes, name: str) -> bytes:
    """One file `archive_members` lists."""
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        info = next(
            (i for i in zf.infolist() if i.filename == name and _readable(i)), None
        )
        if info is None:
            raise UnResolutionMissing(f"the archive holds no readable {name}")
        # Small reads inflate no further than the declared size; a longer stream fails its CRC.
        with zf.open(info) as f:
            return b"".join(iter(lambda: f.read(64 * 1024), b""))


def _parted(text: str) -> dict[str, str]:
    """`"A/RES/74/92 A-B,..."` → `{"A/RES/74/92": "A-B", ...}`."""
    out: dict[str, str] = {}
    for item in filter(None, text.split(",")):
        m = _SYMBOL.fullmatch(item)
        if m is not None and m["parts"]:
            out[f"A/RES/{m['session']}/{m['num']}"] = m["parts"]
    return out


def resolution_works(
    records: list[dict[str, Any]],
    parted: Mapping[str, str] | None = None,
    unheld: Collection[str] = (),
) -> dict[str, str]:
    """The Codify work URI of each resolution symbol the records date, part by part, as
    discovery emits them: `parted` names parts it read elsewhere, `unheld` records it skips."""
    out: dict[str, str] = {}
    for record in records:
        symbol = str(record.get("symbol") or "").strip()
        m = _SYMBOL.fullmatch(symbol)
        adopted = _adopted(str(record.get("adoption_date") or ""))
        if m is None or not adopted or symbol in unheld:
            continue
        base = f"A/RES/{m['session']}/{m['num']}"
        for part in _parts(m["parts"] or (parted or {}).get(base)):
            out.setdefault(
                base + (f" {part}" if part else ""),
                build_frbr_work_uri(
                    UnGaResolutionsAcquirer.JURISDICTION,
                    "resolution",
                    adopted[:4],
                    resolution_number(m["session"], m["num"], part),
                ),
            )
    return out


def _record_extra(record: dict[str, Any]) -> dict[str, str]:
    """The record's details that travel with the ref, as strings."""
    fields = {
        "title": record.get("title"),
        "meeting": record.get("adoption_meeting"),
        "originating_document": record.get("originating_document"),
        "agenda_item": record.get("agenda_item_name"),
        "committee": record.get("committee"),
        "adoption": record.get("adoption_type"),
        "voting": record.get("voting_type"),
        "in_favour": record.get("MS_in_favour_count"),
        "against": record.get("MS_against_count"),
        "abstaining": record.get("MS_abstaining_count"),
    }
    return {k: str(v).strip() for k, v in fields.items() if v not in (None, "")}


def reshape(
    content: bytes, part: str = "", works: Mapping[str, str] | None = None
) -> bytes:
    """One resolution as Codify reads it: the named part of a multi-part publication,
    the preambular paragraphs as recitals, and links to the resolutions `works` names
    pointing at their Codify works."""
    root = parse_xml(content, huge_tree=True)
    for node in [c for c in root if not isinstance(c.tag, str)]:
        root.remove(node)
    doc = document_element(root)
    if doc is None:
        raise ValueError("akomaNtoso has no document")
    if etree.QName(doc).localname == "documentCollection":
        doc = _component(root, part)
        root = etree.Element(root.tag, nsmap=root.nsmap)
        root.append(doc)
    elif part and _part_of(doc) not in ("", part):
        raise UnResolutionMissing(f"the file holds part {_part_of(doc)}, not {part}")
    preamble = doc.find(f"{{{AKN_NS}}}preamble")
    if preamble is not None:
        _recitals(preamble)
    _citations(doc, works or {})
    return bytes(etree.tostring(root, xml_declaration=True, encoding="UTF-8"))


def collection_parts(content: bytes) -> str:
    """`"A-B"` for a publication of parts A to B; empty for a single resolution."""
    root = parse_xml(content, huge_tree=True)
    doc = document_element(root)
    if doc is None or etree.QName(doc).localname != "documentCollection":
        return ""
    letters = sorted(filter(None, _component_parts(root).values()))
    return f"{letters[0]}-{letters[-1]}" if letters else ""


def _component_parts(root: etree._Element) -> dict[etree._Element, str]:
    """Each component's part letter: its own URI's, else the collection's label for it."""
    collection = document_element(root)
    labels = {
        ref.get("href", "").lstrip("#"): label
        for ref in (
            collection.iter(f"{{{AKN_NS}}}documentRef")
            if collection is not None
            else ()
        )
        if re.fullmatch("[A-Z]", label := (ref.get("showAs", "").split() or [""])[-1])
    }
    return {
        d: _part_of(d) or labels.get(component.get("eId", ""), "")
        for component in root.iterfind(f"{{{AKN_NS}}}components/{{{AKN_NS}}}component")
        for d in component
        if isinstance(d.tag, str)
    }


def _part_of(doc: etree._Element) -> str:
    """The part letter the document's own work URI names, if any."""
    uri = doc.find(
        f"{{{AKN_NS}}}meta/{{{AKN_NS}}}identification/{{{AKN_NS}}}FRBRWork/{{{AKN_NS}}}FRBRuri"
    )
    m = _PART_URI.search(uri.get("value", "") if uri is not None else "")
    return m["part"] if m else ""


def _with_shared_references(
    doc: etree._Element, collection: etree._Element | None
) -> etree._Element:
    """The part with the publication's TLC definitions it lacks, which its metadata cites."""
    shared = (
        collection.find(f"{{{AKN_NS}}}meta/{{{AKN_NS}}}references")
        if collection is not None
        else None
    )
    meta = doc.find(f"{{{AKN_NS}}}meta")
    if shared is None or meta is None:
        return doc
    own = meta.find(f"{{{AKN_NS}}}references")
    if own is None:
        own = etree.SubElement(
            meta, f"{{{AKN_NS}}}references", source=shared.get("source", "")
        )
    held = {e.get("eId") for e in own}
    for tlc in shared:
        if isinstance(tlc.tag, str) and tlc.get("eId") not in held:
            own.append(copy.deepcopy(tlc))
    return doc


def _component(root: etree._Element, part: str) -> etree._Element:
    found = next((d for d, p in _component_parts(root).items() if p == part), None)
    if found is None:
        raise UnResolutionMissing(
            f"the publication holds no part {part or '(none named)'}"
        )
    return _with_shared_references(copy.deepcopy(found), document_element(root))


def _citations(doc: etree._Element, works: Mapping[str, str]) -> None:
    """Links to UN official documents become `<ref>`s, which Codify reads as citations; a
    link to a resolution `works` names points at its Codify work instead."""
    for link in doc.iter(f"{{{AKN_NS}}}a"):
        href = link.get("href", "")
        if urlsplit(href).hostname in _UN_DOCUMENT_HOSTS:
            link.tag = f"{{{AKN_NS}}}ref"
            cited = parse_official_url(href)
            work = works.get(cited.work_id or "") if cited is not None else None
            if work:
                link.set("href", work)


def _recitals(preamble: etree._Element) -> None:
    """AKN4UN gives each preambular paragraph a `<container>`; Codify cites `<recital>`s."""
    containers = [
        c
        for c in preamble
        if isinstance(c.tag, str) and c.tag == f"{{{AKN_NS}}}container"
    ]
    if not containers:
        return
    recitals = etree.Element(f"{{{AKN_NS}}}recitals", eId="recitals")
    containers[0].addprevious(recitals)
    for n, container in enumerate(containers, start=1):
        recital = etree.SubElement(
            recitals, f"{{{AKN_NS}}}recital", eId=f"recitals__rec_{n}"
        )
        recital.extend(list(container))
        preamble.remove(container)


def identified(content: bytes, work: str, language: str) -> bytes:
    """The document's own work and expression URIs rewritten to Codify's."""
    root = parse_xml(content, huge_tree=True)
    dated = root.find(
        f"./*/{{{AKN_NS}}}meta//{{{AKN_NS}}}FRBRExpression/{{{AKN_NS}}}FRBRdate"
    )
    expression_date = (dated.get("date") or "").strip() if dated is not None else ""
    expression = build_frbr_expression_uri(work, language, expression_date or None)
    return canonicalise_identification(
        content.decode("utf-8"), work, expression
    ).encode("utf-8")


class UnGaResolutionsAcquirer(BaseAcquirer):
    JURISDICTION: ClassVar[str] = "un"
    DEFAULT_RATE: ClassVar[int] = 60
    _CONCURRENCY: ClassVar[int] = 2
    _client: httpx.AsyncClient

    def __init__(
        self, adapter: SourceAdapter, *, client: httpx.AsyncClient | None = None
    ) -> None:
        super().__init__(adapter, client=client)
        self._client = client or make_polite_client(adapter)

    async def _get(self, url: str) -> httpx.Response:
        resp = await self._client.get(url)
        resp.raise_for_status()
        return resp

    async def _tree(self) -> tuple[str, list[str]]:
        commit = (await self._get(f"{API}/repos/{REPOSITORY}/commits/HEAD")).json()[
            "sha"
        ]
        tree = (
            await self._get(f"{API}/repos/{REPOSITORY}/git/trees/{commit}?recursive=1")
        ).json()
        if tree.get("truncated"):
            raise ValueError("the repository listing came back truncated")
        return commit, [e["path"] for e in tree["tree"] if e.get("type") == "blob"]

    async def _records(self, commit: str, paths: list[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for path in paths:
            text = (await self._get(self._raw(commit, path))).text
            out.extend(json.loads(line) for line in text.splitlines() if line.strip())
        return out

    async def _works(self, commit: str, extra: dict[str, str]) -> dict[str, str]:
        """The link map discovery built for this commit, rebuilt from what the ref names."""
        if commit not in _WORKS:
            if not extra.get("records"):
                return {}
            records = await self._records(commit, extra["records"].split(","))
            unheld = set(extra.get("unheld", "").split(","))
            parted = _parted(extra.get("parted", ""))
            _remember_works(commit, resolution_works(records, parted, unheld))
        return _WORKS[commit]

    async def _archive(self, commit: str, path: str) -> bytes:
        key = f"{commit}/{path}"
        if key not in _ARCHIVES:
            if not any(k.startswith(f"{commit}/") for k in _ARCHIVES):
                _ARCHIVES.clear()
            data = await self._bounded(self._raw(commit, path), _ARCHIVE_MAX)
            while (
                _ARCHIVES
                and sum(map(len, _ARCHIVES.values())) + len(data) > _ARCHIVE_CACHE_MAX
            ):
                del _ARCHIVES[next(iter(_ARCHIVES))]
            _ARCHIVES[key] = data
        return _ARCHIVES[key]

    async def _bounded(self, url: str, limit: int) -> bytes:
        chunks: list[bytes] = []
        size = 0
        async with self._client.stream(
            "GET", url, extensions={UNBUFFERED: True}
        ) as resp:
            resp.raise_for_status()
            async for chunk in resp.aiter_bytes():
                size += len(chunk)
                if size > limit:
                    raise ValueError(f"{url} exceeds the size bound")
                chunks.append(chunk)
        return b"".join(chunks)

    async def _archived_parts(
        self, commit: str, paths: list[str]
    ) -> tuple[str, set[str]]:
        """The parts the first readable file names, and the files that would not read."""
        unreadable: set[str] = set()
        for path in paths:
            try:
                return collection_parts(await self._file(commit, path)), unreadable
            except (*_UNREADABLE, UnResolutionMissing) as exc:
                logger.warning(
                    "un_ga_archived_file_unreadable", path=path, error=str(exc)
                )
                unreadable.add(path)
        return "", unreadable

    async def _file(
        self, commit: str, path: str, *, repository: str = REPOSITORY
    ) -> bytes:
        """A file's bytes; `<archive>.zip/<member>` names a file inside a zip archive."""
        archive, zipped, member = path.partition(".zip/")
        if not zipped:
            return (
                await self._get(self._raw(commit, path, repository=repository))
            ).content
        return archive_member(await self._archive(commit, f"{archive}.zip"), member)

    def _raw(self, commit: str, path: str, *, repository: str = REPOSITORY) -> str:
        return f"{RAW}/{repository}/{commit}/{quote(path)}"

    async def discover(self, query: DiscoveryQuery) -> AsyncIterator[DocumentRef]:
        """Every resolution the repository holds a file for, one ref per part, pinned to
        the commit read. A record with no file, or a file with no record, is skipped."""
        if query.doctype not in (None, "resolution"):
            return
        commit, paths = await self._tree()
        listed = [p for p in paths if not p.endswith(".zip")]
        for archive in (p for p in paths if p.endswith(".zip")):
            try:
                members = archive_members(await self._archive(commit, archive))
            except _UNREADABLE as exc:
                logger.warning("un_ga_archive_unreadable", path=archive, error=str(exc))
                continue
            listed.extend(f"{archive}/{name}" for name in members)
        files = file_index(listed)
        ranged = {(s, n): p for s, n, p in files if "-" in p}
        record_paths = sorted(
            p for p in paths if p.startswith("data_extract/") and p.endswith(".json")
        )
        records = await self._records(commit, record_paths)
        emitted = unmatched = 0
        seen: set[str] = set()
        held: list[
            tuple[dict[str, Any], re.Match[str], str, dict[str, str] | None, str]
        ] = []
        parted: list[str] = []
        unheld: list[str] = []
        for record in records:
            m = _SYMBOL.fullmatch(str(record.get("symbol") or "").strip())
            adopted = _adopted(str(record.get("adoption_date") or ""))
            if m is None or not adopted:
                unmatched += 1
                continue
            session, num = m["session"], m["num"]
            if record["symbol"] in seen:
                continue
            seen.add(record["symbol"])
            # A multi-part publication's file may omit its parts; a single part's may not.
            found = files.get((session, num, m["parts"] or "")) or (
                files.get((session, num, "")) if "-" in (m["parts"] or "-") else None
            )
            parts = m["parts"] or ""
            if not parts and (session, num) in ranged:
                # A record may omit the parts its file's name carries.
                parts = ranged[(session, num)]
                found = {**(found or {}), **files[(session, num, parts)]}
            archived = [p for p in (found or {}).values() if ".zip/" in p]
            if found and not parts and archived:
                # Or the parts an archived file, already in hand, holds.
                parts, unreadable = await self._archived_parts(commit, archived)
                found = {
                    lang: p for lang, p in found.items() if p not in unreadable
                } or None
            if parts and not m["parts"]:
                parted.append(f"A/RES/{session}/{num} {parts}")
            if not found:
                unheld.append(str(record["symbol"]).strip())
            held.append((record, m, adopted, found, parts))
        _remember_works(
            commit, resolution_works(records, _parted(",".join(parted)), unheld)
        )
        for record, m, adopted, found, parts in held:
            session, num = m["session"], m["num"]
            year = int(adopted[:4])
            if (query.year_from and year < query.year_from) or (
                query.year_to and year > query.year_to
            ):
                continue
            for part in _parts(parts):
                if not found:
                    unmatched += 1
                    continue
                symbol = f"A/RES/{session}/{num}" + (f" {part}" if part else "")
                yield DocumentRef(
                    jurisdiction_code=self.JURISDICTION,
                    doctype="resolution",
                    year=year,
                    number=resolution_number(session, num, part),
                    languages=[
                        lang for lang in LANGUAGE_DIRS.values() if lang in found
                    ],
                    extra={
                        **_record_extra(record),
                        "symbol": symbol,
                        "part": part,
                        "adopted": adopted,
                        "commit": commit,
                        "records": ",".join(record_paths),
                        "parted": ",".join(parted),
                        "unheld": ",".join(unheld),
                        **{f"path_{lang}": path for lang, path in found.items()},
                    },
                )
                emitted += 1
                if query.limit and emitted >= query.limit:
                    return
        logger.info("un_ga_discovered", resolutions=emitted, unmatched=unmatched)

    async def fetch(self, ref: DocumentRef) -> AcquiredDocument:
        """The languages the ref asks for that the repository holds, the first primary and
        the rest translations, each naming the Codify work in its own identification. Asked
        for none, English, or where there is no English the first language held."""
        held = [
            lang for lang in LANGUAGE_DIRS.values() if ref.extra.get(f"path_{lang}")
        ]
        asked = ref.languages or (["eng"] if "eng" in held else held[:1])
        wanted = [lang for lang in asked if lang in held]
        commit = ref.extra.get("commit")
        symbol = ref.extra.get("symbol", ref.number)
        repository = ref.extra.get("repo") or REPOSITORY
        doctype = ref.doctype or "resolution"
        if not commit or not wanted:
            raise UnResolutionMissing(
                f"{symbol} in {', '.join(asked) or 'any language'}"
            )
        work = build_frbr_work_uri(self.JURISDICTION, doctype, ref.year, ref.number)
        works = await self._works(commit, ref.extra)
        bodies: list[Body] = []
        editions: list[OfficialRef] = []
        for language in wanted:
            source = await self._file(
                commit, ref.extra[f"path_{language}"], repository=repository
            )
            content = identified(
                reshape(source, ref.extra.get("part", ""), works), work, language
            )
            bodies.append(
                Body(
                    media_type="application/xml",
                    content=content,
                    role="primary" if not bodies else "translation",
                    language=language,
                )
            )
            editions.append(
                OfficialRef(
                    publisher="un-documents",
                    work_id=symbol,
                    edition_id=UN_SITE_LANGUAGE.get(language),
                    edition_date=ref.extra.get("adopted") or None,
                )
            )
        # An archive member's source is its archive.
        primary_path = "".join(
            ref.extra[f"path_{wanted[0]}"].partition(".zip/")[:2]
        ).rstrip("/")
        meta = {
            k: v
            for k, v in ref.extra.items()
            if k not in ("commit", "records", "parted", "unheld", "repo")
            and not k.startswith("path_")
        }
        return AcquiredDocument(
            ref=ref,
            frbr_work_uri=work,
            bodies=bodies,
            source_url=f"https://github.com/{repository}/blob/{commit}/{quote(primary_path)}",
            licence="un_attribution",
            upstream_metadata=meta,
            official=editions[0],
            official_translations=editions[1:],
        )
