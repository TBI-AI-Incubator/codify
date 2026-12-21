"""The UK publisher’s Changes to Legislation Atom feed."""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from typing import Literal
from urllib.parse import urljoin

import httpx
from lxml import etree

from codify.acquisition.effects.types import FeedEffect, FeedResult, FeedTruncated, ProvisionTarget
from codify.akn._parser import temporal_group_starts
from codify.akn._schema import AKN_NS, parse_xml
from codify.frbr import UK_TYPE_TOKENS, parse_source_ref

BASE_HOST = "https://www.legislation.gov.uk"
_CHANGES = f"{BASE_HOST}/changes"
RESULTS_CAP = 5000
_FEED_PAGE = 200
_NS = {"ukm": "http://www.legislation.gov.uk/namespaces/metadata"}
# Same hardening as every other feed parser here: no entities, no network.
_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, recover=False)

AknCategory = Literal["textual", "meaning", "scope", "force", "efficacy"]

# Effect verbs to (AKN action, category), keyed on the leading verb phrase with
# provenance tails stripped first. Conservative on purpose: a verb absent here
# resolves to (None, None) and is flagged unmapped rather than guessed at.
_CROSSWALK: dict[str, tuple[str, AknCategory]] = {
    "inserted": ("insertion", "textual"),
    "added": ("insertion", "textual"),
    "omitted": ("repeal", "textual"),
    "repealed": ("repeal", "textual"),
    "revoked": ("repeal", "textual"),
    "substituted": ("substitution", "textual"),
    "renumbered": ("renumbering", "textual"),
    "modified": ("variation", "meaning"),
    "extended": ("extensionOfScope", "scope"),
    "applied": ("extensionOfScope", "scope"),
    "excluded": ("exceptionOfScope", "scope"),
    "restricted": ("exceptionOfScope", "scope"),
    "coming into force": ("entryIntoForce", "force"),
    "in force": ("entryIntoForce", "force"),
    "commencement order": ("entryIntoForce", "force"),
}

# Leading modifiers that don't change the effect verb ("words omitted" == omit,
# "entry inserted" == insert, "heading substituted" == substitute). They narrow
# it: the words go and the provision stays.
_QUANTIFIER = re.compile(
    r"^(?:word|words|sum|para|paras|comma|and comma|entry|entries|heading)\s+", re.I
)
_PARENS = re.compile(r"\([^)]*\)")
_PROVENANCE = re.compile(r"\s+(?:by|in earlier|for|of|conferred)\b.*$", re.I)
# "repealed in part", "applied in part (with modifications)": the same verb,
# reaching part of the provision.
_IN_PART = re.compile(r"\bin part\b")
_META_MARK = re.compile(r"earlier affecting|earlier amending provision", re.I)


def _verb(type_of_effect: str) -> tuple[str, bool]:
    """The verb the publisher's wording reduces to, and whether what was
    dropped to reach it narrowed the effect to part of the provision."""
    s = type_of_effect.strip().lower()
    # Read the effect clause before parentheses go, retaining "(in part)"
    # without mistaking a provenance reference to "in Part 2" for scope.
    narrowed = bool(_IN_PART.search(_PROVENANCE.sub("", s)))
    s = _PARENS.sub("", s)  # drop "(with modifications)", "(S.N.I.)"
    s = _PROVENANCE.sub("", s)  # drop "... by S.I. ...", "... for ss. 49, 50"
    s = _IN_PART.sub("", s)
    while _QUANTIFIER.match(s):
        s = _QUANTIFIER.sub("", s, count=1)
        narrowed = True
    return re.sub(r"\s+", " ", s).strip().rstrip("."), narrowed


def crosswalk(type_of_effect: str) -> tuple[str | None, AknCategory | None]:
    """Map a legislation.gov.uk effect type to (akn_action, akn_category).

    Returns (None, None) when no confident mapping exists; the caller keeps the
    raw string regardless.
    """
    s, _ = _verb(type_of_effect)
    if s in _CROSSWALK:
        return _CROSSWALK[s]
    if s == "substututed":  # tolerate a recurring editorial typo
        return _CROSSWALK["substituted"]
    return (None, None)


def narrows(type_of_effect: str) -> bool:
    """Whether the wording reaches its verb by dropping a quantifier or "in
    part". "words omitted" and "repealed in part" do and "repealed" does not;
    all three map to `repeal`, and only the last ends the provision.
    """
    return _verb(type_of_effect)[1]


