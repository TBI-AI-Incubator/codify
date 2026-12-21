"""Conclusions has to be translated, or an English export ends in Arabic.

The attestation moved out of the final article into `<conclusions>`. Before
that it was translated as part of the article; after it, nothing reached it,
because the front-matter slot extractors covered `<preface>` and `<preamble>`
only, and the per-eId body loop never leaves `<body>`.
"""

from __future__ import annotations

from lxml import etree

from codify.translate.translate import _extract_conclusions_lines
from codify.translate.write import apply_translation_to_akn, conclusions_p_slots

NS = "http://docs.oasis-open.org/legaldocml/ns/akn/3.0"

# The shape `emit_conclusions` produces: place-and-date lines as direct `<p>`s,
# the signatory pair grouped into a `<blockContainer>`.
_AKN = f"""<akomaNtoso xmlns="{NS}"><act name="act">
  <meta><identification source="#src"><FRBRWork>
    <FRBRthis value="/akn/xz/act/2004/41"/><FRBRuri value="/akn/xz/act/2004/41"/>
    <FRBRdate date="2004-04-12" name="enacted"/></FRBRWork>
    <FRBRExpression><FRBRthis value="/akn/xz/act/2004/41/ara@2004-04-12"/>
    <FRBRuri value="/akn/xz/act/2004/41/ara@2004-04-12"/>
    <FRBRdate date="2004-04-12" name="validFrom"/><FRBRlanguage language="ara"/>
    </FRBRExpression></identification></meta>
  <body><article eId="art_1"><num>1</num><content><p>نص المادة</p></content></article></body>
  <conclusions>
    <p>صدر بمدينة زرزورة بتاريخ : ١٢ / ٤ / ٢٠٠٤ ميلادية</p>
    <p>الموافق : ٢٢ / صفر / ١٤٢٥ هجرية</p>
    <blockContainer eId="sig_1">
      <p>نادر بن سالم</p>
      <p>رئيس مجلس الوزراء</p>
    </blockContainer>
  </conclusions>
</act></akomaNtoso>"""


def _conclusions_texts(xml: str) -> list[str]:
    root = etree.fromstring(xml.encode())
    return ["".join(p.itertext()).strip() for p in conclusions_p_slots(root)]


class TestSlots:
    def test_place_date_and_signatory_are_all_slots(self) -> None:
        """Four lines: two dates as direct `<p>`s, name and role in the container."""
        root = etree.fromstring(_AKN.encode())
        assert len(conclusions_p_slots(root)) == 4

    def test_the_extractor_and_the_patcher_see_the_same_slots(self) -> None:
        """The patch side re-invokes the slot function on the cloned root, so a
        divergence here is what the strict zip exists to catch."""
        root = etree.fromstring(_AKN.encode())
        assert len(conclusions_p_slots(root)) == len(_extract_conclusions_lines(_AKN))

    def test_a_document_with_no_conclusions_yields_no_slots(self) -> None:
        bare = _AKN[: _AKN.index("<conclusions>")] + "</act></akomaNtoso>"
        assert conclusions_p_slots(etree.fromstring(bare.encode())) == []

    def test_a_mixed_content_paragraph_is_never_a_patch_slot(self) -> None:
        """`_set_p_text` flattens inline markup, so a `<p>` carrying semantic
        children must not be offered as a slot."""
        mixed = _AKN.replace(
            "<p>نادر بن سالم</p>", "<p>Signed by <docType>Decree</docType> holder</p>"
        )
        assert len(conclusions_p_slots(etree.fromstring(mixed.encode()))) == 3


class TestTheAuditMeasuresIt:
    def test_conclusions_text_reaches_the_language_ratio(self) -> None:
        """Translating the attestation but leaving it out of the ratio means a
        block that comes back in the source script passes the delivery gate."""
        from codify.translate.translate import _akn_text_content

        assert "نادر بن سالم" in _akn_text_content(_AKN)


