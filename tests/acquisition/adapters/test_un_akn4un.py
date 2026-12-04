"""UN General Assembly resolutions in AKN4UN: reshape, file index, discovery and fetch."""

from __future__ import annotations

import json

import httpx
import pytest
from lxml import etree

import codify.acquisition.adapters  # noqa: F401  registers adapters
from codify.acquisition import DiscoveryQuery, DocumentRef, get_acquirer, registered_kinds
from codify.acquisition.adapters.un.akn4un import (
    UnGaResolutionsAcquirer,
    UnResolutionMissing,
    file_index,
    reshape,
    resolution_number,
)
from codify.akn._parser import parse_document
from codify.jurisdictions import SourceAdapter

AKN = "http://docs.oasis-open.org/legaldocml/ns/akn/3.0"
COMMIT = "c0ffee"


def _statement(work: str, preamble: list[str], operative: list[str]) -> str:
    containers = "".join(
        f'<container eId="container_{i}" name="pp"><p>{text}</p></container>'
        for i, text in enumerate(preamble, start=2)
    )
    paragraphs = "".join(
        f'<paragraph eId="para_{i}"><num>{i}.</num><content><p>{text}</p></content></paragraph>'
        for i, text in enumerate(operative, start=1)
    )
    return (
        '<statement name="resolution"><meta><identification source="#DGACM"><FRBRWork>'
        f'<FRBRthis value="{work}!main/"/><FRBRuri value="{work}"/>'
        '<FRBRdate date="2031-03-04" name="adoption"/><FRBRauthor href="#ga"/>'
        '<FRBRcountry value="un"/></FRBRWork><FRBRExpression>'
        f'<FRBRthis value="{work}eng@!main/"/><FRBRuri value="{work}eng@/"/>'
        '<FRBRdate date="2031-03-05" name="publication"/><FRBRauthor href="#ga"/>'
        '<FRBRlanguage language="eng"/></FRBRExpression><FRBRManifestation>'
        f'<FRBRthis value="{work}eng@/!main.xml"/><FRBRuri value="{work}eng@.xml"/>'
        '<FRBRdate date="2031-03-06" name="markup"/><FRBRauthor href="#DGACM"/>'
        "</FRBRManifestation></identification></meta>"
        '<preamble><formula eId="formula_1" name="enactingFormula">'
        "<p>The General Assembly,</p></formula>"
        f"{containers}</preamble><mainBody>{paragraphs}</mainBody></statement>"
    )


_W = "/akn/un/statement/deliberation/unga/2031-03-04/86-12/"
SINGLE = (
    f'<?xml version="1.0" encoding="UTF-8"?><akomaNtoso xmlns="{AKN}">'
    "<!--An unofficial copy for informational purposes only-->"
    + _statement(
        _W,
        ["Recalling its resolution on lighthouse keepers,", "Noting the storms of last winter,"],
        ["Decides to keep the lamps lit;", "Requests a report at its next session."],
    )
    + "</akomaNtoso>"
).encode()

_C = "/akn/un/statement/deliberation/unga/2031-03-04/86-40"
COLLECTION = (
    f'<?xml version="1.0" encoding="UTF-8"?><akomaNtoso xmlns="{AKN}">'
    '<documentCollection name="publication"><meta><identification source="#DGACM"><FRBRWork>'
    f'<FRBRthis value="{_C}A-B/!main/"/><FRBRuri value="{_C}A-B/"/>'
    '<FRBRdate date="2031-03-04" name="adoption"/><FRBRauthor href="#ga"/>'
    '<FRBRcountry value="un"/></FRBRWork></identification><references source="#DGACM">'
    '<TLCOrganization eId="ga" href="/ontology/organization/un/ga" showAs="General Assembly"/>'
    "</references></meta>"
    '<collectionBody><component eId="comp_def_0"><documentRef eId="compRef_0" href="#comp_0"'
    ' showAs="A"/></component><component eId="comp_def_1"><documentRef eId="compRef_1"'
    ' href="#comp_1" showAs="B"/></component></collectionBody></documentCollection>'
    '<components><component eId="comp_0">'
    + _statement(f"{_C}A/", ["Mindful of the harbours,"], ["Welcomes the new harbour charts."])
    + '</component><component eId="comp_1">'
    + _statement(f"{_C}B/", ["Aware of the tides,"], ["Approves the tide tables."])
    + "</component></components></akomaNtoso>"
).encode()


def _text(xml: bytes) -> str:
    return " ".join(etree.fromstring(xml).itertext())


def test_the_parser_reads_past_a_leading_comment() -> None:
    assert len(parse_document(SINGLE).body) == 2