# CSV legislation labels → legislation.gov.uk `/id/` document-type. "2018 c. 012"
# → ukpga; the statutory-instrument families carry a jurisdiction prefix:
# SI→uksi, WSI→wsi (Wales), SSI→ssi (Scotland), NISR→nisr (Northern Ireland).
_CHAPTER = re.compile(r"^(\d{4})\s+c\.\s*0*(\d+)(\s*\(N\.I\.\))?", re.I)
# An S.I. number with "(N.I.)" is a Northern Ireland Order in Council: nisi.
_SI_FAMILY = re.compile(r"^(\d{4})\s+(SI|WSI|SSI|NISR)\s*0*(\d+)(\s*\(N\.I\.\))?", re.I)
_SI_TYPE = {"si": "uksi", "wsi": "wsi", "ssi": "ssi", "nisr": "nisr"}


def _ni_primary_token(year: int) -> str:
    """A Northern Ireland chapter's series by era: the Parliament to 1972, the
    1974 Assembly's Measures, the Assembly from 1999."""
    if year <= 1972:
        return "apni"
    if year < 1999:
        return "mnia"
    return "nia"


def parse_leg_ref(raw: str) -> str | None:
    """Best-effort legislation.gov.uk `/id/` Work URI from a CSV legislation
    label. Returns None for classes we don't map (e.g. devolved Assembly Acts,
    whose CSV labels arrive as 'Unknown class: …')."""
    raw = raw.strip()
    m = _CHAPTER.match(raw)
    if m:
        token = _ni_primary_token(int(m.group(1))) if m.group(3) else "ukpga"
        return f"http://www.legislation.gov.uk/id/{token}/{m.group(1)}/{int(m.group(2))}"
    m = _SI_FAMILY.match(raw)
    if m:
        doctype = "nisi" if m.group(4) else _SI_TYPE[m.group(2).lower()]
        return f"http://www.legislation.gov.uk/id/{doctype}/{m.group(1)}/{int(m.group(3))}"
    return None


def _truthy(cell: str) -> bool:
    return cell.strip().lower() in {"y", "yes", "true", "1"}


def effects_csv_url(path: str, *, results: int = RESULTS_CAP) -> str:
    return f"{_CHANGES}/affected/{path}/data.csv?results-count={results}&sort=affected-provision"


def inforce_feed_url(path: str, page: int) -> str:
    return f"{_CHANGES}/affected/{path}/data.feed?results-count={_FEED_PAGE}&page={page}"


def _frbr_work(leg_id_url: str | None) -> str | None:
    """A legislation.gov.uk `/id/` work URI to ours, else None."""
    parsed = parse_source_ref(leg_id_url) if leg_id_url else None
    return parsed[0] if parsed else None


def _parse_date(raw: str) -> date | None:
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        return None


def parse_effects_csv(text: str, dates: dict[str, str]) -> FeedResult:
    """Rows to effects, dated from the sidecar. Nothing is dropped for being
    unmapped: the raw type survives on the record and the count says so."""
    result = FeedResult()
    skipped: dict[str, int] = {}
    for row in csv.DictReader(io.StringIO(text)):
        raw_type = row["Type of Effect"]
        action, category = crosswalk(raw_type)
        if action is None:
            skipped["unmapped_type"] = skipped.get("unmapped_type", 0) + 1
        pid = row["ID"].strip()
        result.effects.append(
            FeedEffect(
                publisher_id=pid,
                # Our FRBR, not the publisher's URL, so an effect's authority
                # joins `laws.frbr_work_uri`.
                affected_work=_frbr_work(parse_leg_ref(row["Affected Legislation"])),
                affected_provision=row["Affected Provision(s)"].strip(),
                affecting_work=_frbr_work(parse_leg_ref(row["Affecting Legislation"])),
                affecting_provision=row["Affecting Provision"].strip(),
                raw_type=raw_type.strip(),
                akn_action=action,
                akn_category=category,
                narrowed=narrows(raw_type),
                # The sidecar first: the export's own column is blank on every
                # row it serves, so the column is a fallback, not the source.
                # The export writes `key-<hex>`; the dates pass keys on the bare hex.
                in_force_date=_parse_date(
                    dates.get(pid.removeprefix("key-")) or row.get("IF Date", "")
                ),
                applied=_truthy(row.get("Amendment applied to Database", "")),
                is_meta=bool(_META_MARK.search(raw_type)),
            )
        )
        if result.effects[-1].in_force_date is None:
            skipped["undated"] = skipped.get("undated", 0) + 1
    result.skipped = skipped
    return result