class TestPatch:
    _LINES = [
        "Done at Zerzura on 12 April 2004",
        "corresponding to 22 Safar 1425",
        "Nadir bin Salem",
        "Prime Minister",
    ]

    def test_the_attestation_is_translated(self) -> None:
        out = apply_translation_to_akn(
            _AKN, [], [], target_language="English", conclusions_lines=self._LINES
        )
        assert _conclusions_texts(out) == self._LINES

    def test_omitting_the_lines_leaves_the_source_attestation_alone(self) -> None:
        """The parameter is optional, so a caller that has not been taught about
        conclusions ships the source text rather than an empty block."""
        out = apply_translation_to_akn(_AKN, [], [], target_language="English")
        assert _conclusions_texts(out) == _conclusions_texts(_AKN)

    def test_the_signatory_block_survives_the_patch(self) -> None:
        out = apply_translation_to_akn(
            _AKN, [], [], target_language="English", conclusions_lines=self._LINES
        )
        block = etree.fromstring(out.encode()).find(f".//{{{NS}}}blockContainer")
        assert block is not None and block.get("eId") == "sig_1"
        assert [p.text for p in block] == ["Nadir bin Salem", "Prime Minister"]

    def test_a_count_mismatch_fails_loudly(self) -> None:
        """Strict zip: half-translated attestation is worse than none, because it
        reads as authoritative."""
        import pytest

        with pytest.raises(ValueError):
            apply_translation_to_akn(
                _AKN, [], [], target_language="English", conclusions_lines=["only one"]
            )


def test_conclusion_table_slots_round_trip_without_flattening_references() -> None:
    table = """<table eId="tab"><tr>
      <th><p eId="name">الاسم</p></th>
      <td><p eId="office">وزير الصحة</p></td>
      <td><p><ref href="#art_1">1</ref></p></td>
      <td><p/></td>
    </tr></table>"""
    source = _AKN.replace("<conclusions>", "<conclusions>" + table)
    lines = ["Name", "Minister of Health", *TestPatch._LINES]
    assert _extract_conclusions_lines(source)[:2] == ["الاسم", "وزير الصحة"]
    result = apply_translation_to_akn(
        source, [], [], target_language="English", conclusions_lines=lines
    )
    root = etree.fromstring(result.encode())
    assert _conclusions_texts(result) == lines
    assert root.xpath('//*[@eId="office"]/text()') == ["Minister of Health"]
    assert root.xpath('//*[@href="#art_1"]/text()') == ["1"]
    assert len(root.findall(".//{*}td")) == 3


def test_unchanged_closing_text_produces_a_delivery_finding() -> None:
    from codify.translate.audit import conclusions_source_retained
    from codify.translate.delivery import delivery_findings

    source = _AKN.replace(
        "<conclusions>",
        "<conclusions><table><tr><td><p>وزير الصحة</p></td><td><p>٢٤</p></td></tr></table>",
    )
    target = apply_translation_to_akn(
        source,
        [],
        [],
        target_language="English",
        conclusions_lines=["وزير الصحة", "٢٤", *TestPatch._LINES],
    )
    retained = conclusions_source_retained(source, target, "English")
    assert retained == 1
    assert conclusions_source_retained(source, target, "ara") == 0
    assert conclusions_source_retained(source, target.replace("وزير الصحة", "Minister"), "eng") == 0
    findings = delivery_findings({"conclusions_source_retained": retained})
    assert [(f.category, f.severity) for f in findings] == [("conclusions_retained", "advisory")]


def test_attached_closing_table_keeps_lifted_note_out_of_translation_and_audit() -> None:
    from codify.translate.audit import conclusions_source_retained

    attached = """<attachments><attachment><act name="act"><conclusions>
      <table><tr><td><p>وزير الصحة<authorialNote placement="bottom">
      <p>هامش</p></authorialNote></p></td></tr></table>
    </conclusions></act></attachment></attachments>"""
    source = _AKN.replace("</act>", attached + "</act>")
    assert _extract_conclusions_lines(source) == [*_extract_conclusions_lines(_AKN), "وزير الصحة"]
    target = apply_translation_to_akn(
        source,
        [],
        [],
        target_language="English",
        conclusions_lines=[*TestPatch._LINES, "Minister of Health"],
    )
    assert "Minister of Health" in target and "هامش" in target
    assert conclusions_source_retained(source, target, "eng") == 0
    fallback = target.replace("Minister of Health", "وزير الصحة").replace("هامش", "note")
    assert conclusions_source_retained(source, fallback, "eng") == 1


