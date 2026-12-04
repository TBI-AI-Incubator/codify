"""Clauses cited by a letter prefix and a dotted number ("OC 6.6"), as a regional code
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
                        "marker_prefixes": ["GC", "OC", "MC", "MTC"],
                    }
                ],
            }
        },
        "default_document_class": "act",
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


_TEXT = """OC 6.6 Adequacy assessments. The operator shall assess adequacy each year.
OC 6.6.1 The assessment covers the next five years.
MC 6.6 A different clause that shares the number.
MTC 3.1 Metering of the interconnector.
GC 12 Precedence over earlier provisions.
The rules in OC 6.6 apply to every operator.
"""


def test_prefixed_dotted_clauses_are_anchored_with_their_prefix() -> None:
    numbers = [a.number for a in _scan(_TEXT)]
    assert numbers == ["OC 6.6", "OC 6.6.1", "MC 6.6", "MTC 3.1", "GC 12"]


def test_the_same_dotted_number_under_two_prefixes_gets_two_eids() -> None:
    eids = {a.number: a.akn_eid for a in _scan(_TEXT)}
    assert eids["OC 6.6"] != eids["MC 6.6"]
    assert len(set(eids.values())) == len(eids)


def test_a_mid_sentence_citation_is_not_a_clause() -> None:
    text = (
        "OC 1.1 Scope. This code applies to every operator connected to the regional grid and "
        "to every participant in the market.\n"
        "The rules in OC 6.6 apply here, and nothing in this clause limits them.\n"
        "OC 1.2 Definitions. Terms in capitals have the meaning given in the glossary of "
        "definitions that opens this code.\n"
    )
    assert [a.number for a in _scan(text)] == ["OC 1.1", "OC 1.2"]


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
                                "marker_prefixes": ["OC"],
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
    assert parsed == ["sec_OC6-6", "sec_OC6-6-1", "sec_MC6-6", "sec_MTC3-1", "sec_GC12"]
    for a in anchors:
        assert f"Text of {a.number}." in xml
