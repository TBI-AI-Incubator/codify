"""Manifest validation + deliverable packaging."""

import io
import zipfile

import pytest

from codify.deliverable import DeliverableManifest, LawArtifacts, build_deliverable


def test_manifest_parses_and_strips_trailing_slash() -> None:
    m = DeliverableManifest.from_yaml(
        "jurisdiction_code: xz\nsource_language: ara\ntarget_languages: [en]\n"
        "laws:\n  - {filename: a.pdf, frbr_work_uri: /akn/xz/act/2005/1/}\n"
    )
    assert m.jurisdiction_code == "xz"
    assert m.laws[0].frbr_work_uri == "/akn/xz/act/2005/1"  # slash stripped
    assert m.include_blocking is False  # off by default


def test_manifest_include_blocking_opt_in() -> None:
    m = DeliverableManifest.from_yaml(
        "jurisdiction_code: xz\nsource_language: ara\ntarget_languages: [en]\n"
        "include_blocking: true\n"
        "laws:\n  - {filename: a.pdf, frbr_work_uri: /akn/xz/act/2005/1}\n"
    )
    assert m.include_blocking is True


@pytest.mark.parametrize(
    "bad",
    [
        "jurisdiction_code: xz\nsource_language: ara\nlaws: []\n",  # empty
        # duplicate filename
        "jurisdiction_code: xz\nsource_language: ara\nlaws:\n"
        "  - {filename: a.pdf, frbr_work_uri: /akn/xz/1}\n"
        "  - {filename: a.pdf, frbr_work_uri: /akn/xz/2}\n",
        # not an /akn/ uri
        "jurisdiction_code: xz\nsource_language: ara\nlaws:\n"
        "  - {filename: a.pdf, frbr_work_uri: xz/act/1}\n",
        # unknown field (extra=forbid)
        "jurisdiction_code: xz\nsource_language: ara\nbogus: 1\nlaws:\n"
        "  - {filename: a.pdf, frbr_work_uri: /akn/xz/1}\n",
        # target language equals source (no-op translation)
        "jurisdiction_code: xz\nsource_language: ara\ntarget_languages: [ara]\nlaws:\n"
        "  - {filename: a.pdf, frbr_work_uri: /akn/xz/1}\n",
        # duplicate target languages
        "jurisdiction_code: xz\nsource_language: ara\ntarget_languages: [en, en]\nlaws:\n"
        "  - {filename: a.pdf, frbr_work_uri: /akn/xz/1}\n",
    ],
)
def test_manifest_rejects_bad_input(bad: str) -> None:
    with pytest.raises(ValueError):
        DeliverableManifest.from_yaml(bad)


def test_packager_txt_decodes_entities() -> None:
    # regex tag-stripping would leave &amp; encoded; real text extraction decodes it
    laws = [
        LawArtifacts(
            "/akn/xz/act/2005/1", "clean", akn_by_lang={"ara": "<akn><p>A &amp; B</p></akn>"}
        )
    ]
    zip_bytes, _ = build_deliverable(
        jurisdiction_code="xz",
        source_language="ara",
        target_languages=[],
        laws=laws,
        codify_version="test",
    )
    txt = zipfile.ZipFile(io.BytesIO(zip_bytes)).read("txt/xz-act-2005-1.ara.txt").decode("utf-8")
    assert txt == "A & B"


def test_packager_excludes_ungraded_via_allowlist() -> None:
    # a grade outside the shippable allow-list must not reach the body even with content
    laws = [LawArtifacts("/akn/xz/act/2005/1", "ungraded", akn_by_lang={"ara": "<akn/>"})]
    zip_bytes, report = build_deliverable(
        jurisdiction_code="xz",
        source_language="ara",
        target_languages=[],
        laws=laws,
        codify_version="test",
    )
    names = set(zipfile.ZipFile(io.BytesIO(zip_bytes)).namelist())
    assert not any("2005-1" in n for n in names), "ungraded must be excluded from body"
    assert "/akn/xz/act/2005/1" in report  # but still named