def test_closing_fallback_survives_writer_cleanup() -> None:
    from codify.translate.audit import conclusions_source_retained

    source = _AKN.replace("نادر بن سالم", "وزير\u00adالصحة")
    target = apply_translation_to_akn(
        source,
        [],
        [],
        target_language="English",
        conclusions_lines=[*TestPatch._LINES[:2], "وزير\u00adالصحة", "Minister"],
    )
    assert "وزير-الصحة" in target
    assert conclusions_source_retained(source, target, "eng") == 1
    assert conclusions_source_retained(source, target, "fra") == 0


def test_direct_reference_survives_and_comments_are_never_prose() -> None:
    attached = """<attachments><attachment><act name="act"><conclusions>
      <p>Signed under <ref href="#art_1">section 1</ref></p>
      <p>Signed<!-- editor --> at<?draft internal?> home</p>
    </conclusions></act></attachment></attachments>"""
    source = _AKN.replace("</act>", attached + "</act>")
    lines = _extract_conclusions_lines(source)
    assert lines == [*_extract_conclusions_lines(_AKN), "Signed at home"]
    result = apply_translation_to_akn(
        source, [], [], target_language="English", conclusions_lines=lines
    )
    assert 'href="#art_1"' in result
    assert "Signed at home" in result


def test_direct_cells_are_slots_and_presentation_forms_are_checked() -> None:
    from codify.translate.audit import conclusions_source_retained

    source = _AKN.replace(
        "<conclusions>",
        "<conclusions><table><tr><th>المكان</th><td>ﷲ</td><td><p>٣</p></td></tr></table>",
    )
    assert _extract_conclusions_lines(source)[:3] == ["المكان", "ﷲ", "٣"]
    target = apply_translation_to_akn(
        source,
        [],
        [],
        target_language="English",
        conclusions_lines=["Place", "ﷲ", "٣", *TestPatch._LINES],
    )
    assert "<th>Place</th>" in target
    assert conclusions_source_retained(source, target, "eng") == 1
    assert conclusions_source_retained(source, target.replace("ﷲ", "الله"), "eng") == 0


def test_currency_sign_is_not_a_retained_word() -> None:
    from codify.translate.audit import conclusions_source_retained

    source = _AKN.replace("<conclusions>", "<conclusions><table><tr><td>٢٤ ﷼</td></tr></table>")
    target = apply_translation_to_akn(
        source, [], [], target_language="English", conclusions_lines=["٢٤ ﷼", *TestPatch._LINES]
    )
    assert conclusions_source_retained(source, target, "eng") == 0


def test_translated_cells_reach_conclusions_and_typed_table() -> None:
    from codify.storage.documents import InlineText, _walk_table, _walk_text_block

    table = """<table eId="approval"><tr><th>الاسم</th><td>الوزير</td>
        <td><p eId="date">التاريخ</p><p>اليوم</p></td><td/></tr></table>"""
    source = _AKN.replace("<conclusions>", "<conclusions>" + table)
    lines = ["Name", "Minister", "Date", "Today", *TestPatch._LINES]
    target = apply_translation_to_akn(
        source, [], [], target_language="English", conclusions_lines=lines
    )
    closing = etree.fromstring(target.encode()).find(f".//{{{NS}}}conclusions")
    assert closing is not None
    nodes = _walk_text_block(closing)
    assert "".join(n.text for n in nodes if isinstance(n, InlineText)) == "\n\n".join(lines)
    cells = _walk_table(closing[0]).rows[0].cells
    assert [c.header for c in cells] == [True, False, False, False]
    assert cells[2].akn_eid == "date"
    assert ["".join(n.text for n in c.content if isinstance(n, InlineText)) for c in cells] == [
        "Name",
        "Minister",
        "Date\n\nToday",
        "",
    ]


