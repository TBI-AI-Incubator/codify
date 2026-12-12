"""Invented clauses exercise a contradiction even when every number survives."""

from typing import Any

import pytest

from codify.akn import AKN_NS
from codify.translate.audit import audit_translation
from codify.translate.delivery import delivery_findings, has_review
from codify.translate.english_amounts import amount_conflicts
from codify.translate.quality_grade import translation_quality_grade


def _audit(*paragraphs: str, language: str = "eng", **kwargs: Any) -> dict[str, Any]:
    content = "".join(f"<p>{p}</p>" for p in paragraphs)
    xml = (
        f'<akomaNtoso xmlns="{AKN_NS}"><act><body>'
        '<article eId="art_9"><paragraph eId="art_9__para_2">'
        f"<content>{content}</content></paragraph></article></body></act></akomaNtoso>"
    )
    audit = audit_translation(
        "source", "target", {}, translated_akn_xml=xml, target_language=language, **kwargs
    )
    audit.update(notes_status="complete", units_total=1)
    return audit


def test_inverted_range_preserves_every_token_but_needs_review() -> None:
    audit = _audit(
        "Grant of not less than (9,500) US dollars and not more than (2,000) US dollars.",
        language="English",
        source_money_surfaces_by_eid={"art_9__para_2": ["2,000", "9,500"]},
        sentinels_expected=2,
    )
    assert audit["numeric_slot_recall"] == 1
    assert not audit["money_missing_by_eid"] and not audit["money_duplicated_by_eid"]
    assert audit["english_amounts_checked"]
    assert list(audit["money_inverted_by_eid"]) == ["art_9__para_2"]
    grade = translation_quality_grade(audit)
    assert grade.grade == "C" and "art_9__para_2" in grade.reason
    findings = delivery_findings(audit)
    assert has_review(findings)
    assert [(f.eid, f.category) for f in findings] == [("art_9__para_2", "money_inverted")]


def test_digit_word_conflict_without_any_manifest_or_range() -> None:
    audit = _audit("Deposit of 610 (sixteen euros).", language="en-GB")
    assert translation_quality_grade(audit).grade == "C"
    assert audit["money_word_conflicts_by_eid"] == {"art_9__para_2": ["610 (sixteen euros)"]}
    findings = delivery_findings(audit)
    assert has_review(findings)
    assert [(f.category, f.eid) for f in findings] == [("money_word_conflict", "art_9__para_2")]


@pytest.mark.parametrize(
    "clause",
    [
        "Not less than 925 (six euros) and not exceeding 6 (nine hundred and twenty-five euros)",
        "Not less than (925) six dollars and not exceeding (6) nine hundred twenty five dollars",
        "Not less than 925 (six) dinars and not more than 6 (nine hundred and twenty-five) dinars",
    ],
)
def test_displaced_numbers_report_both_conflicts_and_the_range(clause: str) -> None:
    inverted, conflicts = amount_conflicts(clause)
    assert len(inverted) == 1 and len(conflicts) == 2


@pytest.mark.parametrize(
    "clause",
    [
        "Not less than 12 Jordanian dinars and not exceeding 3 Jordanian dinars",
        "At least 20 USD but at most 8 U.S. dollars",
        "At least 24 euros per hour but at most 10 euros an hour",
        "At least 24 euros/day but at most 10 euros a day",
        "At least 2٬325 euros, but at most 1 euro",
    ],
)
def test_explicit_same_currency_bounds(clause: str) -> None:
    assert amount_conflicts(clause) == ([clause.lower()], [])


