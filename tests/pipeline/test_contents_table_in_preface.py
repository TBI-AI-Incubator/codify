"""A contents table in the preface must not take the article bodies.

The scaffold lists a table of contents inside PREFACE, and its lines open with the
same keyword as the real headings ("ARTICLE 1 ... 4"). Splicing bodies by the first
line that opens with the keyword filed every body under its contents entry and left
the BODY articles empty.
"""

from __future__ import annotations

from codify.pipeline.enrich.anchors import StructuralAnchor
from codify.pipeline.enrich.scaffold import (
    BodyBlock,
    BodyFillResponse,
    assemble_filled_scaffold,
    scaffold_from_anchors,
)

_PREFACE = "\n".join(
    [
        "Invented Authority",
        "Rules on the invented subject",
        "ARTICLE 1 PURPOSE ........................ 3",
        "ARTICLE 2 SCOPE ........................ 3",
    ]
)


def _anchors() -> list[StructuralAnchor]:
    return [
        StructuralAnchor(
            kind="article",
            keyword="Article",
            number=str(n),
            char_offset=n * 100,
            line=n * 10,
            matched_text=f"Article {n}",
            akn_eid=f"art_{n}",
            akn_wid=f"art_{n}",
        )
        for n in (1, 2)
    ]


def _body_section(filled: str) -> str:
    return filled.split("\nBODY\n", 1)[1]


def test_bodies_land_under_the_body_articles_not_the_contents_entries() -> None:
    anchors = _anchors()
    scaffold, eid_to_anchor = scaffold_from_anchors(anchors, preface=_PREFACE)
    response = BodyFillResponse(
        bodies=[
            BodyBlock(eid="art_1", lines=["The purpose text."]),
            BodyBlock(eid="art_2", lines=["The scope text."]),
        ]
    )
    filled = assemble_filled_scaffold(scaffold, eid_to_anchor, response)

    preface, _, body = filled.partition("\nBODY\n")
    assert "The purpose text." not in preface
    assert "The scope text." not in preface
    assert "The purpose text." in body
    assert "The scope text." in body
    # The contents entries stay as the preface printed them.
    assert "ARTICLE 1 PURPOSE" in preface
    assert "ARTICLE 2 SCOPE" in preface
