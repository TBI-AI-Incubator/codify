"""Clauses cited by a letter prefix and a dotted number ("QA 6.6"), as a regional code
numbers them, declared with `marker_form: prefixed_dotted`."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from codify import jurisdictions as jurisdictions_module
from codify.jurisdictions import JurisdictionConfig, load_config
from codify.pipeline.enrich import anchors as anchors_module
from codify.pipeline.enrich.anchors import StructuralAnchor, build_anchor_regex, scan_anchors

_CONFIG = JurisdictionConfig.model_validate(
    {
        "code": "xx",
        "name": "Invented regional code",
        "tradition": ["civil_law"],
        "languages": ["eng"],
        "document_classes": {
            "act": {
                "label": "Code",
                "akn_element": "act",
                "basic_unit": "section",
                "hierarchy": [
                    {
                        "local_term": "Clause",
                        "akn_element": "section",
                        "level": "basic",
                        "bluebell_keyword": "SECTION",
                        "marker_form": "prefixed_dotted",
                        "marker_prefixes": ["QA", "QB", "QC", "QCX", "QUITELONG"],
                    }
                ],
            }
        },
        "default_document_class": "act",
        "structuring": {"citation_successors": ["and"], "prose_precursors": ["per"]},
    }
)


def _clear_config_caches() -> None:
    for fn in vars(anchors_module).values():
        if hasattr(fn, "cache_clear") and getattr(fn, "__module__", "") == anchors_module.__name__:
            fn.cache_clear()


@pytest.fixture(autouse=True)
def _fixture_config(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    real = jurisdictions_module.load_config
    stub = lambda c: _CONFIG if c == "xx" else real(c)  # noqa: E731
    monkeypatch.setattr(jurisdictions_module, "load_config", stub)
    monkeypatch.setattr(anchors_module, "load_config", stub)
    _clear_config_caches()
    yield
    _clear_config_caches()


def _scan(text: str) -> list[StructuralAnchor]:
    return scan_anchors(text, build_anchor_regex(_CONFIG, "act"), country="xx")


_TEXT = """QA 6.6 Adequacy assessments. The operator shall assess adequacy each year.
QA 6.6.1 The assessment covers the next five years.
QB 6.6 A different clause that shares the number.
QCX 3.1 Metering of the interconnector.
QC 12 Precedence over earlier provisions.
QUITELONG 2.1 A prefix longer than six letters.
The rules in QA 6.6 apply to every operator.
"""


def test_prefixed_dotted_clauses_are_anchored_with_their_prefix() -> None:
    numbers = [a.number for a in _scan(_TEXT)]
    assert numbers == ["QA 6.6", "QA 6.6.1", "QB 6.6", "QCX 3.1", "QC 12", "QUITELONG 2.1"]


def test_the_same_dotted_number_under_two_prefixes_gets_two_eids() -> None:
    eids = {a.number: a.akn_eid for a in _scan(_TEXT)}
    assert eids["QA 6.6"] != eids["QB 6.6"]
    assert len(set(eids.values())) == len(eids)


def test_a_mid_sentence_citation_is_not_a_clause() -> None:
    text = (
        "QA 1.1 Scope. This code applies to every operator connected to the regional grid and "
        "to every participant in the market.\n"
        "The rules in QA 6.6 apply here, and nothing in this clause limits them.\n"
        "QA 1.2 Definitions. Terms in capitals have the meaning given in the glossary of "
        "definitions that opens this code.\n"
    )
    assert [a.number for a in _scan(text)] == ["QA 1.1", "QA 1.2"]


def test_a_prefix_not_declared_is_not_a_marker() -> None:
    assert _scan("ZZ 1.1 Not declared.\n") == []


def test_a_level_must_declare_its_prefixes() -> None:
    with pytest.raises(ValueError, match="marker_prefixes"):
        JurisdictionConfig.model_validate(
            {
                "code": "xy",
                "name": "x",
                "tradition": ["civil_law"],
                "languages": ["eng"],
                "document_classes": {
                    "act": {
                        "label": "Code",
                        "akn_element": "act",
                        "basic_unit": "clause",
                        "hierarchy": [
                            {
                                "local_term": "Clause",
                                "akn_element": "clause",
                                "level": "basic",
                                "marker_form": "prefixed_dotted",
                            }
                        ],
                    }
                },
            }
        )


def test_prefixes_without_the_form_are_refused() -> None:
    with pytest.raises(ValueError, match="marker_form"):
        JurisdictionConfig.model_validate(
            {
                "code": "xy",
                "name": "x",
                "tradition": ["civil_law"],
                "languages": ["eng"],
                "document_classes": {
                    "act": {
                        "label": "Code",
                        "akn_element": "act",
                        "basic_unit": "article",
                        "hierarchy": [
                            {
                                "local_term": "Article",
                                "akn_element": "article",
                                "level": "basic",
                                "marker_prefixes": ["QA"],
                            }
                        ],
                    }
                },
            }
        )


def test_the_real_loader_still_serves_other_jurisdictions() -> None:
    assert load_config("gb").code == "gb"


def test_the_scanner_and_the_parser_agree_on_each_clause_eid() -> None:
    import re

    from codify.pipeline.enrich.bluebell import parse_to_akn
    from codify.pipeline.enrich.scaffold import (
        BodyBlock,
        BodyFillResponse,
        assemble_filled_scaffold,
        scaffold_from_anchors,
    )

    anchors = _scan(_TEXT)
    scaffold, eid_to_anchor = scaffold_from_anchors(anchors)
    bodies = [BodyBlock(eid=a.akn_eid, lines=[f"Text of {a.number}."]) for a in anchors]
    filled = assemble_filled_scaffold(scaffold, eid_to_anchor, BodyFillResponse(bodies=bodies))
    xml = parse_to_akn(filled, country="xx", doctype="act", date="2020", number="1", language="eng")
    parsed = re.findall(r'<section[^>]*eId="([^"]*)"', xml)
    assert parsed == [a.akn_eid for a in anchors]
    assert parsed == [
        "sec_QA6-6",
        "sec_QA6-6-1",
        "sec_QB6-6",
        "sec_QCX3-1",
        "sec_QC12",
        "sec_QUITELONG2-1",
    ]
    for a in anchors:
        assert f"Text of {a.number}." in xml


def test_a_stray_closing_quote_does_not_hide_the_clauses_before_a_later_quotation() -> None:
    """A dropped closer in one clause can pair with a later opener, and the span between them
    reads as quoted text unless a clause line bounds it. Clause lines must count as bounds."""
    text = (
        "QA 1.1 First clause with a stray closing quote\u201d left in the text by the scan.\n\n"
        "QA 1.2 Second clause stating a rule for every participant in the market.\n\n"
        "QA 1.3 Third clause that quotes \u201cthe participant\u201d as defined in the glossary.\n"
    )
    assert [a.number for a in _scan(text)] == ["QA 1.1", "QA 1.2", "QA 1.3"]


def test_prefixes_must_be_letters_only() -> None:
    with pytest.raises(ValueError, match="letters only"):
        JurisdictionConfig.model_validate(
            {
                "code": "xy",
                "name": "x",
                "tradition": ["civil_law"],
                "languages": ["eng"],
                "document_classes": {
                    "act": {
                        "label": "Code",
                        "akn_element": "act",
                        "basic_unit": "section",
                        "hierarchy": [
                            {
                                "local_term": "Clause",
                                "akn_element": "section",
                                "level": "basic",
                                "marker_form": "prefixed_dotted",
                                "marker_prefixes": ["Q-A"],
                            }
                        ],
                    }
                },
            }
        )


def test_non_ascii_digits_give_the_same_eid_as_the_parser() -> None:
    """The marker accepts any decimal digit, and Bluebell folds them to ASCII, so the scanner
    must too or the two disagree on the eId."""
    import re

    from codify.pipeline.enrich.bluebell import parse_to_akn
    from codify.pipeline.enrich.scaffold import (
        BodyBlock,
        BodyFillResponse,
        assemble_filled_scaffold,
        scaffold_from_anchors,
    )

    text = (
        "QA \u0666.\u0666 Adequacy of the supply, which every operator shall assess each year.\n\n"
        "QA \u0666.\u0667 Review of the assessment, which the regulator shall carry out.\n"
    )
    anchors = _scan(text)
    assert [a.number for a in anchors] == ["QA 6.6", "QA 6.7"]
    scaffold, eid_to_anchor = scaffold_from_anchors(anchors)
    bodies = [BodyBlock(eid=a.akn_eid, lines=["Text."]) for a in anchors]
    filled = assemble_filled_scaffold(scaffold, eid_to_anchor, BodyFillResponse(bodies=bodies))
    xml = parse_to_akn(filled, country="xx", doctype="act", date="2020", number="1", language="eng")
    assert re.findall(r'<section[^>]*eId="([^"]*)"', xml) == [a.akn_eid for a in anchors]
    assert [a.akn_eid for a in anchors] == ["sec_QA6-6", "sec_QA6-7"]


def test_a_line_opening_on_a_citation_list_is_not_a_clause() -> None:
    text = (
        "QA 6.1 Scope. This code applies to every operator connected to the regional grid.\n\n"
        "QA 6.6 and QA 6.7 apply here, and nothing in them limits the other.\n\n"
        "QA 6.2 Definitions. Terms in capitals have the meaning given in the glossary.\n"
    )
    assert [a.number for a in _scan(text)] == ["QA 6.1", "QA 6.2"]


def test_a_marker_alone_on_its_line_is_a_clause_when_the_heading_follows() -> None:
    """A clause may print its number on one line and its heading on the next, with or without
    a closing full stop."""
    text = (
        "QA 6.1 Scope. This code applies to every operator connected to the regional grid.\n\n"
        "QA 6.2\nAdequacy assessments\nThe operator shall assess adequacy each year.\n\n"
        "QA 6.3.\nReview of the assessment\nThe regulator shall review it every five years.\n"
    )
    assert [a.number for a in _scan(text)] == ["QA 6.1", "QA 6.2", "QA 6.3"]


def test_a_wrapped_citation_alone_on_its_line_is_not_a_clause_with_a_precursor_declared() -> None:
    """'as per' at the end of a line and the reference at the start of the next is a citation,
    not a heading, once the config declares 'per' as a precursor."""
    text = (
        "QA 6.1 Scope. This code applies to every operator connected to the regional grid, as per\n"
        "QA 6.9.\n"
        "QA 6.2 Definitions. Terms in capitals have the meaning given in the glossary.\n"
    )
    assert [a.number for a in _scan(text)] == ["QA 6.1", "QA 6.2"]


def test_a_number_run_into_its_heading_is_a_clause() -> None:
    text = (
        "QA 1.1Object and Scope\nThe object of this code.\n"
        "QA 10.DATA EXCHANGE\nData shall be exchanged.\n"
        "QB 3.4États du réseau\nLes états.\n"
    )
    found = _scan(text)
    assert [a.number for a in found] == ["QA 1.1", "QA 10", "QB 3.4"]
    assert text[found[0].char_offset :].startswith("QA 1.1Object")


@pytest.mark.parametrize(
    "line",
    [
        "QA 6.6kV is the declared level.",  # lower-case unit glued to the number
        "QA 6.6654 is a quantity, not a clause number.",  # a digit run too long
        "QA 3.1A sub-clause letter",  # a bare capital, no second letter
        "QA 3.1(a) a bracketed limb",
        "QA 3.1-QA 3.2 a range",
        "QA 3.1–heading with a dash",
        "QA 3.1état lower-case accent",
        "QA 3.1 § symbol after a space is still a space-form marker",
    ],
)
def test_a_number_glued_to_anything_but_a_word_is_not_a_glued_heading(line: str) -> None:
    # The last case is the space form and anchors as before; the rest are not markers.
    expected = ["QA 3.1"] if "space-form" in line else []
    assert [a.number for a in _scan(line + "\n")] == expected