def test_nested_amounts_stay_separate_and_note_comments_stay_private() -> None:
    from codify.storage.documents import InlineNote, InlineText, _walk_table, _walk_text_block

    closing = etree.fromstring(
        f"""<conclusions xmlns="{NS}"><table eId="outer"><tr>
        <td><table eId="inner"><tr><td>12</td><td>34</td></tr></table></td>
        <td>Signed<authorialNote placement="bottom"><!--draft-->
        <?internal hide?><p>Note</p></authorialNote></td>
        </tr></table></conclusions>""".encode()
    )
    cells = _walk_table(closing[0]).rows[0].cells
    for nodes in (_walk_text_block(closing), cells[0].content + cells[1].content):
        assert "12\n\n34" in "".join(n.text for n in nodes if isinstance(n, InlineText))
        (note,) = [n for n in nodes if isinstance(n, InlineNote)]
        assert note.children == [InlineText(text="Note")]


def test_note_structure_never_hides_surrounding_cell_text() -> None:
    from codify.storage.documents import InlineNote, InlineText, _walk_table, _walk_text_block

    for note in (
        "<authorialNote><p>here</p></authorialNote>",
        '<authorialNote placement="bottom"><table><tr><td>12</td><td>34</td></tr>'
        "</table></authorialNote>",
        "<span><authorialNote><p>here</p></authorialNote></span>",
    ):
        closing = etree.fromstring(
            f'<conclusions xmlns="{NS}"><table eId="approval"><tr>'
            f"<td>Signed {note} today</td></tr></table></conclusions>".encode()
        )
        for nodes in (_walk_table(closing[0]).rows[0].cells[0].content, _walk_text_block(closing)):
            visible = "".join(n.text for n in nodes if isinstance(n, InlineText))
            if "placement" in note:
                assert visible == "Signed  today"
                (lifted,) = [n for n in nodes if isinstance(n, InlineNote)]
                assert (
                    "".join(n.text for n in lifted.children if isinstance(n, InlineText))
                    == "12\n\n34"
                )
            else:
                assert visible == "Signed here today"


def test_numbered_instrument_closing_table_from_slots_to_delivery_and_reader() -> None:
    """Repeated values must count once per occurrence, with notes separate."""
    from codify.storage.documents import InlineNote, InlineText, _walk_table, _walk_text_block
    from codify.translate.audit import conclusions_source_retained
    from codify.translate.delivery import delivery_findings

    table = """<table eId="signatures"><tr><th>الاسم</th><th>الصفة</th></tr>
        <tr><td>نادر<authorialNote placement="bottom"><p>هامش</p></authorialNote></td>
        <td><p eId="role">وزير الصحة</p></td></tr>
        <tr><td>باسم</td><td>وزير الصحة</td></tr></table>"""
    source = _AKN.replace("<num>1</num>", "<num>(أ)</num>").replace(
        "<conclusions>", "<conclusions>" + table
    )
    slots = _extract_conclusions_lines(source)
    assert slots[:6] == ["الاسم", "الصفة", "نادر", "وزير الصحة", "باسم", "وزير الصحة"]
    assert len(slots) == 10
    for repeated in (0, 1, 2):
        titles = ["وزير الصحة"] * repeated + ["Health Minister"] * (2 - repeated)
        cells = ["Name", "Role", "Nadir", titles[0], "Basim", titles[1]]
        lines = [*cells, *TestPatch._LINES]
        xml = apply_translation_to_akn(
            source, [], [], target_language="English", conclusions_lines=lines
        )
        root = etree.fromstring(xml.encode())
        assert root.findtext(f".//{{{NS}}}num") == "(a)"
        assert _extract_conclusions_lines(xml) == lines
        retained = conclusions_source_retained(source, xml, "eng")
        assert retained == repeated
        findings = delivery_findings({"conclusions_source_retained": retained})
        assert [f.severity for f in findings] == (["advisory"] if repeated else [])
        closing = root.find(f".//{{{NS}}}conclusions")
        assert closing is not None
        nodes = _walk_text_block(closing)
        assert "".join(n.text for n in nodes if isinstance(n, InlineText)) == "\n\n".join(lines)
        (note,) = [n for n in nodes if isinstance(n, InlineNote)]
        assert note.children == [InlineText(text="هامش")]
        rows = _walk_table(closing[0]).rows
        assert rows[1].cells[1].akn_eid == "role"
        assert [
            "".join(n.text for n in c.content if isinstance(n, InlineText))
            for row in rows
            for c in row.cells
        ] == cells


