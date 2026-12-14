"""Invented transcriptions and AKN fragments for the offline Arabic audit."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from lxml import etree

from codify.akn._schema import AKN_NS
from codify.quality.arabic_retention import Loss, Report, audit_arabic_retention


def _article(number: str, body: str) -> str:
    return (
        f'<article eId="art_{number}"><num>{number}</num><content><p>{body}</p></content></article>'
    )


def _xml(articles: str, tail: str = "") -> str:
    return f'<akomaNtoso xmlns="{AKN_NS}"><act><body>{articles}</body>{tail}</act></akomaNtoso>'


def _audit(source: str, articles: str, tail: str = "") -> Report:
    return audit_arabic_retention(source, _xml(articles, tail), jurisdiction="xz")


def test_rates_keep_their_values_and_numbers_keep_their_multiplicity() -> None:
    report = _audit(
        "مادة (١)\nالنسبة (٥٫٥)٪ ومدتها ٣ أو ٣ أيام.\nمادة (٢)\nالمهلة ١ يوم.",
        _article("1", "النسبة 5.5 ومدتها 3 أيام.") + _article("2", "المهلة 1 يوم. 3 و5.5%"),
    )
    assert report.compared == 2
    assert report.losses == [
        Loss("1", "art_1", "percentage", "5.5", 1, 0),
        Loss("1", "art_1", "number", "3", 2, 1),
    ]


def test_inline_markup_and_digit_variants_do_not_invent_a_loss() -> None:
    report = _audit(
        "مادة (۳)\nوَلَا يجوز تجاوز ٪١٢ في ٢ و٣.",
        _article("٣", "لا يجوز تجاوز <b>1</b>2% في 2</p><p>3."),
    )
    assert report.compared == 1
    assert not report.losses


def test_negation_and_number_are_local_to_an_article() -> None:
    report = _audit(
        "مادة (٤)\nلا يجوز تجاوز ٤ ولا يجوز التمديد.\nمادة (٥)\nطلب جديد.",
        _article("4", 'لا يجوز التمديد.<authorialNote placement="bottom">لا 4</authorialNote>')
        + _article("5", "لا يجوز تجاوز 4."),
    )
    assert report.losses == [
        Loss("4", "art_4", "number", "4", 1, 0),
        Loss("4", "art_4", "negation", "لا", 2, 1),
    ]


def test_missing_and_empty_articles_cannot_hide_in_quotes_or_annexes() -> None:
    report = _audit(
        "مادة (1)\nالنص.\nمادة (2)\nينتهي العقد.\nمادة (3)\nتنتهي الرخصة."
        "\nمادة (4)\nتجدد الرخصة.\nملحق (1)\nمادة (1)\nجدول.",
        _article("1", "<quotedStructure>" + _article("2", "ينتهي العقد.") + "</quotedStructure>")
        + _article("3", ""),
        "<attachments><attachment><doc><mainBody>"
        + _article("4", "تجدد الرخصة.")
        + "</mainBody></doc></attachment></attachments>",
    )
    assert report.source_articles == 4
    assert report.missing_articles == ["2", "4"]
    assert report.empty_articles == ["3"]
    assert report.compared == 1


@pytest.mark.parametrize("name", ["schedule", "annex", "attachment"])
def test_inline_annex_does_not_supply_or_duplicate_body_articles(name: str) -> None:
    body = _article("1", "النص.")
    appendix = _article("1", "الجدول.") + _article("2", "المبلغ.")
    report = _audit(
        "مادة (1)\nالنص.\nمادة (2)\nالمبلغ.",
        body + f'<hcontainer name="{name}">{appendix}</hcontainer>',
    )
    assert report.compared == 1
    assert report.missing_articles == ["2"]
    assert not report.ambiguous


def test_repeated_numbers_abstain_on_either_side() -> None:
    report = _audit(
        "مادة (1)\nنص ٩.\nمادة (1)\nنص ٥.\nمادة (2)\nنص ٣.",
        _article("1", "نص.") + _article("2", "نص.") + _article("٢", "نص."),
    )
    assert report.ambiguous == ["1", "2"]
    assert report.compared == 0
    assert not report.losses


def test_no_source_markers_means_no_comparison() -> None:
    report = _audit("نص بلا ترقيم.", _article("1", "نص."))
    assert report.compared == report.source_articles == 0


def test_malformed_input_cannot_return_an_empty_report() -> None:
    with pytest.raises(etree.XMLSyntaxError):
        audit_arabic_retention("مادة (1)", "<broken>", jurisdiction="xz")
    with pytest.raises(ValueError, match="body"):
        audit_arabic_retention("مادة (1)", "<act/>", jurisdiction="xz")


def test_cli_prints_json_without_changing_its_inputs(tmp_path: Path) -> None:
    source = tmp_path / "source.txt"
    xml = tmp_path / "final.akn.xml"
    source.write_text("مادة (1)\nلم يرد طلب.", encoding="utf-8")
    xml.write_text(_xml(_article("1", "يرد طلب.")), encoding="utf-8")
    before = [f.read_bytes() for f in (source, xml)]
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "codify.quality.arabic_retention",
            source,
            xml,
            "--jurisdiction",
            "xz",
        ],
        capture_output=True,
        check=True,
        text=True,
    )
    assert json.loads(proc.stdout)["losses"][0]["token"] == "لم"
    assert before == [f.read_bytes() for f in (source, xml)]


def test_empty_source_and_heading_only_target_do_not_count_as_compared() -> None:
    report = _audit(
        "مادة (1)\nمادة (2)\nالرسوم\nتعفى المدارس.",
        _article("1", "نص.")
        + "<article><num>٢</num><heading>الرسوم</heading><content><p/></content></article>",
    )
    assert report.empty_source == ["1"]
    assert report.empty_articles == ["2"]
    assert report.compared == 0


def test_reject_a_declared_translation() -> None:
    metadata = (
        '<meta><identification><FRBRExpression><FRBRlanguage language="eng"/>'
        "</FRBRExpression></identification></meta>"
    )
    xml = _xml(_article("1", "Permitted.")).replace("<body>", metadata + "<body>")
    with pytest.raises(ValueError, match="Arabic"):
        audit_arabic_retention("مادة (1)\nلا يجوز.", xml, jurisdiction="xz")


def test_percent_sign_next_to_a_number_does_not_attach_to_a_distant_cell() -> None:
    report = _audit(
        "مادة (1)\nالقيم ٢٠ ٪٥ و١٥٪ ١٢.",
        _article("1", "القيم 20 5 و15% 12."),
    )
    assert report.losses == [Loss("1", "art_1", "percentage", "5", 1, 0)]


@pytest.mark.parametrize("values", ["(20) %5", "20 %( 5 )", "20 %5", "(20) %(5)"])
def test_rate_prefers_the_attached_value(values: str) -> None:
    report = _audit(f"مادة (1)\nالقيم {values}.", _article("1", "القيم 20 5."))
    assert report.losses == [Loss("1", "art_1", "percentage", "5", 1, 0)]


@pytest.mark.parametrize("values", ["20%5", "20 % 5", "(20) % (5)"])
def test_unassigned_sign_is_reported_without_guessing(values: str) -> None:
    report = _audit(f"مادة (1)\nالقيم {values}.", _article("1", "القيم 20 5."))
    assert report.ambiguous_rates == ["1"]
    assert not report.losses


@pytest.mark.parametrize("values", ["%5%10", "5%10%", "5% 10%", "٪٥ ٪١٠"])
def test_consecutive_rates_keep_both_signs(values: str) -> None:
    report = _audit(f"مادة (1)\nالقيم {values}.", _article("1", "القيم 5 10."))
    assert [loss.token for loss in report.losses] == ["5", "10"]
    assert not report.ambiguous_rates


def test_duplicate_markers_after_the_signature_cannot_mask_a_body_loss() -> None:
    report = _audit(
        "مادة (1)\nلا يجوز الطلب.\nصدر بمدينة النور.\nملحق (1)\n"
        "مادة (1)\nالجدول الأول.\nمادة (1)\nالجدول الثاني.",
        _article("1", "يجوز الطلب."),
    )
    assert report.ambiguous == []
    assert report.losses == [Loss("1", "art_1", "negation", "لا", 1, 0)]


def test_dropped_duplicate_still_bounds_the_previous_article() -> None:
    report = _audit(
        "مادة (1)\nنص.\nمادة (2)\nلا يقبل الطلب بعد ٧ أيام.\nمادة (2)\nنص إضافي.\nمادة (3)\nنص.",
        _article("1", "نص.") + _article("2", "نص إضافي.") + _article("3", "نص."),
    )
    assert report.ambiguous == ["2"]
    assert report.compared == 2
    assert not report.losses


def test_fallback_heading_excludes_the_label_but_keeps_the_first_body_word() -> None:
    report = _audit(
        "الرسوم\n١ - لا تسدد الرسوم.\nالنشر\n٢ - ينشر القرار.\nالنفاذ\n٣ - يعمل به.",
        _article("1", "تسدد الرسوم.") + _article("2", "ينشر القرار.") + _article("3", "يعمل به."),
    )
    assert report.compared == 3
    assert report.losses == [Loss("1", "art_1", "negation", "لا", 1, 0)]


def test_subdivision_labels_alone_do_not_satisfy_body_presence() -> None:
    report = _audit(
        "مادة (1)\n(1) نطاق التطبيق\nتسري القواعد على الجميع.",
        "<article><num>1</num><paragraph><num>(1)</num><heading>نطاق التطبيق</heading>"
        "<content><p/></content></paragraph></article>",
    )
    assert report.empty_articles == ["1"]
    assert report.compared == 0


def test_prepositional_forms_preserve_the_negation_token() -> None:
    report = _audit(
        "مادة (1)\nبلا إذن وبغير ترخيص وبدون رسوم.\nمادة (2)\nبلا إذن وبدون رسوم.",
        _article("1", "بإذن وترخيص ورسوم.") + _article("2", "لا إذن ودون رسوم."),
    )
    assert report.compared == 2
    assert report.losses == [
        Loss("1", "art_1", "negation", word, 1, 0) for word in ("لا", "غير", "دون")
    ]


@pytest.mark.parametrize("heading", ["غير الملزم", "الملزم"])
def test_fallback_heading_tokens_belong_to_their_own_article(heading: str) -> None:
    report = _audit(
        "الرسوم\n١ - تسدد الرسوم.\nغير الملزم\n٢ - ينشر القرار.\nالنفاذ\n٣ - يعمل به.",
        _article("1", "تسدد الرسوم.")
        + f'<article eId="art_2"><num>2</num><heading>{heading}</heading>'
        + "<content><p>ينشر القرار.</p></content></article>"
        + _article("3", "يعمل به."),
    )
    assert report.compared == 3
    expected = [] if heading == "غير الملزم" else [Loss("2", "art_2", "negation", "غير", 1, 0)]
    assert report.losses == expected