@pytest.mark.parametrize(
    "clause",
    [
        "Not less than 12 Jordanian dinars and not exceeding 3 Kuwaiti dinars",
        "Not less than 12 dollars and not exceeding 3 euros",
        "Not less than six months and not exceeding 3 years",
        "Not less than 6 months and not exceeding 3 years",
        "Not less than 18 dollars and not exceeding 7 dollars per hour",
        "Not less than 18 dollars and not exceeding 7 dollars an hour",
        "Not less than 18 dollars and not exceeding 7 dollars a day",
        "Not less than 18 dollars and not exceeding 7 dollars per parcel",
        "Not less than 18 dollars a day and not exceeding 7 dollars",
        "Not less than 18 dollars an hour and not exceeding 7 dollars a day",
        "Not less than 8 dollars per year and not more than 2 dollars per week",
        "Not less than 8 dollars and not more than 8 dollars",
        "Not less than 7 dinars. A second fee not exceeding 3 dinars.",
        "Not less than 0.65 euros and not exceeding 1 euro",
        "Not less than 3 euros and not exceeding 1.5 million euros",
        "Not less than (3) thousand dollars and not exceeding (5) thousand dollars",
        "2,001,056 (two million one thousand and fifty-six) US dollars",
        "7 (seven seven dollars)",
        "17.02 (seventeen euros)",
        "(3) Twenty euros per person.",
        "9" * 5000 + " (five dollars)",
    ],
)
def test_do_not_infer_equivalence_or_pair_unrelated_amounts(clause: str) -> None:
    assert amount_conflicts(clause) == ([], [])


@pytest.mark.parametrize("rate", [" per hour", " an hour", " a day", "/day", " per parcel"])
def test_rate_does_not_hide_an_explicit_digit_word_conflict(rate: str) -> None:
    audit = _audit(f"Charge of 610 (sixteen euros){rate}.")
    assert translation_quality_grade(audit).grade == "C"
    assert [(f.category, f.severity) for f in delivery_findings(audit)] == [
        ("money_word_conflict", "review")
    ]


def test_never_join_adjacent_paragraphs_to_infer_a_range() -> None:
    audit = _audit("Not less than 15 euros", "and not more than 2 euros")
    assert audit["english_amounts_checked"]
    assert not delivery_findings(audit)


def test_other_languages_and_unparsed_targets_are_unchecked() -> None:
    for audit in (
        _audit("Not less than 15 euros and not more than 2 euros", language="fr"),
        audit_translation("source", "plain text", {}, target_language="en"),
    ):
        assert audit["english_amounts_checked"] is False
        assert not audit["money_inverted_by_eid"]


def test_zero_recall_is_a_failure_even_when_the_grade_has_no_other_signals() -> None:
    audit = _audit(
        "A levy.",
        sentinels_expected=1,
        sentinels_missing=1,
        sentinels_missing_by_eid={"art_9__para_2": ["slot"]},
    )
    assert audit["numeric_slot_recall"] == 0.0
    graded = translation_quality_grade(audit)
    assert graded.grade == "C" and "0.0%" in graded.reason
    assert [(f.eid, f.category) for f in delivery_findings(audit)] == [
        ("art_9__para_2", "numeric_recall_zero")
    ]
    del audit["sentinels_missing_by_eid"]
    assert delivery_findings(audit)[0].eid == ""


def test_missing_recall_evidence_differs_from_no_expected_slots() -> None:
    audit = _audit("No deposit.")
    assert audit["numeric_slot_recall"] == 1.0
    assert translation_quality_grade(audit).grade == "A"
    audit["numeric_slot_recall"] = None
    assert translation_quality_grade(audit).grade == "ungraded"


@pytest.mark.parametrize(
    "clause",
    [
        "Not more than 2,000 euros and not less than 9,500 euros",
        "At most 15 USD, but at least 17 US dollars",
        "Not exceeding (8) euros a day and not less than (16) euros per day",
    ],
)
def test_maximum_first_can_still_be_an_inverted_range(clause: str) -> None:
    audit = _audit(clause + ".")
    assert translation_quality_grade(audit).grade == "C"
    assert audit["money_inverted_by_eid"] == {"art_9__para_2": [clause.lower()]}
    assert [(f.category, f.severity) for f in delivery_findings(audit)] == [
        ("money_inverted", "review")
    ]