def test_reshape_reads_preambular_paragraphs_as_recitals() -> None:
    xml = reshape(SINGLE)
    doc = parse_document(xml)
    assert [r.akn_eid for r in doc.recitals] == ["recitals__rec_1", "recitals__rec_2"]
    assert doc.recitals[1].text == "Noting the storms of last winter,"
    assert len(doc.body) == 2
    assert b"<!--" not in xml
    assert etree.fromstring(xml).find(f".//{{{AKN}}}preamble/{{{AKN}}}container") is None


def test_reshape_reads_links_to_un_documents_as_citations() -> None:
    linked = SINGLE.replace(
        b"Recalling its resolution on lighthouse keepers,",
        b'Recalling its resolution <a href="https://docs.un.org/en/A/RES/85/7">85/7</a> and '
        b'<a href="https://example.org/keepers">the keepers</a>,',
    )
    doc = parse_document(reshape(linked))
    refs = doc.recitals[0].references
    assert [(r.kind, r.target_uri) for r in refs] == [
        ("citation", "https://docs.un.org/en/A/RES/85/7")
    ]


def test_reshape_takes_the_named_part_of_a_publication() -> None:
    xml = reshape(COLLECTION, "B")
    root = etree.fromstring(xml)
    assert etree.QName(root[0]).localname == "statement"
    assert "tide tables" in _text(xml) and "harbour charts" not in _text(xml)
    assert len(parse_document(xml).recitals) == 1
    assert root.find(f".//{{{AKN}}}references/{{{AKN}}}TLCOrganization[@eId='ga']") is not None


def test_reshape_refuses_a_part_the_file_does_not_hold() -> None:
    with pytest.raises(UnResolutionMissing):
        reshape(COLLECTION, "C")
    lettered = SINGLE.replace(b"/86-12/", b"/86-12A/")
    with pytest.raises(UnResolutionMissing):
        reshape(lettered, "B")
    # A single part's own file may not name its letter.
    assert reshape(SINGLE, "B")


def test_file_index_reads_each_naming_scheme() -> None:
    index = file_index(
        [
            "86session/English/86_12_E.xml",
            "86session/French/A_RES_86_12-3100001F.xml",
            "86session/English/86_40A-B_E.xml",
            "86session/Russian/A_RES_86_41B_3100002R.xml",
            "86session/Spanish/A_RES_86_42 B-3100003S.xml",
            "Emergency sessions/ES-14/Arabic/A_RES_ES-14_3-A.xml",
            "Emergency sessions/ES-14/Chinese/A_RES_ES-14_4_C.xml",
            "86session/German/A_RES_86_12-3100004G.xml",
            "86session/English/A_RES_86_50AC-3100005E.xml",
            "86session/Spanish/A_RES_86_51-3100006S_reisue.xml",
            "86session/English/86_52_F.xml",
            "README.md",
        ]
    )
    assert index[("86", "12", "")] == {
        "eng": "86session/English/86_12_E.xml",
        "fra": "86session/French/A_RES_86_12-3100001F.xml",
    }
    assert ("86", "40", "A-B") in index
    assert ("86", "41", "B") in index
    assert ("86", "42", "B") in index
    assert index[("ES-14", "3", "")] == {
        "ara": "Emergency sessions/ES-14/Arabic/A_RES_ES-14_3-A.xml"
    }
    assert ("ES-14", "4", "") in index
    assert ("86", "50", "A-C") in index
    assert index[("86", "51", "")] == {"spa": "86session/Spanish/A_RES_86_51-3100006S_reisue.xml"}
    assert ("86", "52", "") not in index


def test_resolution_number() -> None:
    assert resolution_number("86", "12") == "86-12"
    assert resolution_number("ES-14", "3") == "es-14-3"
    assert resolution_number("86", "40", "B") == "86-40b"


_PATHS = [
    "86session/English/86_12_E.xml",
    "86session/French/86_12_F.xml",
    "86session/English/86_40A-B_E.xml",
    "86session/English/A_RES_86_43-3100007E.xml",
    "data_extract/86.json",
]
_RECORDS = [
    {
        "symbol": "A/RES/86/12",
        "title": "Lighthouse keepers",
        "adoption_date": "4 March 2031",
        "adoption_type": "adoptedWithoutVote",
    },
    {"symbol": "A/RES/86/12", "title": "Lighthouse keepers", "adoption_date": "4 March 2031"},
    {"symbol": "A/RES/86/40 A-B", "title": "Harbours and tides", "adoption_date": "4 March 2031"},
    {"symbol": "A/RES/86/41", "title": "No file", "adoption_date": "4 March 2031"},
    {"symbol": "A/RES/86/42", "title": "No date", "adoption_date": "0:00"},
    {"symbol": "A/RES/86/43", "title": "Dated", "adoption_date": "2031-03-05 00:00:00"},
]