def _names(zip_bytes: bytes) -> set[str]:
    return set(zipfile.ZipFile(io.BytesIO(zip_bytes)).namelist())


def test_manifest_carries_provenance() -> None:
    m = DeliverableManifest.from_yaml(
        "jurisdiction_code: xz\nsource_language: ara\nlaws:\n"
        "  - {filename: a.pdf, frbr_work_uri: /akn/xz/act/2005/1, "
        "source_id: C06-089, source_doctype: qanun}\n"
    )
    assert m.laws[0].source_id == "C06-089"
    assert m.laws[0].source_doctype == "qanun"


def test_packager_assembles_body_and_reports() -> None:
    laws = [
        LawArtifacts(
            "/akn/xz/act/decree-law/2031/12",
            "clean",
            source_id="C21-198",
            source_doctype="qarar_bi_qanun",
            akn_by_lang={"ara": "<akn><p>نص</p></akn>", "en": "<akn><p>text</p></akn>"},
            pdf_by_lang={"ara": b"%PDF-1.4 a"},
        ),
    ]
    zip_bytes, report = build_deliverable(
        jurisdiction_code="xz",
        source_language="ara",
        target_languages=["en"],
        laws=laws,
        codify_version="test",
    )
    names = _names(zip_bytes)
    assert "akn/xz-act-decree-law-2031-12.ara.xml" in names
    assert "akn/xz-act-decree-law-2031-12.en.xml" in names
    assert "txt/xz-act-decree-law-2031-12.ara.txt" in names
    assert "pdf/xz-act-decree-law-2031-12.ara.pdf" in names
    assert {"README.txt", "quality-report.txt", "manifest.txt"} <= names
    assert report.startswith("---")  # YAML frontmatter for machine parsing
    assert "clean: 1" in report
    assert "C21-198" in report and "qarar_bi_qanun" in report  # provenance surfaced
    # txt is the tag-stripped plain text, not the raw AKN
    txt = zipfile.ZipFile(io.BytesIO(zip_bytes)).read("txt/xz-act-decree-law-2031-12.ara.txt")
    assert txt.decode("utf-8").strip() == "نص"


def test_packager_reports_translation_grade_and_review_findings() -> None:
    laws = [
        LawArtifacts(
            "/akn/xz/act/2024/22",
            "clean",
            translation_grade="C",
            review_findings=["missing monetary amounts under ['art_26']"],
            akn_by_lang={"ara": "<akn/>", "en": "<akn/>"},
        ),
    ]
    _, report = build_deliverable(
        jurisdiction_code="xz",
        source_language="ara",
        target_languages=["en"],
        laws=laws,
        codify_version="test",
    )
    assert "| translation | review |" in report  # columns present
    assert "translation_grades:" in report and "C: 1" in report  # histogram
    assert "review_required: 1" in report
    assert "missing monetary amounts under ['art_26']" in report  # named per law


def test_review_required_counts_grade_c_and_blocking_without_delivery_rows() -> None:
    # A C-grade law whose C came from the composite rubric (no review-tier
    # delivery row) and a blocking-structure law both count as review-required.
    laws = [
        LawArtifacts(
            "/akn/xz/act/2024/1", "clean", translation_grade="C", akn_by_lang={"ara": "<akn/>"}
        ),
        LawArtifacts("/akn/xz/act/2024/2", "blocking", akn_by_lang={"ara": "<akn/>"}),
        LawArtifacts(
            "/akn/xz/act/2024/3", "clean", translation_grade="A", akn_by_lang={"ara": "<akn/>"}
        ),
    ]
    _, report = build_deliverable(
        jurisdiction_code="xz",
        source_language="ara",
        target_languages=["en"],
        laws=laws,
        codify_version="test",
    )
    assert "review_required: 2" in report  # the C law + the blocking law, not the A


