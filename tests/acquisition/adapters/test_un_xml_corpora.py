"""Unit tests for the non-GA github.com/UNxml AKN4UN corpora acquirer."""

from __future__ import annotations

import io
import json
import tarfile
from urllib.parse import quote

import httpx
import pytest

import codify.acquisition.adapters  # noqa: F401
from codify.acquisition import DiscoveryQuery, get_acquirer
from codify.acquisition.adapters.un.xml_corpora import (
    UN_XML_CORPORA,
    UnXmlCorpusAcquirer,
)
from codify.jurisdictions import SourceAdapter

AKN = "http://docs.oasis-open.org/legaldocml/ns/akn/3.0"
COMMIT = "abc1234"


def _statement_xml(
    work: str,
    *,
    date: str = "2025-05-08",
    title: str = "",
    lang: str = "eng",
    name: str = "resolution",
) -> bytes:
    preface = f"<preface><p><docTitle>{title}</docTitle></p></preface>" if title else ""
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><akomaNtoso xmlns="{AKN}">'
        f'<statement name="{name}"><meta><identification source="#DGACM"><FRBRWork>'
        f'<FRBRthis value="{work}!main/"/><FRBRuri value="{work}"/>'
        f'<FRBRdate date="{date}" name="adoption"/><FRBRauthor href="#un"/>'
        f'<FRBRcountry value="un"/></FRBRWork><FRBRExpression>'
        f'<FRBRthis value="{work}{lang}@!main/"/><FRBRuri value="{work}{lang}@/"/>'
        f'<FRBRdate date="{date}" name="publication"/><FRBRauthor href="#un"/>'
        f'<FRBRlanguage language="{lang}"/></FRBRExpression><FRBRManifestation>'
        f'<FRBRthis value="{work}{lang}@/!main.xml"/><FRBRuri value="{work}{lang}@.xml"/>'
        f'<FRBRdate date="{date}" name="markup"/><FRBRauthor href="#DGACM"/>'
        f"</FRBRManifestation></identification></meta>{preface}"
        '<mainBody><paragraph eId="para_1"><num>1.</num><content>'
        "<p>Decides to act.</p></content></paragraph></mainBody></statement></akomaNtoso>"
    ).encode()


def _collection_xml(title: str) -> bytes:
    w = "/akn/un/statement/deliberation/unga/2022-03-15/76-416"
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><akomaNtoso xmlns="{AKN}">'
        '<documentCollection name="publication"><meta><identification source="#DGACM"><FRBRWork>'
        f'<FRBRthis value="{w}A-B/!main/"/><FRBRuri value="{w}A-B/"/>'
        '<FRBRdate date="2022-03-15" name="adoption"/><FRBRauthor href="#ga"/>'
        '<FRBRcountry value="un"/></FRBRWork></identification></meta>'
        f"<preface><p><docTitle>{title}</docTitle></p></preface>"
        '<collectionBody><component eId="c0"><documentRef eId="r0" href="#comp_0" showAs="A"/>'
        '</component><component eId="c1"><documentRef eId="r1" href="#comp_1" showAs="B"/>'
        "</component></collectionBody></documentCollection>"
        '<components><component eId="comp_0">'
        + _statement_xml(f"{w}A/", date="2022-03-15", name="decision")
        .decode()
        .split("<statement", 1)[1]
        .rsplit("</akomaNtoso>", 1)[0]
        .replace(' name="decision">', '<statement name="decision">', 1)
        + '</component><component eId="comp_1">'
        + _statement_xml(f"{w}B/", date="2022-03-18", name="decision")
        .decode()
        .split("<statement", 1)[1]
        .rsplit("</akomaNtoso>", 1)[0]
        .replace(' name="decision">', '<statement name="decision">', 1)
        + "</component></components></akomaNtoso>"
    ).encode()


