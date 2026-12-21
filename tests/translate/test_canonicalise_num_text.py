"""Unit tests for the write-time num-canonicalisation pass (Latin default).

`_canonicalise_num_text(root, None)` runs on the translated AKN tree and
folds every `<num>` text into the Latin canonical form:

- Arabic-Indic digits: `٥` becomes `5`.
- Abjad enumerators with a `.`/`-` separator: `أ.` becomes `a.`.
- Bare abjad letters: `أ` becomes `a`.
- Arabic ordinal words on structural containers: `الأول` becomes `1`,
  `الثاني عشر` becomes `12`. Feminine forms map to the same integer as
  the masculine so `الأولى` / `الأول` both emit `1`. Tatweel between
  letters is stripped before lookup so `الـأول` still matches.
"""

from __future__ import annotations

from lxml import etree

from codify.akn import AKN_NS
from codify.translate.write import _canonicalise_num_text


def _tree_with_nums(*nums: str) -> etree._Element:
    root = etree.Element(f"{{{AKN_NS}}}body")
    for num_text in nums:
        num = etree.SubElement(root, f"{{{AKN_NS}}}num")
        num.text = num_text
    return root


def _num_texts(root: etree._Element) -> list[str]:
    return [n.text or "" for n in root.iter(f"{{{AKN_NS}}}num")]


def test_bare_arabic_ordinal_folds_to_digit() -> None:
    root = _tree_with_nums("الأول", "الثاني", "العاشر")
    _canonicalise_num_text(root, None)
    assert _num_texts(root) == ["1", "2", "10"]


def test_compound_ordinal_folds_to_digit() -> None:
    root = _tree_with_nums("الحادي عشر", "الثاني عشر", "العشرون")
    _canonicalise_num_text(root, None)
    assert _num_texts(root) == ["11", "12", "20"]


def test_tatweel_variant_of_ordinal_still_folds() -> None:
    root = _tree_with_nums("الـأول")
    _canonicalise_num_text(root, None)
    assert _num_texts(root) == ["1"]


def test_arabic_indic_digits_still_fold() -> None:
    root = _tree_with_nums("٥", "١٢", "١")
    _canonicalise_num_text(root, None)
    assert _num_texts(root) == ["5", "12", "1"]


def test_abjad_enumerators_still_fold() -> None:
    root = _tree_with_nums("أ.", "ب-", "ج", "ه.")
    _canonicalise_num_text(root, None)
    assert _num_texts(root) == ["a.", "b-", "c", "e."]


def test_latin_text_passes_through() -> None:
    root = _tree_with_nums("1", "Article 4", "IV")
    _canonicalise_num_text(root, None)
    assert _num_texts(root) == ["1", "Article 4", "IV"]


def test_ordinal_wins_over_abjad_first_char() -> None:
    """`الأول` starts with `ا` which is in the abjad table (`a`); the
    ordinal branch runs first so the full ordinal wins the fold."""
    root = _tree_with_nums("الأول")
    _canonicalise_num_text(root, None)
    assert _num_texts(root) == ["1"]


def test_latin_labels_follow_the_order_of_each_complete_sibling_list() -> None:
    root = etree.Element(f"{{{AKN_NS}}}body")
    for sequence in (("أ.", "ب.", "ت.", "ث."), ("أ.", "ب.", "ج."), ("أ.", "ت.")):
        group = etree.SubElement(root, f"{{{AKN_NS}}}article")
        for label in sequence:
            item = etree.SubElement(group, f"{{{AKN_NS}}}point")
            etree.SubElement(item, f"{{{AKN_NS}}}num").text = label
    _canonicalise_num_text(root, "eng")
    assert _num_texts(root) == ["a.", "b.", "c.", "d.", "a.", "b.", "c.", "a.", "v."]


