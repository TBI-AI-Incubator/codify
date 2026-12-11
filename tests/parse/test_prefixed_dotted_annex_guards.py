"""An annex caption that is not an annex, in a code whose clauses are cited by prefix and dotted
number ("QA 6.6"). A wrapped cross-reference or a contents entry can reproduce a prefix caption
line, and read as an annex start it hands every later clause to an attachment.

The guards act only where the config declares `prefixed_dotted` clauses; the last test switches
that gate off and shows the same text keeps every caption, as on main."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from codify import jurisdictions as jurisdictions_module
from codify.jurisdictions import JurisdictionConfig
from codify.pipeline.enrich import anchors as anchors_module
from codify.pipeline.enrich.anchors import StructuralAnchor, build_anchor_regex, scan_anchors


def _config(code: str) -> JurisdictionConfig:
    level: dict[str, object] = {
        "local_term": "Clause",
        "akn_element": "section",
        "level": "basic",
        "bluebell_keyword": "SECTION",
        "marker_form": "prefixed_dotted",
        "marker_prefixes": ["QA", "QB"],
    }
    return JurisdictionConfig.model_validate(
        {
            "code": code,
            "name": "Invented regional code",
            "tradition": ["civil_law"],
            "languages": ["eng"],
            "document_classes": {
                "act": {
                    "label": "Code",
                    "akn_element": "act",
                    "basic_unit": "section",
                    "hierarchy": [level],
                }
            },
            "default_document_class": "act",
            "attachments": [{"caption": "ANNEX", "prefix": True}],
            "structuring": {"citation_successors": ["and"], "prose_precursors": ["per"]},
        }
    )


_CONFIGS = {"xx": _config("xx")}


def _clear_config_caches() -> None:
    for fn in vars(anchors_module).values():
        if hasattr(fn, "cache_clear") and getattr(fn, "__module__", "") == anchors_module.__name__:
            fn.cache_clear()


@pytest.fixture(autouse=True)
def _fixture_config(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    real = jurisdictions_module.load_config
    stub = lambda c: _CONFIGS.get(c) or real(c)  # noqa: E731
    monkeypatch.setattr(jurisdictions_module, "load_config", stub)
    monkeypatch.setattr(anchors_module, "load_config", stub)
    _clear_config_caches()
    yield
    _clear_config_caches()


def _scan(text: str, country: str = "xx") -> list[StructuralAnchor]:
    return scan_anchors(text, build_anchor_regex(_CONFIGS[country], "act"), country=country)


def _annexes(text: str, country: str = "xx") -> list[str]:
    return [a.matched_text for a in _scan(text, country) if a.kind == "schedule"]


def _clauses(text: str, country: str = "xx") -> list[str]:
    return [a.number for a in _scan(text, country) if a.kind != "schedule"]


# A list item that cites an annex wraps onto a line opening with the caption.
CROSS_REFERENCE = """QA 1.1 Scope of the agreement.
QA 1.2 The agreement shall be executed:
a) as set out in
ANNEX B – GRID OPERATOR AGREEMENT OUTLINE;
b) before the start of operations.
QA 1.3 Duration of the agreement.
QA 1.4 Review of the agreement.
"""

# The same line after the last clause, followed by the annex's own content.
REAL_ANNEX = """QA 1.1 Scope of the agreement.
QA 1.2 Duration of the agreement.

ANNEX A – GRID OPERATOR AGREEMENT OUTLINE

A.1 The agreement shall name the operator.
A.2 The agreement shall name the term.
"""

CONTENTS_OWN_LINE = """QA 1.1 Scope of the agreement ........ 2
QA 1.2 Duration of the agreement ........ 3
ANNEX B – RATES AND CHARGES ........ 128

QA 1.1 Scope of the agreement.
QA 1.2 Duration of the agreement.
"""

CONTENTS_WRAPPED = """QA 1.1 Scope of the agreement ........ 2
QA 1.2 Duration of the agreement ........ 3
ANNEX E – KEY INDICATIVE TIMELINES AND DEADLINES OVER A CALENDAR
YEAR ACCORDING TO THE PROVISIONS ........ 132

QA 1.1 Scope of the agreement.
QA 1.2 Duration of the agreement.
"""

CONTENTS_SPLIT = """QA 1.1 Scope of the agreement ........ 2
QA 1.2 Duration of the agreement ........ 3
ANNEX A –