def parse_inforce_feed(xml: bytes) -> tuple[dict[str, str], bool]:
    """`{publisher id: earliest in-force date}` from one page, and whether the
    page held any effects at all, which is how the paging ends."""
    root = etree.fromstring(xml, parser=_PARSER)
    found = root.findall(".//ukm:Effect", _NS)
    out: dict[str, str] = {}
    for effect in found:
        eid = (effect.get("EffectId") or "").removeprefix("key-")
        for in_force in effect.findall("ukm:InForceDates/ukm:InForce", _NS):
            when = in_force.get("Date")
            if eid and when and (eid not in out or when < out[eid]):
                out[eid] = when
    return out, bool(found)


def _target(effect: etree._Element, side: str) -> ProvisionTarget:
    label = str(effect.get(side, "")).strip()
    node = effect.find(f"ukm:{side}", _NS)
    refs: list[str | tuple[str, str]] = []
    attributes: list[dict[str, str]] = []
    incomplete = False
    if node is not None:
        for child in node:
            if child.tag == f"{{{_NS['ukm']}}}SectionRange":
                start = child.get("Start", "").strip()
                end = child.get("End", "").strip()
                refs.append((start, end))
                incomplete |= not start or not end
            elif child.tag == f"{{{_NS['ukm']}}}Section":
                ref = child.get("Ref", "").strip()
                refs.append(ref)
                incomplete |= not ref
            else:
                continue
            # A range can also carry a missing marker on a nested endpoint.
            attributes.extend(dict(part.attrib) for part in child.iter("*"))

    if not refs:
        whole = label.casefold() in {"act", "order", "regulations", "rules", "measure"}
        return ProvisionTarget("whole_work" if whole else "unspecified", label, ())
    # A missing child must never leave its parent as the exact target.
    if incomplete:
        return ProvisionTarget("unspecified", label, tuple(refs), tuple(attributes))
    missing = any(
        _truthy(value)
        for attrs in attributes
        for name, value in attrs.items()
        if name in {"Missing", "MissingStart", "MissingEnd", "StartMissing", "EndMissing"}
    )
    markers = tuple(attributes) if missing else ()
    for parent, child_ref in zip(refs, refs[1:], strict=False):
        start = child_ref if isinstance(child_ref, str) else child_ref[0]
        if not isinstance(parent, str) or not start.startswith(parent + "-"):
            return ProvisionTarget("list", label, tuple(refs), markers)
    if isinstance(refs[-1], tuple):
        return ProvisionTarget("range", label, tuple(refs), markers)
    return ProvisionTarget("unspecified" if missing else "single", label, tuple(refs), markers)


def _locator(target: ProvisionTarget) -> str:
    if target.eid:
        return f"#{target.eid}"
    if target.label:
        return f"{target.kind}: {target.label}"
    # An incomplete reference differs from an absent provision on the amending side.
    return target.kind if target.reference_attributes else ""


def _atom_effect(node: etree._Element) -> FeedEffect:
    raw_type = str(node.attrib["Type"])
    action, category = crosswalk(raw_type)
    target = _target(node, "AffectedProvisions")
    timings = node.findall("ukm:InForceDates/ukm:InForce", _NS)
    dates = [_parse_date(t.get("Date", "")) for t in timings]
    applied = node.get("Applied")
    return FeedEffect(
        publisher_id=node.attrib["EffectId"],
        affected_work=_frbr_work(node.get("AffectedURI")),
        affected_provision=_locator(target),
        affecting_work=_frbr_work(node.get("AffectingURI")),
        affecting_provision=_locator(_target(node, "AffectingProvisions")),
        raw_type=raw_type,
        akn_action=action,
        akn_category=category,
        in_force_date=min((d for d in dates if d is not None), default=None),
        applied=_truthy(applied) if applied is not None else None,
        is_meta=bool(_META_MARK.search(raw_type)),
        narrowed=narrows(raw_type),
        prospective=any(_truthy(t.get("Prospective", "")) for t in timings),
        affected_target=target,
        extent={
            key: node.attrib[key]
            for key in (
                "AffectedExtent",
                "AffectingEffectsExtent",
                "AffectingTerritorialApplication",
            )
            if key in node.attrib
        }
        or None,
        publisher_dates={
            **{
                key: value
                for key, value in node.attrib.items()
                if key == "Created" or key.endswith(("Date", "Modified"))
            },
            "InForce": [dict(entry.attrib) for entry in timings],
            **{
                kind: refs
                for kind in ("CommencementAuthority", "Savings")
                if (refs := _authority_references(node, kind))
            },
        },
    )