def _handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if url.endswith("/repos/UNxml/GAresolutions/commits/HEAD"):
        return httpx.Response(200, json={"sha": COMMIT})
    if f"/git/trees/{COMMIT}" in url:
        tree = [{"path": p, "type": "blob"} for p in _PATHS]
        return httpx.Response(200, json={"tree": tree, "truncated": False})
    if url.endswith(f"/{COMMIT}/data_extract/86.json"):
        return httpx.Response(200, text="\n".join(json.dumps(r) for r in _RECORDS))
    if url.endswith(f"/{COMMIT}/86session/English/86_12_E.xml"):
        return httpx.Response(200, content=SINGLE)
    if url.endswith(f"/{COMMIT}/86session/French/86_12_F.xml"):
        return httpx.Response(200, content=SINGLE.replace(b"lighthouse", b"phare"))
    if url.endswith(f"/{COMMIT}/86session/English/86_40A-B_E.xml"):
        return httpx.Response(200, content=COLLECTION)
    return httpx.Response(404)


def _acquirer() -> UnGaResolutionsAcquirer:
    adapter = SourceAdapter(kind="un_akn4un", name="un-ga", rate_limit_per_minute=60)
    return UnGaResolutionsAcquirer(
        adapter, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    )


def test_kind_is_registered() -> None:
    assert "un_akn4un" in registered_kinds()
    assert type(get_acquirer("un", kind="un_akn4un")).__name__ == "UnGaResolutionsAcquirer"


async def _discover(query: DiscoveryQuery) -> list[DocumentRef]:
    return [ref async for ref in _acquirer().discover(query)]


async def test_discover_joins_records_to_files_once_per_part() -> None:
    refs = await _discover(DiscoveryQuery())
    assert [r.number for r in refs] == ["86-12", "86-40a", "86-40b", "86-43"]
    single = refs[0]
    assert single.year == 2031 and single.doctype == "resolution"
    assert single.languages == ["eng", "fra"]
    assert single.extra["symbol"] == "A/RES/86/12"
    assert single.extra["commit"] == COMMIT
    assert single.extra["adopted"] == "2031-03-04"
    assert single.extra["adoption"] == "adoptedWithoutVote"
    assert refs[2].extra["symbol"] == "A/RES/86/40 B"
    assert refs[2].extra["path_eng"] == "86session/English/86_40A-B_E.xml"


async def test_discover_honours_the_limit() -> None:
    assert len(await _discover(DiscoveryQuery(limit=2))) == 2


async def test_fetch_returns_the_reshaped_part_under_a_codify_work_uri() -> None:
    refs = await _discover(DiscoveryQuery())
    doc = await _acquirer().fetch(refs[2])
    assert doc.frbr_work_uri == "/akn/un/statement/resolution/2031/86-40b"
    assert doc.primary().media_type == "application/xml"
    assert "tide tables" in _text(doc.primary().content)
    assert doc.licence == "un_attribution"
    assert doc.official is not None and doc.official.work_id == "A/RES/86/40 B"
    assert doc.official.edition_id == "en"
    assert "commit" not in doc.upstream_metadata
    assert doc.source_url.startswith(f"https://github.com/UNxml/GAresolutions/blob/{COMMIT}/")


async def test_fetch_names_the_codify_work_inside_the_xml() -> None:
    refs = await _discover(DiscoveryQuery())
    doc = await _acquirer().fetch(refs[0])
    ident = parse_document(doc.primary().content)
    assert ident.frbr_work_uri.rstrip("/") == "/akn/un/statement/resolution/2031/86-12"
    assert ident.frbr_expression_uri.startswith("/akn/un/statement/resolution/2031/86-12/eng@")


async def test_fetch_carries_each_language_asked_for() -> None:
    refs = await _discover(DiscoveryQuery())
    doc = await _acquirer().fetch(refs[0].model_copy(update={"languages": ["eng", "fra"]}))
    assert [(b.role, b.language) for b in doc.bodies] == [
        ("primary", "eng"),
        ("translation", "fra"),
    ]
    assert [o.edition_id for o in doc.official_translations] == ["fr"]


async def test_discover_yields_nothing_for_another_class() -> None:
    assert await _discover(DiscoveryQuery(doctype="treaty")) == []


async def test_fetch_refuses_a_language_the_repository_lacks() -> None:
    refs = await _discover(DiscoveryQuery())
    with pytest.raises(UnResolutionMissing):
        await _acquirer().fetch(refs[0].model_copy(update={"languages": ["rus"]}))