def test_packager_include_blocking_ships_blocking_law_body() -> None:
    # With the opt-in, a blocking-structural law that was translated must reach
    # the body (not just the report), else the toggle burns compute for nothing.
    laws = [
        LawArtifacts("/akn/xz/act/2027/9", "blocking", akn_by_lang={"ara": "<akn><p>x</p></akn>"}),
    ]
    zip_bytes, report = build_deliverable(
        jurisdiction_code="xz",
        source_language="ara",
        target_languages=[],
        laws=laws,
        codify_version="test",
        include_blocking=True,
    )
    names = _names(zip_bytes)
    assert any("2027-9" in n for n in names), "include_blocking must ship the blocking law body"
    # default (off) still excludes it, the existing gate
    zip_off, _ = build_deliverable(
        jurisdiction_code="xz",
        source_language="ara",
        target_languages=[],
        laws=laws,
        codify_version="test",
    )
    assert not any("2027-9" in n for n in _names(zip_off))


def test_packager_readme_notes_pdf_omitted_when_render_off() -> None:
    laws = [LawArtifacts("/akn/xz/act/2024/9", "clean", akn_by_lang={"ara": "<akn/>"})]
    zip_bytes, _ = build_deliverable(
        jurisdiction_code="xz",
        source_language="ara",
        target_languages=[],
        laws=laws,
        codify_version="test",
        render_pdf=False,
    )
    readme = zipfile.ZipFile(io.BytesIO(zip_bytes)).read("README.txt").decode("utf-8")
    assert "pdf/ omitted" in readme
    assert "rendered PDF, one file per law" not in readme


def test_packager_excludes_blocking_from_body_but_names_it() -> None:
    laws = [
        LawArtifacts("/akn/xz/act/2031/12", "clean", akn_by_lang={"ara": "<akn/>"}),
        LawArtifacts("/akn/xz/act/2027/9", "blocking", akn_by_lang={"ara": "<akn/>"}),
        LawArtifacts("/akn/xz/act/2005/1", "failed", akn_by_lang={"ara": "<akn/>"}),
    ]
    zip_bytes, report = build_deliverable(
        jurisdiction_code="xz",
        source_language="ara",
        target_languages=[],
        laws=laws,
        codify_version="test",
    )
    names = _names(zip_bytes)
    assert any("2031-12" in n for n in names), "clean law must be in the body"
    assert not any("2027-9" in n for n in names), "blocking law excluded from body"
    assert not any("2005-1" in n for n in names), "failed law excluded from body"
    # still named in the report + manifest
    assert "/akn/xz/act/2027/9" in report
    assert "blocking: 1" in report and "failed: 1" in report


def _packaged_pair(xml: str) -> tuple[bytes, str]:
    archive, _ = build_deliverable(
        jurisdiction_code="xz",
        source_language="ara",
        target_languages=[],
        laws=[LawArtifacts("/akn/xz/act/2030/4", akn_by_lang={"ara": xml})],
        codify_version="test",
    )
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        return z.read("akn/xz-act-2030-4.ara.xml"), z.read("txt/xz-act-2030-4.ara.txt").decode()


def test_text_boundaries_keep_inline_punctuation_and_original_xml() -> None:
    xml = """<akomaNtoso xmlns="http://docs.oasis-open.org/legaldocml/ns/akn/3.0">
      <act><meta><proprietary><p>operator only</p></proprietary></meta>
      <preface><p>Example &amp; schedule</p></preface>
      <body><article><num>7.</num><heading>الشروط</heading>
        <content><p>وفقاً ل<ref>لمادة</ref> (<b>٣</b>)، يحدّد المبلغ.</p>
        <p>See <ref>8</ref>(2), <ref>9</ref> <ref>10</ref>.<br/>Next.</p></content>
        <point><num>(a)</num><content><p>re<i>use</i><!-- hidden -->d.</p></content></point>
      </article><article><num>8.</num><content><p>Last.</p></content></article></body>
      <attachments><attachment><doc><meta><p>internal note</p></meta>
        <mainBody><p>Annex</p></mainBody></doc></attachment></attachments>
      </act></akomaNtoso>"""
    raw, txt = _packaged_pair(xml)
    assert raw == xml.encode()
    assert txt.splitlines() == [
        "Example & schedule",
        "7.",
        "الشروط",
        "وفقاً للمادة (٣)، يحدّد المبلغ.",
        "See 8(2), 9 10.",
        "Next.",
        "(a)",
        "reused.",
        "8.",
        "Last.",
        "Annex",
    ]


