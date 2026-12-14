"""Invented heading sequences with postposed hundreds and article insertions."""

from __future__ import annotations

from lxml import etree

from codify.arabic_ordinals import feminine_ordinals
from codify.jurisdictions import load_config
from codify.pipeline.enrich.anchors import cached_regex, scan_anchors, scan_anchors_with_ambiguity
from codify.pipeline.enrich.bluebell import ordinal_eid_words, parse_to_akn
from codify.pipeline.enrich.scaffold import (
    BodyBlock,
    BodyFillResponse,
    assemble_filled_scaffold,
    scaffold_from_anchors,
)
from codify.pipeline.enrich.structure import normalise_rtl_extract


def test_reversed_fasl_preserves_the_label_and_ignores_prose() -> None:
    text = ")٤( فصل\n( ۵ ) الفصل\nيراجع (٦) الفصل التالي.\n(٧) فصل جديد"
    expected = "فصل (٤)\nالفصل (۵)\nيراجع (٦) الفصل التالي.\n(٧) فصل جديد"
    assert normalise_rtl_extract(text) == expected
    assert normalise_rtl_extract(expected) == expected


def test_feminine_ordinal_series_is_opt_in() -> None:
    words = feminine_ordinals()
    assert set(words.values()) == set(range(1, 300))
    assert words["الحادية والتسعون"] == 91
    assert words["الحادية والتسعين بعد المائتين"] == 291
    assert words["الأولى بعد المائة"] == 101
    assert words["المئتان"] == 200
    assert "الأولى والعشرون" not in words
    assert "الثالثة بعد المائتين" not in cached_regex("eg", "act").pattern.replace("\\s+", " ")
    profile = load_config("sa").structuring
    assert profile and profile.arabic_feminine_ordinals


def test_untargeted_parses_keep_their_existing_identifiers() -> None:
    xml = parse_to_akn(
        "BODY\n  ARTICLE السادسة بعد المائتين\n    يدون القرار.\n",
        country="eg",
        doctype="act",
        date="2025",
        number="1",
        language="ara",
    )
    article = etree.fromstring(xml.encode()).find(".//{*}article")
    assert article is not None
    assert article.get("eId") != "art_206"


def test_article_numbers_survive_repeated_words_and_insertions() -> None:
    headings = [
        ("الأولى", "1"),
        ("العشرون", "20"),
        ("الحادية والعشرون", "21"),
        ("الحادية والعشرون مكرر", "21bis"),
        ("المائة", "100"),
        ("الأولى بعد المائة", "101"),
        ("الثانية والأربعون بعد المائة", "142"),
        ("المائتان", "200"),
        ("الأولى بعد المائتين", "201"),
        ("الثانية والأربعين بعد المائتين", "242"),
        ("الثانية والأربعين بعد المائتين مكرر", "242bis"),
    ]
    text = "".join(f"المادة {word}:\nيسجل القرار.\n" for word, _ in headings)
    text += "تطبق أحكام المادة الثالثة والعشرين بعد المائتين.\n"
    text += "يختلف القرار عما تقرره المادة الستون من النظام.\n"
    text += "المادة الثالثة والعشرون بعد الثلاثمائة:\nيعرض الطلب.\n"
    anchors = scan_anchors(text, cached_regex("sa", "act"), country="sa", doctype="act")
    ids = [f"art_{n}" for _, n in headings]
    assert [a.akn_eid for a in anchors] == ids
    xml = parse_to_akn(
        "BODY\n" + "".join(f"  ARTICLE {a.number}\n    يسجل القرار.\n" for a in anchors),
        country="sa",
        doctype="act",
        date="2025",
        number="9",
        language="ara",
    )
    articles = etree.fromstring(xml.encode()).findall(".//{*}article")
    assert [el.get("eId") for el in articles] == ids
    assert [el.findtext("{*}num") for el in articles] == [word for word, _ in headings]
    # This series is local to new parses. The existing backfill constructs
    # a database regex from the global list and cannot take this expansion.
    assert "الثانيةوالأربعينبعدالمائتين" not in ordinal_eid_words()


def test_wrapped_number_stays_on_one_scaffold_line() -> None:
    text = "المادة الثانية عشرة\nبعد المائتين:\nيسجل القرار."
    anchors = scan_anchors(text, cached_regex("sa", "act"), country="sa", doctype="act")
    [anchor] = anchors
    assert "عشرة\nبعد" in anchor.matched_text
    assert anchor.number == "الثانية عشرة بعد المائتين"
    skeleton, index = scaffold_from_anchors(anchors, country="sa")
    response = BodyFillResponse(bodies=[BodyBlock(eid="art_212", lines=["يسجل القرار."])])
    filled = assemble_filled_scaffold(skeleton, index, response)
    assert filled.count("بعد المائتين") == 1
    xml = parse_to_akn(filled, "sa", "act", "2025", "9", "ara")
    [article] = etree.fromstring(xml.encode()).findall(".//{*}article")
    assert article.get("eId") == "art_212"
    assert article.findtext("{*}num") == anchor.number


