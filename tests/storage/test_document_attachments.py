"""Attachment blocks survive the read, even when they have no indexed rows."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from codify.akn._parser import parse_document
from codify.storage.documents import InlineRef, VersionDocument, get_version_document
from codify.storage.mappers import document_to_rows
from tests.storage.test_recital_rows import _HEAD

_XML = (
    _HEAD
    + """
<body><article eId="main"><content><p>Operative text</p></content></article></body>
<attachments>
  <attachment eId="rates"><heading>Charges</heading><doc name="annex"><mainBody>
    <table eId="charges"><tr eId="tier"><td><p eId="price">12</p></td></tr></table>
    <p eId="note">See <ref href="#main">the Act</ref>.</p>
  </mainBody></doc></attachment>
  <attachment eId="rules"><heading>Rules</heading><act name="rules">
    <preface><p eId="title">Rules for boats</p></preface>
    <preamble><p eId="purpose">For safe navigation</p></preamble>
    <body>
      <article eId="first"><content><p>Carry a chart</p></content></article>
      <p eId="middle">Chart key</p>
      <article eId="second"><content><p>Show a light</p></content></article>
    </body>
    <conclusions>
      <p eId="signature">Signed</p>
      <table eId="signatories"><tr><td><p>Clerk</p></td></tr></table>
    </conclusions>
  </act></attachment>
  <attachment eId="notes"><doc name="notes"><mainBody>
    <p>Notes</p>
    <point eId="item"><content><p>Refer to rules</p></content></point>
    <blockContainer eId="terms"><num>a)</num><p eId="phrase">After sunset</p></blockContainer>
    <blockContainer eId="indexed"><content><p>Other notes</p></content></blockContainer>
  </mainBody></doc></attachment>
