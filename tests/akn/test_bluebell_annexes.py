"""An EU-shaped annex (hcontainers under the annex's own doc) reaches the Bluebell export."""

from __future__ import annotations

from lxml import etree

from codify.akn.bluebell import akn_xml_to_bluebell, bluebell_to_akn

_NS = "http://docs.oasis-open.org/legaldocml/ns/akn/3.0"
_ACT = f"""<akomaNtoso xmlns="{_NS}"><act name="act">
<meta/><body><article eId="art_1"><num>Article 1</num>
<content><p>Goods listed in Annex I are covered.</p></content></article></body>
<attachments><attachment eId="att_1"><doc name="ANNEX"><meta/>
<preface><container name="headerOfAnnex">
<block name="num">ANNEX I</block><block name="heading">List of widgets</block>
</container></preface>
<mainBody>
<hcontainer eId="att_1__paragraph_1" name="paragraph">
<content><p>1. The goods are these.</p></content></hcontainer>
<hcontainer eId="att_1__table_1" name="TAB"><num>Part A</num><heading>Widgets</heading>
<content><table eId="att_1__table_1__tbl">
<tr><th><p>CN code</p></th><th><p>Gas</p></th></tr>
<tr><td><p>9999 10 00 – Example widgets</p></td><td><p>Carbon dioxide</p></td></tr>
</table></content></hcontainer>
</mainBody></doc></attachment></attachments>
</act></akomaNtoso>"""


def test_an_annex_of_hcontainers_keeps_its_title_prose_and_table() -> None:
    out = akn_xml_to_bluebell(_ACT)
    schedule = out[out.index("SCHEDULE 1") :]
    assert schedule.startswith("SCHEDULE 1 - ANNEX I: List of widgets")
    assert "1. The goods are these." in schedule
    assert "TABLE" in schedule
    assert "9999 10 00 – Example widgets" in schedule


def test_an_annex_group_heading_survives_as_a_crossheading() -> None:
    assert "  CROSSHEADING Part A Widgets" in akn_xml_to_bluebell(_ACT)


def test_a_crossheading_survives_a_second_round_trip() -> None:
    first = akn_xml_to_bluebell(_ACT)
    xml, _, errors = bluebell_to_akn(first, country="xa", language="eng")
    assert errors == []
    assert akn_xml_to_bluebell(xml).count("CROSSHEADING Part A Widgets") == 1


def test_attached_act_keeps_opening_articles_and_closing_tables_in_order() -> None:
    source = f"""<akomaNtoso xmlns="{_NS}"><act name="act">
    <meta/><body><article><num>1</num><content><p>Adopted.</p></content></article></body>
    <conclusions><p>Signed.</p></conclusions>
    <attachments><attachment><heading>List</heading><act name="act"><meta/>
    <preface><p>First page</p></preface>
    <preamble><p>Considering the following</p></preamble>
    <body><article><num>1</num><content><p>Rule one.</p></content></article></body>
    <conclusions><p>Witnesses:</p>
    <table><tr><th><p>Name</p></th></tr><tr><td><p>One</p><p>Two</p></td></tr></table>
    <p>End</p></conclusions></act></attachment>
    <attachment><doc name="annex"><meta/><mainBody><blockContainer><num>3</num>
    <p>Item **A**</p><p>Item **B**</p></blockContainer></mainBody></doc></attachment>
    </attachments></act></akomaNtoso>"""
    expected = [
        "Adopted.",
        "Signed.",
        "First page",
        "Considering the following",
        "Rule one.",
        "Witnesses:",
        "Name",
        "One",
        "Two",
        "End",
        "3",
        "Item **A**",
        "Item **B**",
    ]
    for _ in range(2):
        source, _, errors = bluebell_to_akn(akn_xml_to_bluebell(source), country="xa")
        assert not errors
        tree = etree.fromstring(source.encode())
        assert [p.text for p in tree.findall(".//{*}p")] == expected
        assert [h.text for h in tree.findall(".//{*}attachment/{*}heading")] == ["1 - List", "2"]
        assert len(tree.findall(".//{*}attachment")) == 2
        assert len(tree.findall(".//{*}attachment//{*}tr")) == 2
        assert len(tree.findall(".//{*}td/{*}p")) == 2


def test_editor_retains_latin_prefixes_and_joiners_in_arabic_cells() -> None:
    source = f"""<akomaNtoso xmlns="{_NS}"><act name="act">
    <meta/><body><article><num>1</num><content><p>بيان</p></content></article></body>
    <attachments><attachment><doc name="annex"><meta/><mainBody><table>
    <tr><td><p>N- رمز الشمال</p></td><td><p>الفئة (هـ)</p></td></tr>
    </table></mainBody></doc></attachment></attachments></act></akomaNtoso>"""
    xml, _, errors = bluebell_to_akn(akn_xml_to_bluebell(source), country="xa", language="ara")
    assert not errors
    tree = etree.fromstring(xml.encode())
    assert [p.text for p in tree.findall(".//{*}td/{*}p")] == ["N- رمز الشمال", "الفئة (هـ)"]


def test_wrapped_attachment_paragraphs_stay_literal_on_reopen() -> None:
    source = f"""<akomaNtoso xmlns="{_NS}"><act name="act">
    <meta/><body><article><num>1</num><content><p>Adopted.</p></content></article></body>
    <attachments><attachment><act name="act"><meta/>
    <preface><longTitle><p>ARTICLE 1</p></longTitle></preface>
    <preamble><recitals><recital><p>TABLE</p></recital></recitals></preamble>
    <body><article><num>2</num><content><p>Scope.</p></content></article></body>
    <conclusions><formula><p>SCHEDULE 4</p></formula>
    <blockContainer><p>ARTICLE 3</p><table><tr><td><p>TABLE</p></td></tr></table>
    <p>P End</p></blockContainer></conclusions>
    </act></attachment></attachments></act></akomaNtoso>"""
    for _ in range(2):
        source, _, errors = bluebell_to_akn(akn_xml_to_bluebell(source), country="xa")
        assert not errors
        tree = etree.fromstring(source.encode())
        assert len(tree.findall(".//{*}attachment")) == 1
        assert [a.text for a in tree.findall(".//{*}attachment//{*}article/{*}num")] == ["2"]
        assert [p.text for p in tree.findall(".//{*}attachment//{*}p")] == [
            "ARTICLE 1",
            "TABLE",
            "Scope.",
            "SCHEDULE 4",
            "ARTICLE 3",
            "TABLE",
            "P End",
        ]
        assert [p.text for p in tree.findall(".//{*}blockContainer/{*}p")] == ["ARTICLE 3", "P End"]
        assert [p.text for p in tree.findall(".//{*}td/{*}p")] == ["TABLE"]