def test_mixed_cell_reads_text_tails_nested_table_and_lifted_note_in_order() -> None:
    from codify.storage.documents import InlineNote, InlineText, _walk_table, _walk_text_block

    closing = etree.fromstring(
        f'<conclusions xmlns="{NS}"><table eId="amounts"><tr>'
        "<td>Subtotal<table><tr><td>12</td><td>34</td></tr></table>before tax</td>"
        '<td><p>Signed</p><authorialNote placement="bottom"><p>Note</p></authorialNote></td>'
        "</tr></table></conclusions>".encode()
    )
    first, second = _walk_table(closing[0]).rows[0].cells
    assert "".join(n.text for n in first.content if isinstance(n, InlineText)) == (
        "Subtotal\n\n12\n\n34\n\nbefore tax"
    )
    for nodes in (second.content, _walk_text_block(closing)):
        (note,) = [n for n in nodes if isinstance(n, InlineNote)]
        assert note.children == [InlineText(text="Note")]
        plain = "".join(n.text for n in nodes if isinstance(n, InlineText)).strip()
        assert plain.endswith("Signed") and "Note" not in plain
    assert _walk_text_block(closing) == [*first.content, InlineText(text="\n\n"), *second.content]


def test_repeated_cleanup_does_not_hide_a_retained_title() -> None:
    from codify.translate.audit import conclusions_source_retained

    source = _AKN.replace("نادر بن سالم", "****وزير الصحة****")
    target = apply_translation_to_akn(
        source,
        [],
        [],
        target_language="English",
        conclusions_lines=[*TestPatch._LINES[:2], "****وزير الصحة****", "Minister"],
    )
    assert conclusions_source_retained(source, target, "eng") == 1


def test_audit_reads_inline_cells_once_and_does_not_offer_note_paragraphs_as_slots() -> None:
    from codify.translate.audit import conclusions_source_retained

    for mixed in (
        "<p>هنا<authorialNote><p>إضافة</p></authorialNote></p>",
        '<table><tr><td><ref href="#art_1">المادة الأولى</ref></td></tr></table>',
        "<table><tr><td>هنا<authorialNote><p>إضافة</p></authorialNote></td></tr></table>",
    ):
        source = _AKN.replace("<conclusions>", "<conclusions>" + mixed)
        assert _extract_conclusions_lines(source) == _extract_conclusions_lines(_AKN)
        target = apply_translation_to_akn(
            source, [], [], target_language="English", conclusions_lines=TestPatch._LINES
        )
        assert mixed in target
        assert conclusions_source_retained(source, target, "eng") == 1


def test_indented_note_after_a_paragraph_does_not_start_a_new_paragraph() -> None:
    from codify.storage.documents import InlineNote, InlineText, _walk_table

    table = etree.fromstring(
        f'<table xmlns="{NS}" eId="sig"><tr><td><p>Signed</p>\n  '
        '<authorialNote placement="bottom"><p>Note</p></authorialNote>\n'
        "</td></tr></table>".encode()
    )
    assert _walk_table(table).rows[0].cells[0].content == [
        InlineText(text="Signed"),
        InlineNote(children=[InlineText(text="Note")]),
    ]