def _tarball(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for path, data in files.items():
            info = tarfile.TarInfo(name=f"repo-{COMMIT}/{path}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _adapter() -> SourceAdapter:
    return SourceAdapter(
        kind="un_akn4un",
        name="un-ga-resolutions-akn4un",
        base_url="https://github.com/UNxml/GAresolutions",
        rate_limit_per_minute=60,
        licence="un_attribution",
    )


def _mock_client(repo: str, files: dict[str, bytes]) -> httpx.AsyncClient:
    tar = _tarball(files)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"https://api.github.com/repos/{repo}/commits/HEAD":
            return httpx.Response(200, json={"sha": COMMIT})
        if url == f"https://api.github.com/repos/{repo}/tarball/{COMMIT}":
            return httpx.Response(200, content=tar)
        prefix = f"https://raw.githubusercontent.com/{repo}/{COMMIT}/"
        if url.startswith(prefix):
            for path, data in files.items():
                if url == prefix + quote(path):
                    return httpx.Response(200, content=data)
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_parse_path_handles_all_six_corpora_and_skips_excluded() -> None:
    sc = UN_XML_CORPORA["sc_resolutions"].parse_path
    assert sc("Pre-2020/2000/S_RES_1285_N0023963.xml") is not None
    assert sc("2021/Arabic/SC_2561_2021-A.xml") is not None
    assert sc("2025/English/S_RES-2779-2507317E.xml") is not None
    assert sc("2021/German/S_RES_2575 (2021)-G.xml") is None
    assert sc("Not adopted/English/S_2023_212.xml") is None
    assert sc("PRST/2026/S_PRST_2026_3-2612829E.xml") is None
    assert sc("2020/English/S_PRST_2020_11.xml") is None

    prst = UN_XML_CORPORA["sc_prst"].parse_path
    p = prst("PRST/2026/S_PRST_2026_3-2612829E_FIN.xml")
    assert p is not None and p.key == "2026-3" and p.language == "eng"
    p2 = prst("2020/English/S_PRST_2020_11.xml")
    assert p2 is not None and p2.key == "2020-11" and p2.language == "eng"

    eco = UN_XML_CORPORA["ecosoc_resolutions"].parse_path
    e = eco("2023/Spanish/E_RES_2023_9_S.xml")
    assert e is not None and e.key == "2023-9" and e.parts == "" and e.language == "spa"

    hrc = UN_XML_CORPORA["hrc_resolutions"].parse_path
    h = hrc("54session/English/A_HRC_RES_54_10E.xml")
    assert h is not None and h.key == "54-10" and h.language == "eng"

    dec = UN_XML_CORPORA["ga_decisions"].parse_path
    d = dec("76 session/English/GA decision 76_416 A and B_E.xml")
    assert d is not None and d.key == "76-416" and d.parts == "A-B" and d.language == "eng"

    unea = UN_XML_CORPORA["unea_resolutions"].parse_path
    u = unea("UNEA resolutions/French/UNEP_EA.5_Res.10_F.xml")
    assert u is not None and u.key == "5-10" and u.language == "fra"


@pytest.mark.asyncio
async def test_sc_resolutions_discover_and_fetch_joins_records_and_skips_bad_xml() -> None:
    files = {
        "data_extract/2025.json": (
            json.dumps(
                {
                    "symbol": "S/RES/2779 (2025)",
                    "adoption_date": "8\xa0May 2025",
                    "agenda_item_name": "Maintenance of international peace.",
                    "adoption_meeting": "9836th meeting",
                    "adoption_type": "Adopted unanimously",
                }
            )
            + "\n"
        ).encode(),
        "2025/English/S_RES-2779-2507317E.xml": _statement_xml(
            "/akn/un/statement/deliberation/unsc/2025-05-08/2779-2025/"
        ),
        "2025/French/S_RES-2779-2507317F.xml": _statement_xml(
            "/akn/un/statement/deliberation/unsc/2025-05-08/2779-2025/", lang="fra"
        ),
        "2025/Spanish/S_RES-2779-2507317E.xml": _statement_xml(
            "/akn/un/statement/deliberation/unsc/2025-05-08/2779-2025/", lang="eng"
        ),
        "2025/Arabic/S_RES-2779-2507317A.xml": b"<akomaNtoso><broken>",
    }
    async with _mock_client("UNxml/SCresolutions", files) as client:
        acq = UnXmlCorpusAcquirer(_adapter(), corpus="sc_resolutions", client=client)
        refs = [r async for r in acq.discover(DiscoveryQuery())]
        assert len(refs) == 1
        ref = refs[0]
        assert ref.doctype == "resolution"
        assert ref.year == 2025
        assert ref.number == "sc-2779"
        assert ref.languages == ["eng", "fra"]
        assert ref.extra["symbol"] == "S/RES/2779 (2025)"
        assert (
            ref.extra["title"]
            == "Security Council resolution 2779 (2025): Maintenance of international peace"
        )
        assert ref.extra["repo"] == "UNxml/SCresolutions"

        doc = await acq.fetch(ref.model_copy(update={"languages": ["eng"]}))
        assert doc.source_url.startswith(
            f"https://github.com/UNxml/SCresolutions/blob/{COMMIT}/2025/English/"
        )
        assert doc.official is not None and doc.official.work_id == "S/RES/2779 (2025)"
        assert "sc-2779" in doc.frbr_work_uri


@pytest.mark.asyncio
async def test_ga_decisions_splits_multipart_collection() -> None:
    files = {
        "76 session/English/GA decision_76_416_E.xml": _collection_xml("Appointment of members"),
        "76 session/French/GA decision 76_416 A and B_F.xml": _collection_xml(
            "Nomination de membres"
        ).replace(b'language="eng"', b'language="fra"'),
    }
    async with _mock_client("UNxml/GAdecisions", files) as client:
        acq = UnXmlCorpusAcquirer(_adapter(), corpus="ga_decisions", client=client)
        refs = [r async for r in acq.discover(DiscoveryQuery())]
        assert [r.number for r in refs] == ["76-416a", "76-416b"]
        assert [r.languages for r in refs] == [["eng", "fra"], ["eng", "fra"]]
        assert [r.extra["symbol"] for r in refs] == ["A/DEC/76/416 A", "A/DEC/76/416 B"]
        assert [r.extra["adopted"] for r in refs] == ["2022-03-15", "2022-03-18"]
        assert all(r.extra["title"] == "Appointment of members" for r in refs)
        assert all(r.doctype == "decision" for r in refs)

        doc_b = await acq.fetch(refs[1].model_copy(update={"languages": ["eng"]}))
        assert "/decision/2022/76-416b" in doc_b.frbr_work_uri
        assert doc_b.source_url.startswith(f"https://github.com/UNxml/GAdecisions/blob/{COMMIT}/")


def test_registered_un_akn4un_acquirer_still_loads() -> None:
    assert get_acquirer("un", kind="un_akn4un") is not None