def test_unsupported_hundreds_do_not_fall_back_to_a_teen_or_its_units() -> None:
    text = "المادة الثالثة عشرة بعد الثلاثمائة:\nيدون القرار."
    assert not scan_anchors(text, cached_regex("sa", "act"), country="sa", doctype="act")


def test_wrapped_heading_preserves_the_inserted_index() -> None:
    text = "المادة الثانية عشرة\nبعد المائتين مكرر (1):\nينشر القرار."
    [anchor] = scan_anchors(text, cached_regex("sa", "act"), country="sa", doctype="act")
    assert anchor.akn_eid == "art_212bis1"
    assert "بعد المائتين مكرر (1" in anchor.matched_text


def test_first_body_word_cannot_extend_a_heading_across_lines() -> None:
    text = "المادة الثانية\nعشرة أيام هي مدة الاعتراض.\nالمادة الثالثة\nوالعشرون يوماً للرد."
    anchors = scan_anchors(text, cached_regex("sa", "act"), country="sa", doctype="act")
    assert [a.akn_eid for a in anchors] == ["art_2", "art_3"]
    assert all("أيام" not in a.matched_text and "عشرة" not in a.matched_text for a in anchors)


def test_completed_teen_may_wrap_onto_a_heading_line() -> None:
    text = "المادة الثانية\nعشرة:\nيطبق الحكم.\nالمادة الثالثة\nعشرة\nينشر القرار."
    anchors = scan_anchors(text, cached_regex("sa", "act"), country="sa", doctype="act")
    assert [a.akn_eid for a in anchors] == ["art_12", "art_13"]


def test_number_words_in_prose_after_complete_tens_and_hundreds() -> None:
    text = "المادة العشرون\nعشرة أيام هي مدة الاعتراض.\nالمادة المائتان\nعشرة أيام للتنفيذ."
    anchors = scan_anchors(text, cached_regex("sa", "act"), country="sa", doctype="act")
    assert [a.akn_eid for a in anchors] == ["art_20", "art_200"]


def test_digit_contents_and_word_body_share_an_address() -> None:
    text = "المادة 242\nالمادة الثانية والأربعين بعد المائتين:\nيصدر القرار."
    [article] = scan_anchors(text, cached_regex("sa", "act"), country="sa", doctype="act")
    assert article.akn_eid == "art_242"
    assert article.number == "الثانية والأربعين بعد المائتين"


def test_late_numeric_restatement_does_not_replace_the_ordinal_in_sequence() -> None:
    words = ("الحادية", "الثانية", "الثالثة", "الرابعة")
    body = "".join(f"المادة {w} والأربعين بعد المائتين:\nيطبق الحكم.\n" for w in words)
    text = body + "المادة 242:\nإعادة النص."
    anchors = scan_anchors(text, cached_regex("sa", "act"), country="sa", doctype="act")
    assert [a.akn_eid for a in anchors] == ["art_241", "art_242", "art_243", "art_244"]
    assert anchors[1].number == "الثانية والأربعين بعد المائتين"


def test_cover_and_body_agree_on_missing_ordinal() -> None:
    cover = "الفهرس\n" + "".join(f"المادة {n}\n" for n in range(201, 206))
    body = "".join(
        f"المادة {word} بعد المائتين:\nينشر القرار.\n"
        for word in ("الأولى", "الثالثة", "الرابعة", "الخامسة")
    )
    scan = scan_anchors_with_ambiguity(
        cover + body, cached_regex("sa", "act"), country="sa", doctype="act", toc_end=len(cover)
    )
    assert [s.detail["absent"] for s in scan.ambiguity if s.kind == "toc_without_body"] == [[202]]
    assert [s.detail["missing"] for s in scan.ambiguity if s.kind == "numbering_gap"] == [[202]]


def test_reindex_uses_the_same_profile_as_the_parser() -> None:
    from codify.repair.edit_ops import _reindex

    for country in ("eg", "sa"):
        xml = parse_to_akn(
            "BODY\n  ARTICLE الثانية عشرة بعد المئتين\n    يسجل القرار.\n",
            country,
            "act",
            "2025",
            "9",
            "ara",
        )
        [article] = etree.fromstring(xml.encode()).findall(".//{*}article")
        original = article.get("eId")
        assert (original == "art_212") == (country == "sa")
        _reindex(article, "chp_2", {}, country=country)
        assert article.get("eId") == f"chp_2__{original}"


def test_alternate_hundred_spellings_are_complete() -> None:
    text = (
        "المادة الثانية عشرة بعد المئتين:\nيسجل القرار.\n"
        "المادة الثالثة عشرة بعد المئة:\nينشر القرار."
    )
    anchors = scan_anchors(text, cached_regex("sa", "act"), country="sa", doctype="act")
    assert [a.akn_eid for a in anchors] == ["art_212", "art_113"]