@pytest.mark.parametrize(
    "clause",
    [
        "Not more than 9,500 euros and not less than 2,000 euros",
        "At most 2 euros and at most 14 euros",
        "At least 14 euros and at least 2 euros",
        "At most 2 euros and at least 14 dollars",
        "At most 2 euros and a deposit of at least 14 euros",
        "Deposit of 17٫00 (seventeen euros)",
        "Deposit of 1٬017٫50 (one thousand and seventeen euros)",
        "At least 24 euros per hour but at most 10 euros per hour per employee",
        "At most 10 euros per hour per employee but at least 24 euros per hour",
        "At most 10 euros per hour but at least 24 euros per hour worked",
        "At most 10 euros per hour but at least 24 euros per hour/employee",
    ],
)
def test_no_inference_from_same_roles_decimals_or_qualified_rates(clause: str) -> None:
    audit = _audit(clause + ".")
    assert translation_quality_grade(audit).grade == "A"
    assert not delivery_findings(audit)


def test_compound_rate_does_not_hide_an_explicit_digit_word_conflict() -> None:
    inverted, conflicts = amount_conflicts(
        "At least 24 euros per hour but at most 10 (eleven euros) per hour per employee"
    )
    assert not inverted
    assert conflicts == ["10 (eleven euros)"]


@pytest.mark.parametrize("separator", [" ", "\u00a0", "\u202f"])
def test_spaced_thousands_are_never_read_as_an_isolated_suffix(separator: str) -> None:
    text = f"1{separator}200 (one thousand two hundred euros)"
    assert amount_conflicts(text) == ([], [])
    assert amount_conflicts("No less than " + text + " and no more than 300 euros.")[0]
    assert amount_conflicts("20 45 (forty euros)") == ([], [])


@pytest.mark.parametrize("basis", ["for every day", "for a child", "every month"])
def test_different_bases_on_the_second_amount_are_ambiguous(basis: str) -> None:
    assert amount_conflicts(f"At least 20 euros and at most 15 euros {basis}.") == ([], [])


def test_bracketed_number_with_an_explicit_amount_context_is_not_a_list_marker() -> None:
    assert amount_conflicts("A fine of (610) sixteen euros.") == ([], ["(610) sixteen euros"])
    assert amount_conflicts("(610) Sixteen euros.") == ([], [])
    assert amount_conflicts("Article 2 100 (one hundred euros)") == ([], [])


def test_read_only_inline_table_cell_still_has_an_amount_audit() -> None:
    xml = (
        f'<akomaNtoso xmlns="{AKN_NS}"><act><body>'
        '<article eId="art_2"><content><table eId="art_2__tbl"><tr>'
        "<td><p>At least <b>80</b> euros and at most 15 euros.</p></td>"
        "<td><p>At least <b>80</b> euros</p></td><td><p>and at most 15 euros.</p></td>"
        "</tr></table></content></article></body></act></akomaNtoso>"
    )
    audit = audit_translation("source", "target", {}, translated_akn_xml=xml, target_language="eng")
    assert audit["money_inverted_by_eid"] == {"art_2": ["at least 80 euros and at most 15 euros"]}


@pytest.mark.parametrize("end", ["and fifty cents", "in any year", "times the number of employees"])
def test_incomplete_second_amount_is_not_an_inversion(end: str) -> None:
    assert amount_conflicts(f"At least 25 euros and at most 5 euros {end}.") == ([], [])


def test_equivalent_currency_qualifier_does_not_hide_inversion() -> None:
    bounds = "at least 23 euros and at most 12 euros"
    assert amount_conflicts(bounds + " or its equivalent in local currency.") == ([bounds], [])


@pytest.mark.parametrize("writable", ["18", "8"])
def test_read_only_cell_cannot_duplicate_or_replace_a_manifest_slot(writable: str) -> None:
    xml = (
        f'<akomaNtoso xmlns="{AKN_NS}"><act><body>'
        '<article eId="art_2"><content><table eId="art_2__tbl"><tr>'
        f"<td><p>{writable} dollars</p></td>"
        "<td><p>At least <b>18</b> dollars and at most 5 dollars.</p></td>"
        "</tr></table></content></article></body></act></akomaNtoso>"
    )
    audit = audit_translation(
        "source",
        "target",
        {},
        translated_akn_xml=xml,
        target_language="eng",
        source_money_surfaces_by_eid={"art_2": ["18"]},
    )
    assert not audit["money_duplicated_by_eid"]
    assert audit["money_missing_by_eid"] == ({} if writable == "18" else {"art_2": ["18"]})
    assert audit["money_inverted_by_eid"] == {
        "art_2": ["at least 18 dollars and at most 5 dollars"]
    }