def test_text_retains_empty_table_fields_and_does_not_split_rows() -> None:
    xml = """<akn><table>
        <tr><th/><th><p>الحقل</p></th><th/><th>Rate</th></tr>
        <tr><td>1</td><td><p>two</p><p>lines</p></td><td/><td>٣<b>٬</b>٢١٠</td></tr>
        <tr><td><p>2</p></td><td>tail</td><td> </td><td/></tr>
    </table></akn>"""
    raw, txt = _packaged_pair(xml)
    assert raw == xml.encode()
    assert [row.split("\t") for row in txt.split("\n")] == [
        ["", "الحقل", "", "Rate"],
        ["1", "two / lines", "", "٣٬٢١٠"],
        ["2", "tail", "", ""],
    ]


def test_text_handles_legacy_fragments_without_disclosing_metadata() -> None:
    _, txt = _packaged_pair("<meta>internal</meta><p>\u200fA\u00a0B</p><p>C &amp; D</p>")
    assert txt == "\u200fA\u00a0B\nC & D"
    assert _packaged_pair("Only text")[1] == "Only text"


@pytest.mark.parametrize(
    "xml",
    [
        "<act><meta>internal</meta><p>partial</act>",
        '<!DOCTYPE act [<!ENTITY x "internal">]><act><p>&x;</p></act>',
    ],
)
def test_text_cannot_silently_ship_partial_content(xml: str) -> None:
    raw, txt = _packaged_pair(xml)
    assert raw == xml.encode()
    assert "unavailable" in txt and "internal" not in txt and "partial" not in txt


def test_adjacent_contents_entries_keep_their_boundaries_and_inline_spacing() -> None:
    xml = (
        "<akn>Contents<toc><tocItem>I General</tocItem>"
        "<tocItem>II <ref>Scope</ref>.</tocItem></toc>Start</akn>"
    )
    assert _packaged_pair(xml)[1] == "Contents\nI General\nII Scope.\nStart"


@pytest.mark.parametrize("text", ["Research & Development", "A < B", "A < B\nC & D", "Rate <5%"])
def test_legacy_literal_text_is_not_parsed_as_markup(text: str) -> None:
    assert _packaged_pair(text)[1] == text


@pytest.mark.parametrize("text", ["Intro <meta>internal", "Title & <x:meta>internal</x:meta>"])
def test_literal_fallback_cannot_expose_malformed_metadata(text: str) -> None:
    txt = _packaged_pair(text)[1]
    assert "unavailable" in txt and "internal" not in txt


def test_inline_note_paragraphs_remain_in_the_sentence() -> None:
    xml = (
        '<akn xmlns="http://docs.oasis-open.org/legaldocml/ns/akn/3.0">'
        "<p>Recital (<authorialNote><p>see <ref>OJ L 1</ref></p></authorialNote>) applies.</p>"
        "<p>Note (<authorialNote><p>one</p><p>two</p></authorialNote>).</p>"
        "<p>Text<authorialNote> in prose </authorialNote>continues.</p></akn>"
    )
    raw, txt = _packaged_pair(xml)
    assert raw == xml.encode()
    assert txt == "Recital (see OJ L 1) applies.\nNote (one two).\nText in prose continues."


