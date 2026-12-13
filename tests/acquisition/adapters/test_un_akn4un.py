"""UN General Assembly resolutions in AKN4UN: reshape, file index, discovery and fetch."""

from __future__ import annotations

import io
import json
import tracemalloc
import zipfile
from collections.abc import Callable
from urllib.parse import quote

import httpx
import pytest
from lxml import etree

import codify.acquisition.adapters  # noqa: F401  registers adapters
from codify.acquisition import DiscoveryQuery, DocumentRef, get_acquirer, registered_kinds
from codify.acquisition.adapters.un import akn4un
from codify.acquisition.adapters.un.akn4un import (
    UnGaResolutionsAcquirer,
    UnResolutionMissing,
    archive_member,
    archive_members,
    collection_parts,
    file_index,
    reshape,
    resolution_number,
    resolution_works,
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


@pytest.fixture(autouse=True)
def _fresh_caches() -> None:
    akn4un._ARCHIVES.clear()
    akn4un._WORKS.clear()


def _acquirer(
    handler: Callable[[httpx.Request], httpx.Response] = _handler,
) -> UnGaResolutionsAcquirer:
    adapter = SourceAdapter(kind="un_akn4un", name="un-ga", rate_limit_per_minute=60)
    return UnGaResolutionsAcquirer(
        adapter, client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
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


def test_file_index_takes_the_language_from_the_folder_where_the_name_has_none() -> None:
    archive = "86session/GA resolutions_86session_English.zip"
    index = file_index(
        [
            f"{archive}/English/86_12.xml",
            "86session/French/86_13_f.xml",
            "86session/English/86_14.xml",
            "86session/Notes/86_15.xml",
        ]
    )
    assert index[("86", "12", "")] == {"eng": f"{archive}/English/86_12.xml"}
    assert index[("86", "13", "")] == {"fra": "86session/French/86_13_f.xml"}
    assert ("86", "14", "") in index
    assert ("86", "15", "") not in index


def _zip(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buffer.getvalue()


def test_archive_members_lists_only_safe_non_empty_xml() -> None:
    archive = _zip(
        {
            "English/86_12.xml": SINGLE,
            "../86_13.xml": SINGLE,
            "/86_14.xml": SINGLE,
            "English\\86_15.xml": SINGLE,
            "Russian/86_12_R.xml": b"",
            "English/notes.txt": b"x",
        }
    )
    assert archive_members(archive) == ["English/86_12.xml"]
    assert archive_member(archive, "English/86_12.xml") == SINGLE
    with pytest.raises(UnResolutionMissing):
        archive_member(archive, "../86_13.xml")


def test_archive_member_holds_the_size_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    archive = _zip({"English/86_12.xml": SINGLE})
    monkeypatch.setattr(akn4un, "_MEMBER_MAX", len(SINGLE) - 1)
    assert archive_members(archive) == []
    with pytest.raises(UnResolutionMissing):
        archive_member(archive, "English/86_12.xml")


def test_resolution_works_dates_each_part_of_each_record() -> None:
    works = resolution_works(
        [
            {"symbol": "A/RES/86/12", "adoption_date": "4 March 2031"},
            {"symbol": "A/RES/86/40 A-B", "adoption_date": "2032-01-05 00:00:00"},
            {"symbol": "A/RES/ES-14/3", "adoption_date": "6 May 2031"},
            {"symbol": "A/RES/86/41", "adoption_date": ""},
        ]
    )
    assert works == {
        "A/RES/86/12": "/akn/un/statement/resolution/2031/86-12",
        "A/RES/86/40 A": "/akn/un/statement/resolution/2032/86-40a",
        "A/RES/86/40 B": "/akn/un/statement/resolution/2032/86-40b",
        "A/RES/ES-14/3": "/akn/un/statement/resolution/2031/es-14-3",
    }


def test_reshape_points_links_to_dated_resolutions_at_their_codify_works() -> None:
    linked = SINGLE.replace(
        b"Recalling its resolution on lighthouse keepers,",
        b'Recalling resolutions <a href="https://docs.un.org/en/A/RES/86/12">86/12</a>, '
        b'<a href="https://undocs.org/ch/A/RES/86/40b">86/40 B</a>, '
        b'<a href="https://undocs.org/en/A/RES/60/1">60/1</a> and '
        b'<a href="https://docs.un.org/en/S/RES/2999(2031)">2999</a>,',
    )
    works = {
        "A/RES/86/12": "/akn/un/statement/resolution/2031/86-12",
        "A/RES/86/40 B": "/akn/un/statement/resolution/2031/86-40b",
    }
    refs = parse_document(reshape(linked, works=works)).recitals[0].references
    assert [(r.kind, r.target_uri, r.origin) for r in refs] == [
        ("citation", "/akn/un/statement/resolution/2031/86-12", "href"),
        ("citation", "/akn/un/statement/resolution/2031/86-40b", "href"),
        ("citation", "https://undocs.org/en/A/RES/60/1", "href"),
        ("citation", "https://docs.un.org/en/S/RES/2999(2031)", "href"),
    ]


def test_reshape_finds_a_part_its_own_uri_leaves_unlettered_by_the_collection_label() -> None:
    unlettered = COLLECTION.replace(f'"{_C}A/'.encode(), f'"{_C}/'.encode()).replace(
        b'showAs="A"', b'showAs="Resolution A"'
    )
    assert "harbour charts" in _text(reshape(unlettered, "A"))
    assert "tide tables" in _text(reshape(unlettered, "B"))
    with pytest.raises(UnResolutionMissing):
        reshape(unlettered, "C")


def test_reshape_refuses_a_labelled_component_whose_uri_names_another_part() -> None:
    mislabelled = (
        COLLECTION.replace(f'"{_C}A/'.encode(), f'"{_C}/'.encode())
        .replace(b'showAs="A"', b'showAs="Resolution C"')
        .replace(b'showAs="B"', b'showAs="Resolution A"')
    )
    with pytest.raises(UnResolutionMissing):
        reshape(mislabelled, "A")


def test_collection_parts() -> None:
    assert collection_parts(COLLECTION) == "A-B"
    assert collection_parts(SINGLE) == ""
    unlettered = COLLECTION.replace(f'"{_C}A/'.encode(), f'"{_C}/'.encode())
    assert collection_parts(unlettered.replace(b'showAs="A"', b'showAs="Resolution A"')) == "A-B"
    assert collection_parts(unlettered.replace(b'showAs="A"', b'showAs="title"')) == "B-B"


_ARCHIVE = "86session/GA resolutions_86session_English.zip"
_ARCHIVED = {
    "86session/French/86_44_F.xml": SINGLE.replace(b"lighthouse", b"phare"),
    "data_extract/86.json": "\n".join(
        json.dumps(r)
        for r in [
            {"symbol": "A/RES/86/12", "adoption_date": "4 March 2031"},
            {"symbol": "A/RES/86/40", "adoption_date": "2032-01-05 00:00:00"},
            {"symbol": "A/RES/86/44", "adoption_date": "6 March 2031"},
        ]
    ).encode(),
    _ARCHIVE: _zip(
        {
            "English/86_12.xml": SINGLE.replace(
                b"Recalling its resolution on lighthouse keepers,",
                b'Recalling <a href="https://docs.un.org/en/A/RES/86/44">86/44</a>, '
                b'<a href="https://undocs.org/en/A/RES/86/40b">86/40 B</a> and '
                b'<a href="https://undocs.org/en/A/RES/86/40">86/40</a>,',
            ),
            "English/86_40.xml": COLLECTION,
        }
    ),
}


def _serving(
    files: dict[str, bytes], requested: list[str] | None = None
) -> Callable[[httpx.Request], httpx.Response]:
    """The repository at any commit holding `files`; `requested` collects the paths read."""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/repos/UNxml/GAresolutions/commits/HEAD"):
            return httpx.Response(200, json={"sha": COMMIT})
        if "/git/trees/" in url:
            tree = [{"path": p, "type": "blob"} for p in files]
            return httpx.Response(200, json={"tree": tree, "truncated": False})
        for path, content in files.items():
            if request.url.raw_path.decode().endswith(f"/{quote(path)}"):
                if requested is not None:
                    requested.append(path)
                return httpx.Response(200, content=content)
        return httpx.Response(404)

    return handler


_archived_handler = _serving(_ARCHIVED)


async def test_discover_and_fetch_read_files_inside_a_zip_archive() -> None:
    refs = [ref async for ref in _acquirer(_archived_handler).discover(DiscoveryQuery())]
    assert [r.number for r in refs] == ["86-12", "86-40a", "86-40b", "86-44"]
    assert refs[0].extra["path_eng"] == f"{_ARCHIVE}/English/86_12.xml"
    assert refs[2].extra["symbol"] == "A/RES/86/40 B"
    doc = await _acquirer(_archived_handler).fetch(refs[2])
    assert "tide tables" in _text(doc.primary().content)
    assert doc.source_url.endswith(quote(_ARCHIVE))


async def test_fetch_points_links_at_codify_works_without_discovery_in_the_process() -> None:
    refs = [ref async for ref in _acquirer(_archived_handler).discover(DiscoveryQuery())]
    akn4un._ARCHIVES.clear()
    akn4un._WORKS.clear()
    doc = await _acquirer(_archived_handler).fetch(refs[0])
    cited = parse_document(doc.primary().content).recitals[0].references
    assert [r.target_uri for r in cited] == [
        "/akn/un/statement/resolution/2031/86-44",
        "/akn/un/statement/resolution/2032/86-40b",
        "https://undocs.org/en/A/RES/86/40",
    ]
    assert "records" not in doc.upstream_metadata and "parted" not in doc.upstream_metadata


async def test_the_link_map_names_the_parts_discovery_read_from_an_archive() -> None:
    refs = [ref async for ref in _acquirer(_archived_handler).discover(DiscoveryQuery())]
    assert refs[0].extra["parted"] == "A/RES/86/40 A-B"
    works = akn4un._WORKS[COMMIT]
    assert works["A/RES/86/40 B"] == "/akn/un/statement/resolution/2032/86-40b"
    assert "A/RES/86/40" not in works


async def test_a_ref_naming_no_records_does_not_switch_linking_off() -> None:
    refs = [ref async for ref in _acquirer(_archived_handler).discover(DiscoveryQuery())]
    akn4un._WORKS.clear()
    bare = refs[0].model_copy(
        update={"extra": {k: v for k, v in refs[0].extra.items() if k != "records"}}
    )
    unlinked = await _acquirer(_archived_handler).fetch(bare)
    assert b"/akn/un/statement/resolution/2031/86-44" not in unlinked.primary().content
    linked = await _acquirer(_archived_handler).fetch(refs[0])
    assert b"/akn/un/statement/resolution/2031/86-44" in linked.primary().content


async def test_each_process_reads_the_records_and_an_archive_once_per_commit() -> None:
    requested: list[str] = []
    handler = _serving(_ARCHIVED, requested)
    refs = [ref async for ref in _acquirer(handler).discover(DiscoveryQuery())]
    for ref in refs[:3]:
        await _acquirer(handler).fetch(ref)
    assert requested.count(_ARCHIVE) == 1
    assert requested.count("data_extract/86.json") == 1
    akn4un._ARCHIVES.clear()
    akn4un._WORKS.clear()
    for ref in refs[:2]:
        await _acquirer(handler).fetch(ref)
    assert requested.count(_ARCHIVE) == 2
    assert requested.count("data_extract/86.json") == 2


async def test_a_new_commit_evicts_the_previous_commits_caches() -> None:
    acquirer = _acquirer(_archived_handler)
    await acquirer._archive("old", _ARCHIVE)
    akn4un._remember_works("old", {"A/RES/86/12": "/akn/un/statement/resolution/2031/86-12"})
    await acquirer._archive("new", _ARCHIVE)
    akn4un._remember_works("new", {})
    assert list(akn4un._ARCHIVES) == [f"new/{_ARCHIVE}"]
    assert list(akn4un._WORKS) == ["new"]


async def test_discovery_skips_a_corrupt_archive_and_an_unreadable_archived_file() -> None:
    files = {
        **_ARCHIVED,
        "data_extract/86.json": _ARCHIVED["data_extract/86.json"]
        + b'\n{"symbol": "A/RES/86/45", "adoption_date": "7 March 2031"}',
        "87session/GA resolutions_87session_French.zip": b"not a zip archive",
        "86session/GA resolutions_86session_Spanish.zip": _zip(
            {"Spanish/86_45_S.xml": b"<akomaNtoso><statement>"}
        ),
    }
    refs = [ref async for ref in _acquirer(_serving(files)).discover(DiscoveryQuery())]
    assert [r.number for r in refs] == ["86-12", "86-40a", "86-40b", "86-44"]
    assert "A/RES/86/45" not in akn4un._WORKS[COMMIT]


async def test_an_archive_over_the_download_bound_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(akn4un, "_ARCHIVE_MAX", len(_ARCHIVED[_ARCHIVE]) - 1)
    refs = [ref async for ref in _acquirer(_archived_handler).discover(DiscoveryQuery())]
    assert [r.number for r in refs] == ["86-44"]


async def test_fetch_lands_a_resolution_with_no_english_in_the_languages_it_has() -> None:
    refs = [ref async for ref in _acquirer(_archived_handler).discover(DiscoveryQuery())]
    french_only = refs[3]
    assert french_only.languages == ["fra"]
    for asked in ([], ["eng", "fra"]):
        doc = await _acquirer(_archived_handler).fetch(
            french_only.model_copy(update={"languages": asked})
        )
        assert [(b.role, b.language) for b in doc.bodies] == [("primary", "fra")]
        assert doc.official is not None and doc.official.edition_id == "fr"
    with pytest.raises(UnResolutionMissing):
        await _acquirer(_archived_handler).fetch(
            french_only.model_copy(update={"languages": ["eng"]})
        )


async def test_part_inference_reads_the_archived_file_beside_a_loose_one() -> None:
    files = {**_ARCHIVED, "86session/French/86_40_F.xml": COLLECTION}
    refs = [ref async for ref in _acquirer(_serving(files)).discover(DiscoveryQuery())]
    assert [r.number for r in refs] == ["86-12", "86-40a", "86-40b", "86-44"]
    assert refs[1].languages == ["eng", "fra"]


async def test_the_archive_cache_holds_its_total_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    other = "87session/GA resolutions_87session_English.zip"
    files = {_ARCHIVE: _ARCHIVED[_ARCHIVE], other: _ARCHIVED[_ARCHIVE]}
    monkeypatch.setattr(akn4un, "_ARCHIVE_CACHE_MAX", len(_ARCHIVED[_ARCHIVE]) + 1)
    acquirer = _acquirer(_serving(files))
    await acquirer._archive(COMMIT, _ARCHIVE)
    await acquirer._archive(COMMIT, other)
    assert list(akn4un._ARCHIVES) == [f"{COMMIT}/{other}"]


def _patched(archive: bytes, field: tuple[int, int], value: int) -> bytes:
    """The archive with one header field of its one member rewritten, as (local, central)
    offsets."""
    data = bytearray(archive)
    for signature, offset in zip((b"PK\x03\x04", b"PK\x01\x02"), field, strict=True):
        at = data.index(signature) + offset
        data[at : at + 2] = value.to_bytes(2, "little")
    return bytes(data)


_FLAGS, _METHOD = (6, 8), (8, 10)


def test_archive_members_leaves_out_an_encrypted_member() -> None:
    encrypted = _patched(_zip({"English/86_12.xml": SINGLE}), _FLAGS, 0x1)
    assert archive_members(encrypted) == []
    assert archive_members(_zip({"English/86_12.xml": SINGLE})) == ["English/86_12.xml"]


async def test_an_unreadable_archived_file_gives_way_to_another_language() -> None:
    files = {
        **_ARCHIVED,
        _ARCHIVE: _zip({"English/86_40.xml": COLLECTION[:-20]}),
        "86session/GA resolutions_86session_French.zip": _zip({"French/86_40_F.xml": COLLECTION}),
    }
    refs = [ref async for ref in _acquirer(_serving(files)).discover(DiscoveryQuery())]
    parts = [r for r in refs if r.number.startswith("86-40")]
    assert [(r.number, r.languages) for r in parts] == [("86-40a", ["fra"]), ("86-40b", ["fra"])]


def test_collection_labels_name_parts_only_by_a_capital_letter() -> None:
    unlettered = COLLECTION.replace(f'"{_C}A/'.encode(), f'"{_C}/'.encode()).replace(
        f'"{_C}B/'.encode(), f'"{_C}/'.encode()
    )
    numbered = unlettered.replace(b'showAs="A"', b'showAs="Part 1"').replace(
        b'showAs="B"', b'showAs="Part 2"'
    )
    assert collection_parts(numbered) == ""
    lettered = unlettered.replace(b'showAs="A"', b'showAs="Part a"').replace(
        b'showAs="B"', b'showAs="Resolution B"'
    )
    assert collection_parts(lettered) == "B-B"


async def test_a_record_takes_the_parts_its_file_name_carries() -> None:
    files = {
        **_ARCHIVED,
        "data_extract/86.json": _ARCHIVED["data_extract/86.json"]
        + b'\n{"symbol": "A/RES/86/46", "adoption_date": "8 March 2031"}',
        "86session/English/86_46A-B_E.xml": COLLECTION,
    }
    refs = [ref async for ref in _acquirer(_serving(files)).discover(DiscoveryQuery())]
    assert [r.number for r in refs if "46" in r.number] == ["86-46a", "86-46b"]
    works = akn4un._WORKS[COMMIT]
    assert "A/RES/86/46 B" in works and "A/RES/86/46" not in works


async def test_the_link_map_leaves_out_a_record_discovery_skips() -> None:
    refs = [ref async for ref in _acquirer().discover(DiscoveryQuery())]
    assert "A/RES/86/41" not in akn4un._WORKS[COMMIT]
    assert refs[0].extra["unheld"] == "A/RES/86/41"
    akn4un._WORKS.clear()
    await _acquirer().fetch(refs[0])
    assert "A/RES/86/41" not in akn4un._WORKS[COMMIT]


def test_archive_member_decompresses_no_further_than_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("English/86_12.xml", b"<a/>" + b" " * (64 * 1024 * 1024))
    # The member declares one byte; its payload inflates to 64 MiB.
    understated = bytearray(buffer.getvalue())
    for signature, offset in ((b"PK\x03\x04", 22), (b"PK\x01\x02", 24)):
        at = understated.index(signature) + offset
        understated[at : at + 4] = (1).to_bytes(4, "little")
    tracemalloc.start()
    try:
        with pytest.raises(zipfile.BadZipFile):
            archive_member(bytes(understated), "English/86_12.xml")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 8 * 1024 * 1024


def test_file_index_prefers_a_loose_file_to_an_archived_copy() -> None:
    loose = "86session/English/86_12_E.xml"
    archived = f"{_ARCHIVE}/English/86_12.xml"
    assert file_index([loose, archived])[("86", "12", "")] == {"eng": loose}
    assert file_index([archived, loose])[("86", "12", "")] == {"eng": loose}


async def test_a_range_named_file_joins_an_unlettered_file_in_another_language() -> None:
    files = {
        **_ARCHIVED,
        _ARCHIVE: _zip({"English/86_40A-B_E.xml": COLLECTION}),
        "86session/French/86_40_F.xml": COLLECTION,
    }
    refs = [ref async for ref in _acquirer(_serving(files)).discover(DiscoveryQuery())]
    parts = [(r.number, r.languages) for r in refs if r.number.startswith("86-40")]
    assert parts == [("86-40a", ["eng", "fra"]), ("86-40b", ["eng", "fra"])]


@pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA, 99])
def test_archive_members_leaves_out_a_member_compressed_another_way(method: int) -> None:
    other = _patched(_zip({"English/86_12.xml": SINGLE}), _METHOD, method)
    assert archive_members(other) == []
    with pytest.raises(UnResolutionMissing):
        archive_member(other, "English/86_12.xml")