def _authority_references(node: etree._Element, kind: str) -> list[dict[str, str]]:
    """Keep each section or range as one record in publisher order.

    Attributes keep their names and labels use #text. Index nested sections
    from zero (Section[0].Ref, etc.) since a lone child can mark either end.
    """
    references: list[dict[str, str]] = []
    for ref in node.findall(f".//ukm:{kind}/*", _NS):
        if ref.tag not in (f"{{{_NS['ukm']}}}Section", f"{{{_NS['ukm']}}}SectionRange"):
            continue
        record = dict(ref.attrib)
        if label := (ref.text or "").strip():
            record["#text"] = label
        for index, section in enumerate(ref.findall("ukm:Section", _NS)):
            prefix = f"Section[{index}]."
            record.update({prefix + key: value for key, value in section.attrib.items()})
            if label := (section.text or "").strip():
                record[prefix + "#text"] = label
        references.append(record)
    return references


class UkEffectsAdapter:
    """legislation.gov.uk's Changes to Legislation, published as Atom."""

    jurisdiction_code = "gb"

    @staticmethod
    def publisher_path_for(work_uri: str) -> str | None:
        """`/akn/gb/act/ukpga/2018/12` to `ukpga/2018/12`, the feed's own key.

        The publisher token has to be one this publisher serves. A URI without
        one, `/akn/gb/act/2018/12`, would otherwise yield `act/2018/12` and be
        fetched as though it were a type token, which 404s at best and reads a
        different act's feed at worst.
        """
        parts = [p for p in work_uri.split("/") if p]
        if len(parts) < 6 or parts[0] != "akn":
            return None
        token, year, number = parts[-3:]
        if token.lower() not in UK_TYPE_TOKENS or not year.isdigit() or not number:
            return None
        return f"{token}/{year}/{number}"

    @staticmethod
    def held_target_eid(eid: str, held: set[str]) -> str | None:
        return eid if eid in held else None

    @staticmethod
    def target_eid(affected_provision: str) -> str | None:
        if re.fullmatch(r"#[\w.-]+", affected_provision):
            return affected_provision[1:]
        return provision_eid(affected_provision)

    async def fetch_many(self, publisher_paths: list[str]) -> dict[str, FeedResult]:
        """One act at a time: this publisher serves per act, so the batch is a
        loop and the politeness bucket paces it."""
        return {path: await self.fetch(path) for path in publisher_paths}

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def _get(self, url: str) -> bytes:
        response = await self._client.get(url)
        response.raise_for_status()
        return response.content

    async def fetch(self, publisher_path: str) -> FeedResult:
        result = FeedResult()
        seen: set[str] = set()
        page = 1
        total: int | None = None
        while True:
            xml = await self._get(inforce_feed_url(publisher_path, page))
            root = etree.fromstring(xml, parser=_PARSER)
            count = root.findtext("{http://a9.com/-/spec/opensearch/1.1/}totalResults")
            if count is not None:
                if total is not None and total != int(count):
                    raise FeedTruncated(f"{publisher_path}: total changed during pagination")
                total = int(count)
            nodes = root.findall(".//ukm:Effect", _NS)
            for node in nodes:
                effect = _atom_effect(node)
                if effect.publisher_id in seen:
                    raise FeedTruncated(f"{publisher_path}: repeated effect during pagination")
                seen.add(effect.publisher_id)
                result.effects.append(effect)
                if effect.akn_action is None:
                    result.skipped["unmapped_type"] = result.skipped.get("unmapped_type", 0) + 1
                if effect.in_force_date is None and not effect.prospective:
                    result.skipped["undated"] = result.skipped.get("undated", 0) + 1
            if len(seen) == total:
                return result
            if not nodes or (total is not None and len(seen) > total):
                if total is not None:
                    raise FeedTruncated(
                        f"{publisher_path}: expected {total} effects, got {len(seen)}"
                    )
                return result
            page += 1


# Provision refs as the feed writes them, to eIds ("s. 5(2)(a)" -> "section-5-2-a").
# Unit-level annotations collapse to the unit; ranges and lists do not parse and
# are counted rather than guessed at.
_SUBS = r"(?P<subs>(?:\(\w+\))*)"
_TAIL = r"(?:\s+(?:heading|cross-heading|table))?\.?\s*$"
_SEC = re.compile(rf"^s\.?\s*(?P<num>\d+[A-Z]*){_SUBS}{_TAIL}", re.I)
_SCH_PARA = re.compile(
    rf"^sch\.?\s*(?P<sch>\d+[A-Z]*)\s+para\.?\s*(?P<num>\d+[A-Z]*){_SUBS}{_TAIL}", re.I
)
_SCH = re.compile(rf"^sch\.?\s*(?P<sch>\d+[A-Z]*){_TAIL}", re.I)
# An act's basic unit is the section; a statutory instrument's is the regulation,
# the article or the rule, and its eIds are written from that word. Without all
# three, no provision effect on an instrument resolves to anything.
_UNITS = {"reg": "regulation", "art": "article", "rule": "rule", "r": "rule"}
_UNIT = re.compile(
    rf"^(?P<unit>reg|art|rule|r)(?:ulation|icle)?\.?\s*(?P<num>\d+[A-Z]*){_SUBS}{_TAIL}", re.I
)
_PAREN = re.compile(r"\((\w+)\)")