RATES AND CHARGES ........ 128

QA 1.1 Scope of the agreement.
QA 1.2 Duration of the agreement.
"""

# The extraction can keep the leader and lose the page number.
CONTENTS_DOTS_ONLY = """QA 1.1 Scope of the agreement ........ 2
QA 1.2 Duration of the agreement ........ 3
ANNEX B –

RATES AND CHARGES
..................................................

QA 1.1 Scope of the agreement.
QA 1.2 Duration of the agreement.
"""

# A wrapped title that happens to say "content" is still an entry: the leader decides.
CONTENTS_TITLE_SAYS_CONTENT = """QA 1.1 Scope of the agreement ........ 2
QA 1.2 Duration of the agreement ........ 3
ANNEX B – REQUIRED
CONTENT OF THE APPLICATION ........ 128

QA 1.1 Scope of the agreement.
QA 1.2 Duration of the agreement.
"""

# A title that says "index" is not an index heading.
CONTENTS_TITLE_SAYS_INDEX = """QA 1.1 Scope of the agreement ........ 2
QA 1.2 Duration of the agreement ........ 3
ANNEX B – PRICING
PRICE INDEX
............ 128

QA 1.1 Scope of the agreement.
QA 1.2 Duration of the agreement.
"""

# An annex that opens with its own index is an annex.
ANNEX_WITH_INDEX = """QA 1.1 Scope of the agreement.
QA 1.2 Duration of the agreement.

ANNEX A – TECHNICAL RULES
Contents
1. Scope ........ 2
2. Method ........ 3
"""

# A title ending in an ellipsis and a year is not a contents leader.
ELLIPSIS_TITLE = """QA 1.1 Scope of the agreement.
QA 1.2 Duration of the agreement.

ANNEX B – RATES 2020 … 2024

B.1 The rates apply.
"""


def test_a_wrapped_cross_reference_inside_a_run_of_clauses_is_not_an_annex() -> None:
    assert _annexes(CROSS_REFERENCE) == []
    assert _clauses(CROSS_REFERENCE) == ["QA 1.1", "QA 1.2", "QA 1.3", "QA 1.4"]


def test_an_annex_after_the_last_clause_is_kept() -> None:
    assert _annexes(REAL_ANNEX) == ["ANNEX A – GRID OPERATOR AGREEMENT OUTLINE"]


@pytest.mark.parametrize(
    "text",
    [
        CONTENTS_OWN_LINE,
        CONTENTS_WRAPPED,
        CONTENTS_SPLIT,
        CONTENTS_DOTS_ONLY,
        CONTENTS_TITLE_SAYS_CONTENT,
        CONTENTS_TITLE_SAYS_INDEX,
    ],
    ids=["own", "wrapped", "split", "dots_only", "title_says_content", "title_says_index"],
)
def test_a_contents_entry_is_not_an_annex(text: str) -> None:
    assert _annexes(text) == []


def test_an_annex_that_opens_with_its_own_index_is_kept() -> None:
    assert len(_annexes(ANNEX_WITH_INDEX)) == 1


def test_a_title_ending_in_an_ellipsis_and_a_year_is_kept() -> None:
    assert len(_annexes(ELLIPSIS_TITLE)) == 1


@pytest.mark.parametrize(
    "text",
    [CROSS_REFERENCE, CONTENTS_OWN_LINE, CONTENTS_WRAPPED, CONTENTS_SPLIT, CONTENTS_DOTS_ONLY],
    ids=[
        "cross_reference",
        "contents_own",
        "contents_wrapped",
        "contents_split",
        "contents_dots_only",
    ],
)
def test_the_guards_are_the_only_thing_that_drops_these_captions(
    text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without declared `prefixed_dotted` prefixes the guards return the anchors untouched, so
    these lines are read as annex captions exactly as before. A jurisdiction that does not
    declare the form is therefore unchanged."""
    guarded = _annexes(text)
    monkeypatch.setattr(anchors_module, "_dotted_marker_prefixes", lambda country: ())
    unguarded = _annexes(text)
    assert guarded == []
    assert unguarded, "with the gate off the caption line is an annex, as on main"