def test_audit_mixed_cell_reads_outer_runs_once_without_exposing_them_to_writes() -> None:
    from codify.translate.audit import conclusions_source_retained

    table = """<table><tr><td>المجموع<table>
<tr><td>ضريبة</td></tr></table>قبل الخصم</td></tr></table>"""
    source = _AKN.replace("<conclusions>", "<conclusions>" + table)
    assert _extract_conclusions_lines(source) == ["ضريبة", *_extract_conclusions_lines(_AKN)]
    target = apply_translation_to_akn(
        source, [], [], target_language="English", conclusions_lines=["Tax", *TestPatch._LINES]
    )
    assert conclusions_source_retained(source, target, "eng") == 2
    assert conclusions_source_retained(source, target.replace("Tax", "ضريبة"), "eng") == 3


def test_closing_money_is_protected_in_prompt_and_checked_before_write() -> None:
    import asyncio
    from unittest.mock import AsyncMock

    import pytest

    from codify.translate.translate import _translate_conclusions

    llm = AsyncMock()
    llm.chat.return_value = "[[0]] ⟨N000⟩ dollars\n[[1]] ⟨N001⟩ dinars"
    lines, _ = asyncio.run(
        _translate_conclusions(["١٠٠ دولار", "٥٠٬٠٠٠ دينار"], target_language="English", llm=llm)
    )
    prompt = llm.chat.call_args.args[0]
    assert "١٠٠" not in prompt and "⟨N000⟩ دولار" in prompt
    assert lines == ["100 dollars", "50,000 dinars"]
    source = _AKN.replace(
        "<conclusions>", "<conclusions><table><tr><td>١٠٠ دولار</td></tr></table>"
    )
    for bad in ("20 dollars", "100 100 dollars", "100.5 dollars", "⟨N000⟩ dollars"):
        with pytest.raises(ValueError, match="closing"):
            apply_translation_to_akn(
                source,
                [],
                [],
                target_language="English",
                conclusions_lines=[bad, *TestPatch._LINES],
            )


def test_rejected_closing_amounts_never_replace_source_values() -> None:
    import asyncio
    from unittest.mock import AsyncMock

    import pytest

    from codify.translate.translate import _translate_conclusions

    for reply in ("20 dollars", "⟨N000⟩ ⟨N000⟩ dollars", "⟨N001⟩ dollars", "⟨N000⟩0 dollars"):
        llm = AsyncMock()
        llm.chat.return_value = "[[0]] " + reply
        with pytest.raises(ValueError, match="closing"):
            asyncio.run(_translate_conclusions(["١٠٠ دولار"], target_language="English", llm=llm))


def test_closing_fallback_keeps_original_amount_and_date_prose_can_be_localised() -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from codify.translate.translate import _closing_inputs, _translate_conclusions

    source = _AKN.replace(
        "<conclusions>", "<conclusions><table><tr><td>١٠٠ دولار</td></tr></table>"
    )
    lines, protected = _closing_inputs(source)
    assert protected == {0}
    llm = AsyncMock()
    llm.chat.return_value = ""
    kept, flags = asyncio.run(
        _translate_conclusions(lines, target_language="English", llm=llm, protect_slots=protected)
    )
    assert flags and kept == lines
    llm.chat.return_value = "[[0]] ⟨N000⟩ dollars\n\n[[1]] 12 April 2004"
    target, _ = asyncio.run(
        _translate_conclusions(
            lines[:2], target_language="English", llm=llm, protect_slots=protected
        )
    )
    assert target == ["100 dollars", "12 April 2004"]