def test_fragment_fallback_keeps_lifted_notes_separate_and_other_notes_inline() -> None:
    xml = (
        "<p>First (<authorialNote><p>in prose</p></authorialNote>).</p>"
        '<p>Second.<authorialNote placement="bottom"><p>Footnote.</p></authorialNote>Tail.</p>'
    )
    assert _packaged_pair(xml)[1] == "First (in prose).\nSecond.\nFootnote.\nTail."


def test_inline_note_retains_spaces_on_either_side_of_a_paragraph() -> None:
    xml = (
        "<p>Text<authorialNote><p> in prose </p></authorialNote>continues.</p>"
        "<p>A<authorialNote><p><i> first</i></p><p>second </p></authorialNote>B.</p>"
        "<p>Text (<authorialNote>\n  <p>one</p>\n  <p>two</p>\n</authorialNote>).</p>"
    )
    assert _packaged_pair(xml)[1] == "Text in prose continues.\nA first second B.\nText (one two)."


def test_foreign_blocks_and_their_html_paragraphs_stay_separate() -> None:
    xml = (
        '<content xmlns:h="http://www.w3.org/1999/xhtml">'
        "Intro<foreign><h:div>Rate <h:i>A</h:i>.</h:div><h:div>Rate B.</h:div></foreign>"
        "<foreign><h:span>Schedule</h:span></foreign>End</content>"
    )
    assert _packaged_pair(xml)[1] == "Intro\nRate A.\nRate B.\nSchedule\nEnd"


def test_table_inside_a_paragraph_wrapped_note_keeps_rows_and_empty_cells() -> None:
    xml = (
        "<p>See<authorialNote><p>Rates</p><table>"
        "<tr><th>A</th><th>B</th><th>C</th></tr>"
        "<tr><td>1</td><td/><td>5</td></tr>"
        "</table><p>per day</p></authorialNote>below.</p>"
    )
    assert _packaged_pair(xml)[1] == "See\nRates\nA\tB\tC\n1\t\t5\nper day\nbelow."


def test_in_sentence_signatures_keep_their_punctuation() -> None:
    xml = "<conclusions><p>Signed by <signature>J. Doe</signature>, President.</p></conclusions>"
    assert _packaged_pair(xml)[1] == "Signed by J. Doe, President."


def test_lifted_note_nested_in_an_inline_note_retains_its_boundaries() -> None:
    xml = (
        "<p>Intro<authorialNote><p>First"
        '<authorialNote placement="bottom"><p>Source</p></authorialNote>'
        "Second</p></authorialNote>End</p>"
    )
    assert _packaged_pair(xml)[1] == "Intro\nFirst\nSource\nSecond\nEnd"


def test_note_with_explicit_break_and_list_is_not_folded_to_a_sentence() -> None:
    xml = (
        "<p>Start<authorialNote><p>Terms<br/>apply</p>"
        "<blockList><item><p>One</p></item><item><p>Two</p></item></blockList>"
        "</authorialNote>End</p>"
    )
    assert _packaged_pair(xml)[1] == "Start\nTerms\napply\nOne\nTwo\nEnd"


def test_foreign_html_headings_keep_boundaries() -> None:
    xml = '<foreign xmlns:h="http://www.w3.org/1999/xhtml"><h:h1>A</h:h1><h:h2>B</h:h2></foreign>'
    assert _packaged_pair(xml)[1] == "A\nB"


def test_html_block_boundaries_inside_foreign_content() -> None:
    xml = (
        '<foreign xmlns:h="http://www.w3.org/1999/xhtml">'
        "<h:blockquote>Quoted</h:blockquote><h:dl>"
        "<h:dt>Item <h:b>A</h:b></h:dt><h:dd>First amount</h:dd>"
        "<h:dt>Item B</h:dt><h:dd>Second amount</h:dd></h:dl></foreign>"
    )
    assert _packaged_pair(xml)[1] == "Quoted\nItem A\nFirst amount\nItem B\nSecond amount"
