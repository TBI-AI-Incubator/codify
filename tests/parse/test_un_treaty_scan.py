"""Treaty headings in a vision transcription, against references to them in prose."""

from __future__ import annotations

import pytest

from codify.pipeline.enrich.anchors import cached_regex, scan_anchors
from codify.pipeline.enrich.structure import normalise_rtl_extract, unwrap_heading_markup

_TREATY = """Article 1

The Parties shall act in accordance with Article 3 in all matters covered below.

<u>Article 2</u>

Each Party shall report on the measures it takes under
Article 4, and on the results of those measures, to the meeting of the Parties.

*Article 3*

The meeting of the Parties shall consider the reports referred to in
Article 2.

**Article 4**

This Agreement is open for signature by all States.

ANNEX I. ARBITRATION

Article 1

The arbitral tribunal shall consist of three members.

Article 2

The tribunal shall decide by a majority of its members.
"""


def _articles(text: str) -> list[str]:
    anchors = scan_anchors(
        unwrap_heading_markup(normalise_rtl_extract(text)),
        cached_regex("un", "treaty"),
        country="un",
        doctype="treaty",
    )
    return [a.number or "" for a in anchors if a.kind == "article"]


def test_headings_are_kept_and_references_are_not() -> None:
    assert _articles(_TREATY) == ["1", "2", "3", "4", "1", "2"]


def test_an_annex_restarting_its_numbers_keeps_the_body_articles() -> None:
    assert _articles(_TREATY)[:4] == ["1", "2", "3", "4"]


def test_whole_line_emphasis_is_unwrapped_and_inline_emphasis_kept() -> None:
    text = '<p align="center"><u>Article 70</u></p>\n*Article 9. Use of Terms*\nsee *ibid* here'
    assert unwrap_heading_markup(text) == "Article 70\nArticle 9. Use of Terms\nsee *ibid* here"
    assert unwrap_heading_markup("_____\n***") == "_____\n***"


@pytest.mark.asyncio
async def test_heading_markup_is_read_only_where_a_profile_declares_it() -> None:
    from codify.pipeline.enrich.structure import text_to_bluebell_scaffolded

    class _Empty:
        async def chat_schema(self, prompt, schema, system=None, model=None):  # type: ignore[no-untyped-def]
            return schema(bodies=[])

    text = "Article 1.\n\nThe text.\n\n*Article 2 was repealed by a later law of the assembly.*\n"
    traces: list = []
    await text_to_bluebell_scaffolded(
        text,
        client=_Empty(),
        country="xz",
        doctype="act",
        on_scan=traces.append,  # type: ignore[arg-type]
    )
    assert [a.number for a in traces[0].anchors if a.kind == "article"] == ["1"]
    un = "Article 1\n\nThe Parties agree.\n\n<u>Article 2</u>\n\nThey cooperate.\n"
    await text_to_bluebell_scaffolded(
        un,
        client=_Empty(),
        country="un",
        doctype="treaty",
        on_scan=traces.append,  # type: ignore[arg-type]
    )
    assert [a.number for a in traces[-1].anchors if a.kind == "article"] == ["1", "2"]


def _schedules(text: str) -> list[str]:
    anchors = scan_anchors(
        unwrap_heading_markup(normalise_rtl_extract(text)),
        cached_regex("un", "treaty"),
        country="un",
        doctype="treaty",
    )
    return [a.number or "" for a in anchors if a.kind == "schedule"]


def test_a_numbered_annex_caption_opens_one_annex() -> None:
    assert _schedules(_TREATY.replace("ANNEX I. ARBITRATION", "Annex I")) == ["I"]


def test_a_bare_annex_caption_opens_an_annex() -> None:
    assert len(_schedules(_TREATY.replace("ANNEX I. ARBITRATION", "*Annex*"))) == 1


def test_a_wrapped_arabic_citation_is_not_an_article() -> None:
    text = "المادة 1\n\nتطبق الأطراف التدابير المنصوص عليها بموجب\nالمادة 4 من هذه الاتفاقية.\n"
    anchors = scan_anchors(text, cached_regex("un", "treaty"), country="un", doctype="treaty")
    assert [a.number for a in anchors if a.kind == "article"] == ["1"]


def test_markdown_headings_and_indented_annexes_are_read() -> None:
    text = "# **Article 1**\n\nThe Parties agree.\n\n## Article 2\n\nThey cooperate.\n"
    assert _articles(text) == ["1", "2"]


def test_a_heading_comma_does_not_read_as_a_citation() -> None:
    text = _TREATY.replace("**Article 4**", "PART II, FINAL CLAUSES\n\n**Article 4**")
    anchors = scan_anchors(
        unwrap_heading_markup(normalise_rtl_extract(text)),
        cached_regex("un", "treaty"),
        country="un",
        doctype="treaty",
    )
    assert [a.number for a in anchors if a.kind == "part"] == ["II"]


def test_repair_spans_follow_the_structurer_scan() -> None:
    from codify.repair.grounding import eid_to_span

    text = "".join(
        f"{f'<u>Article {n}</u>' if n % 2 == 0 else f'Article {n}'}\n\nBody of article {n}.\n\n"
        for n in range(1, 5)
    )
    spans = eid_to_span(text, country="un", doctype="treaty")
    assert sorted(spans) == ["art_1", "art_2", "art_3", "art_4"]
    start, end = spans["art_1"]
    assert "Article 2" not in text[start:end]
    assert text[slice(*spans["art_2"])].lstrip().startswith("<u>Article 2")


def test_a_part_named_in_prose_is_not_a_heading() -> None:
    text = _TREATY.replace(
        "The meeting of the Parties shall consider",
        "Part XI of this Agreement applies to the meeting, which shall consider",
    )
    anchors = scan_anchors(
        unwrap_heading_markup(normalise_rtl_extract(text)),
        cached_regex("un", "treaty"),
        country="un",
        doctype="treaty",
    )
    assert not [a for a in anchors if a.kind == "part"]


def test_repair_spans_start_where_the_raw_heading_does() -> None:
    from codify.repair.grounding import eid_to_span

    text = "*Article 1*\n\nFirst body.\n\n<u>Article 2</u>\n\nSecond body.\n"
    spans = eid_to_span(text, country="un", doctype="treaty")
    assert spans["art_1"][0] == 0
    assert text[spans["art_2"][0] :].lstrip().startswith("<u>Article 2</u>")
    assert "Article 2" not in text[slice(*spans["art_1"])]


def test_quality_scans_read_heading_markup_for_the_un() -> None:
    from codify.jurisdictions import load_config
    from codify.quality.corpus_scan import scan_text

    text = "Article 1\n\nThe Parties agree.\n\n<u>Article 2</u>\n\nThey cooperate.\n"
    scan = scan_text(text, config=load_config("un"), country="un", doctype="treaty")
    assert scan.anchors == 2


def test_a_repair_span_keeps_no_markup_from_the_line_before() -> None:
    from codify.repair.grounding import eid_to_span

    text = "Article 1\n\n*The Parties shall cooperate fully.*\n<u>Article 2</u>\n\nMore.\n"
    spans = eid_to_span(text, country="un", doctype="treaty")
    assert text[slice(*spans["art_1"])].rstrip().endswith("fully.*")
    assert text[slice(*spans["art_2"])].lstrip().startswith("<u>Article 2")