def test_closing_currency_forms_keep_each_amount_intact() -> None:
    import pytest

    from codify.translate.numeric_extract import closing_manifest, verify_closing_numbers
    from codify.translate.translate import _closing_inputs

    for token, wanted, bad in [
        ("٫٥ دولار", ".5", "5 dollars"),
        ("١ ٢٥٠ دولار", "1 250", "1 dollar and 250 dollars"),
        ("١\u202f٢٥٠٫٥٠ دولار", "1\u202f250.50", "1 and 250.50 dollars"),
        ("١٠٠ USD", "100", "20 USD"),
        ("$١٠٠", "100", "$20"),
        ("١٠٠ ﷼", "100", "20 ﷼"),
    ]:
        source = _AKN.replace("نادر بن سالم", "يدفع " + token)
        assert _closing_inputs(source)[1] == {2}
        manifest = closing_manifest(token, 0)
        assert [v.expected_target_surface for v in manifest.tokens] == [wanted]
        with pytest.raises(ValueError, match="closing"):
            verify_closing_numbers(token, bad)
        with pytest.raises(ValueError, match="closing"):
            apply_translation_to_akn(
                source,
                [],
                [],
                target_language="English",
                conclusions_lines=[*TestPatch._LINES[:2], bad, "Minister"],
            )
    assert _closing_inputs(_AKN.replace("نادر بن سالم", "27 APR 2023"))[1] == set()
    assert len(closing_manifest("USD 1 250", 0).tokens) == 1
    assert len(closing_manifest("1 250", 0).tokens) == 2
    assert len(closing_manifest("12 and 125 dollars", 0).tokens) == 2


def test_marker_cannot_disguise_an_arabic_echo_on_batch_or_retry() -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from codify.translate.translate import _translate_conclusions

    llm = AsyncMock()
    llm.chat.side_effect = ["[[0]] ⟨N000⟩ د.", "⟨N000⟩ د.", "⟨N000⟩ dollars"]
    result, _ = asyncio.run(
        _translate_conclusions(["١٠٠ دولار"], target_language="English", llm=llm)
    )
    assert result == ["100 dollars"]
    assert llm.chat.call_count == 3


def test_untranslated_amount_with_invisible_grouping_keeps_exact_xml_text() -> None:
    amount = "١٠٠\u200b٠٠٠ دولار"
    source = _AKN.replace(
        "<conclusions>", f"<conclusions><table><tr><td>{amount}</td></tr></table>"
    )
    target = apply_translation_to_akn(
        source, [], [], target_language="English", conclusions_lines=[amount, *TestPatch._LINES]
    )
    assert f"<td>{amount}</td>" in target


def test_currency_words_and_codes_do_not_claim_ordinary_date_labels() -> None:
    from codify.translate.numeric_extract import has_closing_money

    for line in ("DATED THE 27 APR 2023", "Gaza May 2023", "ON 01 DEC 2026", "ART 15"):
        assert not has_closing_money(line)
    for line in (
        "10 shillings",
        "25 SHILLINGS",
        "20 USD",
        "GBP 5",
        "٥ جنيه",
        "1 250 United States dollars",
    ):
        assert has_closing_money(line)


def test_grouped_values_are_verified_against_source_boundaries() -> None:
    import pytest

    from codify.translate.numeric_extract import verify_closing_numbers

    for target in ("1 250 United States dollars", "1\u00a0250 USD", "1 250 units of currency"):
        verify_closing_numbers("١ ٢٥٠ دولار", target)
    for target in ("1 dollar and 250 dollars", "1 250.5 dollars", "1 25 dollars", "1 250 250"):
        with pytest.raises(ValueError, match="closing"):
            verify_closing_numbers("١ ٢٥٠ دولار", target)


def test_closing_grouping_separators_survive_decode_and_reject_splits_and_merges() -> None:
    import pytest

    from codify.translate.numeric_extract import closing_manifest, verify_closing_numbers

    for s, value in [
        ("١٠٠\u200b٠٠٠ دولار", "100\u2009000"),
        ("CHF 100’000", "100’000"),
        ("100'000 USD", "100'000"),
    ]:
        manifest = closing_manifest(s, 0)
        assert [t.expected_target_surface for t in manifest.tokens] == [value]
        verify_closing_numbers(s, value + " dollars")
        with pytest.raises(ValueError, match="closing"):
            verify_closing_numbers(s, "100 dollars and 000 dollars")
    for sep in (" ", "\u00a0", "’", "\u200b"):
        with pytest.raises(ValueError, match="closing"):
            verify_closing_numbers("1 dollar and 250 dollars", f"1{sep}250 dollars")