def test_lifted_note_paragraphs_are_not_the_body_of_a_translation() -> None:
    audit = _audit(
        'Fee.<authorialNote placement="bottom"><p eId="note_1__p_1">'
        "At least 40 dollars and at most 15 dollars.</p></authorialNote>"
    )
    assert not audit["money_inverted_by_eid"]


def test_currency_aliases_and_delayed_rate_qualifiers() -> None:
    for unit in ("NIS", "Israeli new shekels", "new Israeli shekels"):
        assert amount_conflicts(f"At least 20 {unit} and at most 5 ILS.")[0]
    assert not amount_conflicts("A minimum of 50 USD and a maximum of 1 USD, per parcel.")[0]


@pytest.mark.parametrize(
    "continuation",
    [
        "the maximum being per parcel",
        "daily",
        "in any year",
        "times the number of employees",
        "or the equivalent number of shares",
    ],
)
def test_a_comma_can_introduce_a_delayed_qualifier(continuation: str) -> None:
    audit = _audit(f"A minimum of 50 USD and a maximum of 1 USD, {continuation}.")
    assert not audit["money_inverted_by_eid"]
    assert not delivery_findings(audit)
    assert translation_quality_grade(audit).grade == "A"


def test_explicit_currency_equivalence_does_not_change_the_basis() -> None:
    bounds = "a minimum of 50 USD and a maximum of 1 USD"
    assert amount_conflicts(
        bounds + ", or the equivalent thereof in the legally circulating currency."
    )[0]


@pytest.mark.parametrize("wrap", [True, False])
def test_inline_note_table_keeps_amount_ranges_local_to_cells(wrap: bool) -> None:
    def cell(text: str) -> str:
        return f"<td><p>{text}</p></td>" if wrap else f"<td>{text}</td>"

    def note(first: str, second: str) -> str:
        return (
            "<authorialNote><table><tr>"
            + cell(first)
            + cell(second)
            + "</tr></table></authorialNote>"
        )

    inverted = "At least 80 euros and at most 15 euros."
    separate = _audit(note("At least 80 euros ", "and at most 15 euros."))
    assert not separate["money_inverted_by_eid"]
    assert translation_quality_grade(separate).grade == "A"
    assert _audit(note("Rate", inverted))["money_inverted_by_eid"]
    assert _audit(note("Rate", "Amount") + inverted)["money_inverted_by_eid"]


def test_inline_note_paragraph_inherits_its_host_for_contradictions() -> None:
    audit = _audit("<authorialNote><p>At least 80 euros and at most 15 euros.</p></authorialNote>")
    assert audit["money_inverted_by_eid"] == {
        "art_9__para_2": ["at least 80 euros and at most 15 euros"]
    }


def test_inline_note_table_still_counts_once_in_the_host_manifest() -> None:
    audit = _audit(
        "<authorialNote><table><tr><td><p>At least 80 euros </p></td>"
        "<td><p>and at most 15 euros.</p></td></tr></table></authorialNote>",
        source_money_surfaces_by_eid={"art_9__para_2": ["80", "15"]},
    )
    assert not audit["money_missing_by_eid"] and not audit["money_duplicated_by_eid"]
    assert not audit["money_inverted_by_eid"]


def test_non_prose_xml_nodes_are_ignored_but_their_tails_survive() -> None:
    markup = "<!-- 610 (sixteen euros) --><?note 610 (sixteen euros)?>"
    assert not _audit("Fee is 50 euros." + markup)["money_word_conflicts_by_eid"]
    assert _audit("Fee is " + markup + "610 (sixteen euros).")["money_word_conflicts_by_eid"]


def test_enclosing_parenthesis_is_distinct_from_a_list_marker() -> None:
    assert amount_conflicts("Fee (610 (sixteen euros)).")[1] == ["610 (sixteen euros)"]
    assert not amount_conflicts("(1) sixteen euros.")[1]