def _case(token: str) -> str:
    """The publisher's own eIds spell an inserted unit's letter in upper case
    (`section-1A`, `section-1-3A`) and a sub-paragraph's in lower (`-3-a`).
    Folding either way puts the target beside the eId rather than on it."""
    return token[:1] + token[1:].upper() if token[:1].isdigit() else token.lower()


def _chain(num: str, subs: str) -> str:
    return "-".join([_case(num), *(_case(m.group(1)) for m in _PAREN.finditer(subs))])


def provision_eid(raw: str) -> str | None:
    """One provision reference to its eId, or None when it names more than one."""
    s = raw.strip()
    if m := _SCH_PARA.match(s):
        return (
            f"schedule-{_case(m.group('sch'))}-paragraph-{_chain(m.group('num'), m.group('subs'))}"
        )
    if m := _SCH.match(s):
        return f"schedule-{_case(m.group('sch'))}"
    if m := _SEC.match(s):
        return f"section-{_chain(m.group('num'), m.group('subs'))}"
    if m := _UNIT.match(s):
        unit = _UNITS[m.group("unit").lower()]
        return f"{unit}-{_chain(m.group('num'), m.group('subs'))}"
    return None


async def version_dates(client: httpx.AsyncClient, work_uri: str) -> list[date]:
    """Dated versions linked from the UK publisher's contents metadata for one work."""
    path = UkEffectsAdapter.publisher_path_for(work_uri)
    if path is None or work_uri != f"/akn/gb/act/{path}":
        raise ValueError(f"not a UK work URI: {work_uri}")
    work_url = f"{BASE_HOST}/{path}"
    response = await client.get(f"{work_url}/contents/data.xml")
    if response.status_code == 300:
        raise ValueError(f"ambiguous UK citation {work_uri}: the publisher requires a session")
    response.raise_for_status()
    root = parse_xml(response.content)
    metadata = root.find("ukm:Metadata", _NS)
    token, year, number = path.split("/")
    final_url = str(response.url)
    alias = re.fullmatch(
        rf"{re.escape(BASE_HOST)}/{re.escape(token)}/[A-Za-z0-9]+/[0-9-]+/{re.escape(number)}"
        r"/contents/data\.xml",
        final_url,
    )
    if metadata is None:
        raise ValueError(f"publisher did not identify contents metadata for {work_uri}")
    if alias:
        primary = metadata.find("ukm:PrimaryMetadata", _NS)
        if (
            primary is None
            or (calendar := primary.find("ukm:Year", _NS)) is None
            or calendar.get("Value") != year
            or (chapter := primary.find("ukm:Number", _NS)) is None
            or chapter.get("Value") != number
        ):
            raise ValueError(f"publisher did not identify contents metadata for {work_uri}")
        work_url = final_url.removesuffix("/contents/data.xml")
    work_urls = (work_url, work_url.replace("https://", "http://", 1))
    if root.get("DocumentURI") not in work_urls:
        raise ValueError(f"publisher did not identify contents metadata for {work_uri}")
    dates: set[date] = set()
    for link in metadata.findall(
        "{http://www.w3.org/2005/Atom}link[@rel='http://purl.org/dc/terms/hasVersion']"
    ):
        href = urljoin(str(response.url), link.get("href") or "")
        linked_work, separator, edition = href.rpartition("/contents/")
        if (
            separator
            and linked_work in work_urls
            and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", edition)
        ):
            day = _parse_date(edition)
            if day is not None:
                dates.add(day)
    return sorted(dates)


@dataclass(frozen=True)
class VersionDateDifferences:
    publisher_only: list[date]
    derived_only: list[date]


def compare_version_dates(
    published: Iterable[date], content: bytes, effect_dates: Iterable[date | None]
) -> VersionDateDifferences:
    """Compare published dates with the dates implied by one work's text and effects."""
    meta = parse_xml(content).find(f"./{{{AKN_NS}}}*/{{{AKN_NS}}}meta")
    dates = {day for day in effect_dates if day is not None}
    if meta is not None:
        dates.update(temporal_group_starts(meta).values())
    listed = set(published)
    return VersionDateDifferences(sorted(listed - dates), sorted(dates - listed))