</attachments></act></akomaNtoso>"""
)


async def _read(xml: str = _XML) -> tuple[VersionDocument, VersionDocument]:
    doc = parse_document(xml)
    law = SimpleNamespace(id=uuid.uuid4(), frbr_work_uri=doc.frbr_work_uri)
    version, sections, provisions, *_ = document_to_rows(doc, law_id=law.id)
    version.akn_xml = xml
    session = AsyncMock()
    head, tree, rows = Mock(), Mock(), Mock()
    head.first.return_value = (version, law, "xa")
    tree.scalars.return_value.all.return_value = sections
    rows.scalars.return_value.all.return_value = provisions
    session.execute.side_effect = [head, tree, rows] * 2
    plain = await get_version_document(session, version.id)
    full = await get_version_document(session, version.id, include_tables=True)
    assert plain is not None and full is not None
    return plain, full


async def test_attached_tables_stay_in_place_and_are_not_repeated() -> None:
    plain, full = await _read()
    assert plain == full
    assert full.tables == []
    assert [s.akn_eid for s in full.sections] == ["main", "rates", "rules", "notes"]
    _, rates, rules, notes = full.sections
    assert rates.title == "Charges"
    table, note = rates.provisions
    assert table.blocks[0].table is not None
    row = table.blocks[0].table.rows[0]
    assert row.akn_eid == "tier" and row.cells[0].akn_eid == "price"
    assert any(isinstance(n, InlineRef) and n.href == "#main" for n in note.blocks[0].intro)
    assert [p.akn_eid for p in rules.provisions] == ["title", "purpose"]
    first, middle, second, end = rules.sections
    assert [first.akn_eid, second.akn_eid] == ["first", "second"]
    assert middle.provisions[0].text == "Chart key"
    assert [p.akn_eid for p in end.provisions] == ["signature", "signatories"]
    assert end.provisions[1].blocks[0].table is not None
    assert end.provisions[1].blocks[0].table.rows[0].akn_eid == "signatories__tr_1"
    assert [p.text for p in notes.provisions] == [
        "Notes",
        "Refer to rules",
        "a) After sunset",
        "Other notes",
    ]
    assert notes.provisions[2].blocks[0].blocks[0].akn_eid == "phrase"
    assert notes.provisions[2].num == "a)"
    assert notes.provisions[2].normative is False


async def test_unidentified_table_does_not_abort_or_gain_a_citation() -> None:
    plain, full = await _read(_XML.replace(' eId="charges"', ""))
    assert plain == full
    assert [p.akn_eid for p in plain.sections[1].provisions] == ["note"]


async def test_display_group_cannot_mask_a_source_identifier() -> None:
    plain, full = await _read(_XML.replace('eId="middle"', 'eId="rules__display_group_3"'))
    assert plain == full
    middle = plain.sections[2].sections[1]
    assert middle.akn_eid != middle.provisions[0].akn_eid
    assert middle.provisions[0].akn_eid == "rules__display_group_3"


async def test_wrapped_front_and_back_matter_keeps_its_order() -> None:
    xml = (
        _XML.replace(
            '<p eId="title">Rules for boats</p>',
            '<longTitle><p eId="title">Rules for boats</p></longTitle>'
            '<block name="translation-notes"><p>Private glossary</p></block>',
        )
        .replace(
            '<p eId="purpose">For safe navigation</p>',
            '<formula><p eId="purpose">For safe navigation</p></formula>'
            '<recitals><recital><p eId="basis">By agreement</p></recital></recitals>',
        )
        .replace(
            '<p eId="signature">Signed</p>', '<formula><p eId="signature">Signed</p></formula>'
        )
    )
    plain, full = await _read(xml)
    assert plain == full
    rules = plain.sections[2]
    assert [p.akn_eid for p in rules.provisions] == ["title", "purpose", "basis"]
    assert [p.akn_eid for p in rules.sections[-1].provisions] == ["signature", "signatories"]
    assert rules.sections[0].provisions[0].text == "Carry a chart"


async def test_loose_block_does_not_repeat_indexed_containers() -> None:
    xml = _XML.replace(
        '</blockContainer>\n    <blockContainer eId="indexed">',
        '<hcontainer eId="hours" name="hours"><content><p>Night</p></content></hcontainer>'
        '<blockContainer eId="fee"><content><p>Extra charge</p></content></blockContainer>'
        '</blockContainer>\n    <blockContainer eId="indexed">',
    )
    plain, full = await _read(xml)
    assert plain == full
    terms, hours, fee = plain.sections[3].provisions[2:5]
    assert [p.text for p in (terms, hours, fee)] == ["a) After sunset", "Night", "Extra charge"]
    assert "Night" not in terms.model_dump_json() and "Extra charge" not in terms.model_dump_json()


async def test_anonymous_attachment_keeps_indexed_children_when_its_fallback_id_is_taken() -> None:
    xml = _XML.replace('eId="main"', 'eId="att_2"').replace(
        '<attachment eId="rules">', "<attachment>"
    )
    plain, full = await _read(xml)
    assert plain == full
    main, rates, rules, notes = plain.sections
    assert main.akn_eid == "att_2"
    assert rules.akn_eid != main.akn_eid
    assert rules.title == "Rules"
    assert rules.provisions[0].akn_eid == "title"
    assert rules.sections[0].akn_eid == "first"
    assert rules.sections[-1].provisions[0].akn_eid == "signature"


async def test_anonymous_prose_does_not_take_a_later_attachment_row() -> None:
    xml = _XML.replace('<attachment eId="rates">', "<attachment>").replace(
        '<attachment eId="rules">', '<attachment eId="att_1">'
    )
    plain, full = await _read(xml)
    assert plain == full
    _, rates, rules, _ = plain.sections
    assert rates.akn_eid != "att_1" and rates.title == "Charges" and not rates.sections
    assert rules.akn_eid == "att_1" and rules.title == "Rules"
    assert rules.sections[0].akn_eid == "first"


async def test_loose_text_is_interleaved_with_indexed_sections_and_provisions() -> None:
    xml = _XML.replace(
        '<p eId="phrase">After sunset</p>',
        '<p eId="phrase">Before</p>'
        '<hcontainer eId="hours" name="hours"><content><p>Night</p></content></hcontainer>'
        '<p eId="between">Between</p>'
        '<article eId="nested"><content><p>Article text</p></content></article>'
        '<p eId="after">After</p>',
    )
    plain, full = await _read(xml)
    assert plain == full
    notes = plain.sections[3]
    assert [p.text for p in notes.provisions] == [
        "Notes",
        "Refer to rules",
        "a) Before",
        "Night",
        "Between",
    ]
    article, end = notes.sections
    assert article.akn_eid == "nested" and article.provisions[0].text == "Article text"
    assert [p.text for p in end.provisions] == ["After", "Other notes"]
    assert end.provisions[0].blocks[0].blocks[0].akn_eid == "after"
    assert all("Article text" not in p.model_dump_json() for p in notes.provisions + end.provisions)


async def test_explicit_prose_does_not_take_a_later_anonymous_attachment_row() -> None:
    xml = _XML.replace('<attachment eId="rates">', '<attachment eId="att_2">').replace(
        '<attachment eId="rules">', "<attachment>"
    )
    plain, full = await _read(xml)
    assert plain == full
    _, rates, rules, _ = plain.sections
    assert rates.akn_eid == "att_2" and rates.title == "Charges" and not rates.sections
    assert rules.akn_eid != "att_2" and rules.title == "Rules"
    assert rules.sections[0].akn_eid == "first"


async def test_anonymous_indexed_attachment_keeps_its_row_ahead_of_explicit_prose() -> None:
    xml = (
        _XML.replace('<attachment eId="rates">', "<attachment>")
        .replace('<attachment eId="rules">', '<attachment eId="att_1">')
        .replace(
            '<table eId="charges">',
            '<article eId="charge_rule"><content><p>Pay on entry</p></content></article>'
            '<table eId="charges">',
        )
        .replace('<article eId="first"><content><p>Carry a chart</p></content></article>', "")
        .replace('<article eId="second"><content><p>Show a light</p></content></article>', "")
    )
    plain, full = await _read(xml)
    assert plain == full
    _, rates, rules, _ = plain.sections
    assert rates.akn_eid != "att_1" and rates.title == "Charges"
    assert rates.sections[0].akn_eid == "charge_rule"
    assert rules.akn_eid == "att_1" and rules.title == "Rules" and not rules.sections
    assert rules.provisions[0].akn_eid == "title"


async def test_unlabelled_articles_keep_their_slot_between_loose_paragraphs() -> None:
    xml = _XML.replace(' eId="first"', "").replace(' eId="second"', "")
    plain, full = await _read(xml)
    assert plain == full
    rules = plain.sections[2]
    assert [p.text for p in rules.provisions] == ["Rules for boats", "For safe navigation"]
    first, middle, second, end = rules.sections
    assert first.provisions[0].text == "Carry a chart"
    assert middle.provisions[0].text == "Chart key"
    assert second.provisions[0].text == "Show a light"
    assert end.provisions[0].text == "Signed"
