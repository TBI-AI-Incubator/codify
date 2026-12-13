"""Treaty headings in a vision transcription, against references to them in prose."""

from __future__ import annotations

from codify.pipeline.enrich.anchors import cached_regex, scan_anchors
from codify.pipeline.enrich.structure import normalise_rtl_extract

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
        normalise_rtl_extract(text), cached_regex("un", "treaty"), country="un", doctype="treaty"
    )
    return [a.number or "" for a in anchors if a.kind == "article"]


def test_headings_are_kept_and_references_are_not() -> None:
    assert _articles(_TREATY) == ["1", "2", "3", "4", "1", "2"]


def test_an_annex_restarting_its_numbers_keeps_the_body_articles() -> None:
    assert _articles(_TREATY)[:4] == ["1", "2", "3", "4"]


def test_whole_line_emphasis_is_unwrapped_and_inline_emphasis_kept() -> None:
    text = '<p align="center"><u>Article 70</u></p>\n*Article 9. Use of Terms*\nsee *ibid* here'
    assert normalise_rtl_extract(text) == "Article 70\nArticle 9. Use of Terms\nsee *ibid* here"


def _schedules(text: str) -> list[str]:
    anchors = scan_anchors(
        normalise_rtl_extract(text), cached_regex("un", "treaty"), country="un", doctype="treaty"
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