def test_hijai_marker_keeps_source_punctuation_and_normalises_presentation_forms() -> None:
    root = etree.Element(f"{{{AKN_NS}}}body")
    # Include a presentation-form lām late in the list. Rejecting it would
    # send the entire sequence through the traditional abjad mapping.
    labels = ["(أ)", "ب)", "( ت )", "ث–", *"جحخدذرزسشصضطظعغفقك", "ﻟـ:", *"منهوي"]
    for label in labels:
        item = etree.SubElement(root, f"{{{AKN_NS}}}point")
        etree.SubElement(item, f"{{{AKN_NS}}}num").text = label
    _canonicalise_num_text(root, "eng")
    assert _num_texts(root) == [
        "(a)",
        "b)",
        "( c )",
        "d–",
        *"efghijklmnopqrstuv",
        "w:",
        "x",
        "y",
        "z",
        "aa",
        "bb",
    ]


def test_parenthesised_abjad_markers_keep_their_punctuation() -> None:
    root = _tree_with_nums("(أ)", "ب)", "( ج )", "هـ:", "و–")
    _canonicalise_num_text(root, "English")
    assert _num_texts(root) == ["(a)", "b)", "( c )", "e:", "f–"]


def test_unknown_compound_labels_are_never_truncated() -> None:
    for target in ("English", "Hebrew"):
        root = _tree_with_nums("د-١٢", "أ.ب", "(أ، ب)", "a-42", "b.3")
        _canonicalise_num_text(root, target)
        assert _num_texts(root) == ["د-12", "أ.ب", "(أ، ب)", "a-42", "b.3"]


def test_hebrew_target_keeps_enclosure_on_source_and_legacy_latin_markers() -> None:
    root = _tree_with_nums("(أ)", "ج)", "(b)", "d)")
    _canonicalise_num_text(root, "heb")
    assert _num_texts(root) == ["(א)", "ג)", "(ב)", "ד)"]


def test_do_not_create_a_duplicate_sibling_label() -> None:
    root = etree.Element(f"{{{AKN_NS}}}body")
    for labels in (["(أ)", "(ب)", "b"], ["(أ)", "( أ )", "(ج)"]):
        article = etree.SubElement(root, f"{{{AKN_NS}}}article")
        for label in labels:
            point = etree.SubElement(article, f"{{{AKN_NS}}}point")
            etree.SubElement(point, f"{{{AKN_NS}}}num").text = label
    _canonicalise_num_text(root, "eng")
    assert _num_texts(root) == ["(a)", "(ب)", "b", "(أ)", "( أ )", "(c)"]


def test_collision_guard_covers_list_aliases_and_mixed_siblings() -> None:
    for first, second in [("indent", "point"), ("clause", "clause"), ("alinea", "subclause")]:
        root = etree.Element(f"{{{AKN_NS}}}body")
        for tag, value in [(first, "(أ)"), (second, "a")]:
            item = etree.SubElement(root, f"{{{AKN_NS}}}{tag}")
            etree.SubElement(item, f"{{{AKN_NS}}}num").text = value
        _canonicalise_num_text(root, "eng")
        assert _num_texts(root) == ["(أ)", "a"]


def test_separate_wrapper_does_not_change_hijai_numbering() -> None:
    for wrapper in ("blockList", "blockContainer", "hcontainer"):
        root = etree.Element(f"{{{AKN_NS}}}article")
        for value in ("(أ)", "(ب)", "(ت)"):
            item = etree.SubElement(root, f"{{{AKN_NS}}}point")
            etree.SubElement(item, f"{{{AKN_NS}}}num").text = value
        etree.SubElement(root, f"{{{AKN_NS}}}{wrapper}")
        _canonicalise_num_text(root, "eng")
        assert _num_texts(root) == ["(a)", "(b)", "(c)"]