def test_range_separator_and_spaced_unary_minus_have_different_meanings() -> None:
    import pytest

    from codify.translate.numeric_extract import closing_manifest, verify_closing_numbers

    for sep in ("-", " - ", "–", "−"):
        span = "١٠" + sep + "٢٠ دولار"
        assert [t.expected_target_surface for t in closing_manifest(span, 0).tokens] == ["10", "20"]
        verify_closing_numbers(span, "10 to 20 dollars")
        with pytest.raises(ValueError, match="closing"):
            verify_closing_numbers(span, "10 to -20 dollars")
    for sign in ("−\u00a0", "- ", "−"):
        amount = sign + "١٠٠ دولار"
        assert closing_manifest(amount, 0).tokens[0].expected_target_surface == "-100"
        verify_closing_numbers(amount, "-100 dollars")
        with pytest.raises(ValueError, match="closing"):
            verify_closing_numbers(amount, "100 dollars")


def test_scale_abbreviations_and_line_breaks_share_one_currency_context() -> None:
    from codify.translate.numeric_extract import closing_manifest, has_closing_money

    for suffix in ("ألف دولار", "ش.ج.", "ש״ח", "דולר", "د.أ.", "\nUSD", "\nدولار"):
        line = f"١ ٢٥٠ {suffix}"
        assert has_closing_money(line)
        assert len(closing_manifest(line, 0).tokens) == 1
    assert len(closing_manifest("1\n250 dollars", 0).tokens) == 2


def test_fraction_sign_parentheses_and_scale_in_closing_prose() -> None:
    import pytest

    from codify.translate.numeric_extract import (
        closing_manifest,
        decode_sentinels,
        encode_sentinels,
        has_closing_money,
        verify_closing_numbers,
    )
    from codify.translate.translate import _closing_inputs

    for source, marker, good, bad in [
        ("١/٢ دولار", "1/2", "1 / 2 dollars", "1 to 2 dollars"),
        ("١ ⁄ ٢ دولار", "1 ⁄ 2", "1/2 dollars", "1 and 2 dollars"),
        ("يدفع (١٠٠) دولار", "100", "Pay (100) dollars", "Pay (20) dollars"),
        ("الرصيد: -$١٠٠", "-$100", "Balance: $-100", "Balance: $100"),
        ("− USD ١ ٢٥٠", "-USD 1 250", "-1 250 USD", "USD 1 250"),
        ("١٠٠ ألف دولار", "100", "100 thousand dollars", "100 dollars"),
        ("(١٠٠ مليون) دينار", "100", "(100 million) dinars", "(100 billion) dinars"),
        ("$١٠٠ مليار", "100", "$100 billion", "$100"),
        ("١ ٢٥٠ دولار", "1 250", "1 250 dollars", "1 250 thousand dollars"),
    ]:
        assert has_closing_money(source)
        line = _AKN.replace("نادر بن سالم", source)
        assert _closing_inputs(line)[1] == {2}
        manifest = closing_manifest(source, 0)
        assert [t.expected_target_surface for t in manifest.tokens] == [marker]
        decoded, missing = decode_sentinels(encode_sentinels(source, manifest), manifest)
        assert not missing
        verify_closing_numbers(source, decoded)
        verify_closing_numbers(source, good)
        with pytest.raises(ValueError, match="closing"):
            verify_closing_numbers(source, bad)
        with pytest.raises(ValueError, match="closing"):
            apply_translation_to_akn(
                line,
                [],
                [],
                target_language="English",
                conclusions_lines=[*TestPatch._LINES[:2], bad, "Minister"],
            )
    assert not has_closing_money("صدر في (١٢/٤/٢٠٠٤)")