def test_hijai_list_stays_intact_if_a_wrapper_would_share_a_label() -> None:
    for wrapper, label in [("blockList", "C."), ("blockContainer", "(ج)"), ("hcontainer", "c")]:
        root = etree.Element(f"{{{AKN_NS}}}article")
        for value in ("(أ)", "(ب)", "(ت)"):
            item = etree.SubElement(root, f"{{{AKN_NS}}}point")
            etree.SubElement(item, f"{{{AKN_NS}}}num").text = value
        other = etree.SubElement(root, f"{{{AKN_NS}}}{wrapper}")
        etree.SubElement(other, f"{{{AKN_NS}}}num").text = label
        for _ in range(2):
            _canonicalise_num_text(root, "eng")
            assert _num_texts(root) == ["(أ)", "(ب)", "(ت)", label]


def test_hijai_order_in_list_aliases() -> None:
    for tag in ("indent", "alinea", "clause", "subclause", "level", "proviso"):
        root = etree.Element(f"{{{AKN_NS}}}article")
        for value in ("(أ)", "(ب)", "(ت)", "(ث)"):
            item = etree.SubElement(root, f"{{{AKN_NS}}}{tag}")
            etree.SubElement(item, f"{{{AKN_NS}}}num").text = value
        _canonicalise_num_text(root, "eng")
        assert _num_texts(root) == ["(a)", "(b)", "(c)", "(d)"]


def test_marker_guard_includes_punctuation_and_bare_letters() -> None:
    for value in ("أ", "أ:", "أ.", "أ–"):
        root = etree.Element(f"{{{AKN_NS}}}article")
        for text in (value, "(a)"):
            item = etree.SubElement(root, f"{{{AKN_NS}}}indent")
            etree.SubElement(item, f"{{{AKN_NS}}}num").text = text
        _canonicalise_num_text(root, "eng")
        assert _num_texts(root) == [value, "(a)"]


def test_hijai_collision_comparison_preserves_internal_punctuation() -> None:
    for other_label, collision in [("A-A", False), ("( aa )", True), ("A*", False)]:
        root = etree.Element(f"{{{AKN_NS}}}article")
        letters = "ابتثجحخدذرزسشصضطظعغفقكلمنهو"
        for value in letters:
            item = etree.SubElement(root, f"{{{AKN_NS}}}point")
            etree.SubElement(item, f"{{{AKN_NS}}}num").text = f"({value})"
        wrapper = etree.SubElement(root, f"{{{AKN_NS}}}blockList")
        etree.SubElement(wrapper, f"{{{AKN_NS}}}num").text = other_label
        _canonicalise_num_text(root, "eng")
        assert _num_texts(root)[-2:] == ["(و)" if collision else "(aa)", other_label]


def test_collision_guard_follows_every_numbered_sibling_without_assuming_list_order() -> None:
    for tag in ("article", "section", "chapter", "rule", "recital"):
        root = etree.Element(f"{{{AKN_NS}}}body")
        for value in ("(أ)", "(ب)", "(ت)", "a"):
            item = etree.SubElement(root, f"{{{AKN_NS}}}{tag}")
            etree.SubElement(item, f"{{{AKN_NS}}}num").text = value
        _canonicalise_num_text(root, "eng")
        assert _num_texts(root) == ["(أ)", "(b)", "(v)", "a"]


def test_hijai_sequence_ignores_unnumbered_siblings_but_respects_numbered_gaps() -> None:
    for extra, third in [(None, "(c)"), ("  ", "(c)"), ("1", "(v)")]:
        root = etree.Element(f"{{{AKN_NS}}}article")
        for tag, value in [
            ("paragraph", None),
            ("point", "(أ)"),
            ("point", extra),
            ("point", "(ب)"),
            ("point", "(ت)"),
        ]:
            item = etree.SubElement(root, f"{{{AKN_NS}}}{tag}")
            if value is not None:
                etree.SubElement(item, f"{{{AKN_NS}}}num").text = value
        _canonicalise_num_text(root, "eng")
        assert _num_texts(root)[-2:] == ["(b)", third]
