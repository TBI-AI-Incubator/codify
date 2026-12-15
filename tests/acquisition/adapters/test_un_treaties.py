"""UN treaty acquirer unit tests via httpx.MockTransport and generated PDFs."""

from __future__ import annotations

import io
import subprocess
import sys
import time

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pypdf import PdfReader

import codify.acquisition.adapters  # noqa: F401  registers adapters
from codify.acquisition import (
    DiscoveryQuery,
    DocumentRef,
    get_acquirer,
    registered_kinds,
)
from codify.acquisition.adapters.un import (
    AmbiguousEnglishBlocks,
    EnglishBlockNotFound,
    UnTreatyAcquirer,
    UnTreatyMissing,
    english_pages,
    treaties,
)
from codify.acquisition.adapters.un.english_pages import (
    EnglishBlockError,
    MixedLanguagePages,
    UnclassifiedPageAfterEnglish,
    UnclassifiedPageBeforeEnglish,
    UnconfirmedEnglishPages,
    classify,
)
from codify.acquisition.adapters.un.treaties import (
    chapter_ids,
    conclusion_parts,
    cut_english,
    parse_status,
    pdf_link,
    roman_to_int,
)
from codify.jurisdictions import SourceAdapter

BASE = "https://treaties.un.org"

_EN = (
    "The Parties to this Convention agree that the lanterns shall be lit in the harbour "
    "and that each Party shall keep a register of them, which is to be open to the public."
)
_FR = (
    "Les Parties à la présente Convention conviennent que les lanternes seront allumées "
    "dans le port et que chaque Partie tiendra un registre, qui est ouvert au public."
)
_ES = (
    "Las Partes en la presente Convención acuerdan que los faroles se encenderán en el "
    "puerto y que cada Parte llevará un registro de los mismos, que es público."
)
_RU = "Государства участники настоящей Конвенции договорились о следующем порядке"
_LIST = "Done at Lantern Town. Signed: A. Smith."
_BILINGUAL_CLAUSES = (
    "The Parties shall maintain the register of lanterns in the harbour and publish it yearly. "
    "Les Parties tiennent le registre des lanternes dans le port de la ville et le publient."
)


def make_pdf(pages: list[str]) -> bytes:
    """A PDF with one Helvetica text line per page; an empty string gives a page without text."""
    objs: list[bytes] = []
    n = len(pages)
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(n))
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode())
    for i, text in enumerate(pages):
        content_id = 4 + 2 * i
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {content_id} 0 R "
            f"/Resources << /Font << /F1 << /Type /Font /Subtype /Type1 "
            f"/BaseFont /Helvetica >> >> >> >>".encode()
        )
        safe = text.encode("latin-1", "replace").decode("latin-1")
        safe = safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 9 Tf 10 700 Td ({safe}) Tj ET".encode("latin-1") if text else b""
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    out = io.BytesIO(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(f"{i} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    )
    return out.getvalue()


def test_english_block_keeps_blank_pages_inside_and_its_english_title_page() -> None:
    texts = [
        _FR,
        _FR,
        "CONVENTION ON THE HARBOUR",
        "",
        _EN,
        _EN,
        "",
        _EN,
        _EN,
        "",
        _FR,
        _ES,
    ]
    assert english_pages(texts) == list(range(2, 9))
    with pytest.raises(UnclassifiedPageBeforeEnglish):
        english_pages([_FR, _FR, "VIENNA CONVENTION", "", _EN, _EN, _FR])


def test_an_english_title_page_is_taken_but_not_a_short_page_in_another_script() -> None:
    assert english_pages([_FR, "CONVENTION ON THE HARBOUR LANTERNS", "", _EN, _EN, _FR]) == [
        1,
        2,
        3,
        4,
    ]
    assert english_pages([_FR, "(с) (d) AS -20-", _EN, _EN, _FR]) == [2, 3]


def test_blank_pages_before_the_text_are_not_claimed() -> None:
    assert english_pages([_FR, "", "", _EN, _EN, "", _ES]) == [3, 4]


def test_a_certificate_and_a_distant_stray_page_are_ignored_beside_a_dominant_block() -> None:
    texts = [_EN] * 6 + [_FR] * 4 + ["I hereby certify that this is a true copy. " + _EN]
    assert english_pages(texts) == list(range(6))
    assert english_pages([_EN] * 6 + [_FR] * 12 + [_EN]) == list(range(6))


def test_no_english_raises_and_counts_pages_without_text() -> None:
    with pytest.raises(EnglishBlockNotFound):
        english_pages([_FR, _ES, "", _RU])
    with pytest.raises(EnglishBlockNotFound, match="3 of 4 pages carry no text"):
        english_pages(["", "", "", _FR])


def test_comparable_english_blocks_raise() -> None:
    with pytest.raises(AmbiguousEnglishBlocks) as err:
        english_pages([_EN, _EN, _FR, _FR, _FR, _FR, _FR, _FR, _EN, _ES])
    assert err.value.blocks == [range(0, 2), range(8, 9)]


_GARBLED = " ".join(["xqzvk wjhtp"] * 30)


def test_garbled_pages_end_an_english_run_and_the_cut_names_them() -> None:
    texts = [_EN] * 3 + [_GARBLED] * 5 + ["I hereby certify this copy. " + _EN]
    with pytest.raises(UnclassifiedPageAfterEnglish) as err:
        english_pages(texts)
    assert err.value.page == 3


def test_an_unclassifiable_annex_is_kept_only_with_more_english_or_a_closing() -> None:
    annex = " ".join(["Item 14 Lot 9 Block"] * 12)
    # Annex pages inside the English text keep the English page after them.
    assert english_pages([_EN] * 6 + [annex, annex, _EN, _FR]) == list(range(9))
    assert english_pages([_EN] * 3 + [annex, "IN WITNESS WHEREOF", _FR]) == list(range(5))
    with pytest.raises(UnclassifiedPageAfterEnglish) as err:
        english_pages([_EN] * 3 + [annex, _FR])
    assert err.value.page == 3


def test_a_short_closing_page_stays_but_a_heading_in_no_known_language_does_not() -> None:
    assert english_pages([_EN, _EN, "Done at Geneva", _FR]) == [0, 1, 2]
    assert english_pages([_EN, _EN, "", "TITRE DE LA CONVENTION EN FRANCAIS", "", _FR]) == [0, 1]
    assert english_pages([_EN, _EN, "IN WITNESS WHEREOF", _FR]) == [0, 1, 2]
    assert english_pages([_EN, _EN, "C.N.12.1990 (Annex)", _FR]) == [0, 1]
    assert english_pages([_EN, _EN, "PROTOCOLE DE LA", "IN WITNESS WHEREOF", _FR]) == [
        0,
        1,
    ]


def test_a_signature_page_of_accented_names_after_the_text_is_kept_or_raises() -> None:
    names = "FOR THE REPUBLIC OF PERU: José Pérez FOR THE KINGDOM OF SPAIN: Ramón Núñez"
    assert english_pages([_FR, _EN, _EN, names, _FR]) == [1, 2, 3]
    crowded = "FOR PERU: José Pérez FOR SPAIN: Ramón Núñez FOR CHILE: Andrés"
    with pytest.raises(UnclassifiedPageAfterEnglish) as err:
        english_pages([_FR, _EN, _EN, crowded, _FR])
    assert err.value.page == 3
    packed = "FOR PERU: José Pérez Ramón Núñez Andrés Hervé Gaëtan Inés"
    with pytest.raises(UnclassifiedPageAfterEnglish):
        english_pages([_FR, _EN, _EN, packed, _FR])


def test_treaty_wording_about_notifications_is_not_taken_for_a_depositary_sheet() -> None:
    closing = f"{_EN} The amendment shall be circulated by depositary notification."
    assert english_pages([_EN, _EN, closing, _FR]) == [0, 1, 2]
    sheet = "Reference: C.N.12.1990.TREATIES-1 (Depositary Notification) LANTERN CONVENTION"
    assert classify(sheet) == "other"


def test_two_pages_without_text_inside_the_english_are_not_trusted() -> None:
    with pytest.raises(UnconfirmedEnglishPages):
        english_pages([_EN, "", "", _EN, _FR])


def test_a_garbled_scan_after_the_text_stays_out_despite_stray_english_words() -> None:
    scan = " ".join(["HacToaiunH npOTOKOji CTaTbH KoHBeHuHH"] * 6) + " the of"
    assert english_pages([_EN, _EN, _EN, scan, _FR]) == [0, 1, 2]


def test_facing_pages_must_alternate_single_english_and_foreign_pages() -> None:
    with pytest.raises(EnglishBlockError):
        english_pages([_EN, _FR, _EN, "", "", _EN, _FR, _EN, _FR])
    with pytest.raises(EnglishBlockError):
        english_pages([_EN, _FR, _EN, "", _EN, _FR, _EN, _FR])
    with pytest.raises(EnglishBlockError):
        english_pages([_EN, _FR, _ES] * 4)


def test_an_english_closing_between_facing_pages_is_not_dropped() -> None:
    testimonium = f"IN WITNESS WHEREOF the Parties. {_FR} {_FR}"
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages([_EN, testimonium, _EN, _FR, _EN])


def test_a_page_without_text_between_facing_pages_of_another_language_raises() -> None:
    texts = [_EN, _FR, "", _FR, _EN, _FR, "", _FR, _EN, _FR, "", _FR, _EN, _FR]
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(texts)
    short = [
        _EN,
        _FR,
        "Article 9 Done.",
        _FR,
        _EN,
        _FR,
        "Article 9 Done.",
        _FR,
        _EN,
        _FR,
    ]
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(short)


def test_pages_after_a_blank_page_past_the_text_are_still_examined() -> None:
    spanish = "Las Partes en la presente Convención acuerdan que los faroles se encenderán."
    assert english_pages([*[_EN] * 5, "", "DONE at Lantern Town", spanish, _ES]) == list(range(7))
    table = " ".join(["Item 14 Lot 9 Block"] * 12)
    with pytest.raises(UnclassifiedPageAfterEnglish) as err:
        english_pages([*[_EN] * 5, "", table, _FR, _FR])
    assert err.value.page == 6


def test_a_lone_title_match_does_not_beat_a_dominant_text_it_does_not_open() -> None:
    body = "The Parties agree that each State shall keep a register of ships, open to the public."
    rectification = (
        "PROCES-VERBAL of rectification of the original of the Convention on Harbour Lanterns "
        f"{body} {body} {body}"
    )
    texts = [
        "",
        *[body] * 40,
        *[_FR] * 12,
        rectification,
        f"{body} {body} {body}",
        *[_FR] * 4,
    ]
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(texts, title="Convention on Harbour Lanterns")


def test_short_english_blocks_still_count_against_dominance() -> None:
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages([*[_EN] * 3, *[_FR] * 12, _EN, _EN])


def test_an_annex_with_its_own_title_page_raises_rather_than_being_dropped() -> None:
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages([*[_EN] * 6, *[_FR] * 12, "ANNEX TO THE CONVENTION", _EN, _EN])


def test_numbered_instruments_in_one_english_run_are_not_published_as_one() -> None:
    texts = [
        *_instrument("PROTOCOL 1 ON HARBOUR LANTERNS"),
        *_instrument("PROTOCOL 2 ON HARBOUR LANTERNS"),
        *[_FR] * 12,
    ]
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(texts, title="Protocol 2 on Harbour Lanterns")


def test_a_folio_number_before_a_running_heading_does_not_split_facing_pages() -> None:
    for folio in ("{n}\n", "- {n} - "):
        texts = [
            x
            for n in (1, 2, 3)
            for x in (f"{folio.format(n=n)}CONVENTION ON HARBOUR LANTERNS {_EN}", _FR)
        ]
        assert english_pages(texts, title="Convention on Harbour Lanterns") == [0, 2, 4]


_TABLE = " ".join(["Item 14 Lot 9 Block"] * 12)


@pytest.mark.parametrize("token", [" UN 1203", " Rio de Janeiro", " Montréal"])
def test_one_foreign_looking_token_does_not_excuse_dropping_a_page_after_the_text(
    token: str,
) -> None:
    with pytest.raises(UnclassifiedPageAfterEnglish):
        english_pages([*[_EN] * 3, _TABLE + token, _FR])
    with pytest.raises(UnclassifiedPageAfterEnglish):
        english_pages([*[_EN] * 3, _TABLE + token, "IN WITNESS WHEREOF", _FR])


def test_facing_cuts_check_the_english_side_page_beyond_each_end() -> None:
    pairs = [_EN, _FR] * 5
    with pytest.raises(UnclassifiedPageAfterEnglish):
        english_pages([*pairs, _TABLE, _FR])
    with pytest.raises(UnclassifiedPageBeforeEnglish):
        english_pages([_TABLE, _FR, *pairs])
    with pytest.raises(UnclassifiedPageAfterEnglish):
        english_pages([*pairs, "(Signed) J. Smith", _FR])
    assert english_pages([*pairs, "Signed for the Parties", _FR]) == [0, 2, 4, 6, 8, 10]


def test_a_final_act_reciting_the_title_does_not_beat_a_larger_convention() -> None:
    body = "The Parties agree that each State shall keep a register of ships, open to the public."
    page = f"{body} {body} {body}"
    act = f"FINAL ACT of the conference, which adopted the Convention on Harbour Lanterns. {page}"
    convention = [f"COHVBNTION ON HARBOUR {page}", *[page] * 13]
    french = "Les États parties conviennent de tenir un registre des navires, ouvert au public."
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(
            [act, *[page] * 4, *[french] * 12, *convention, *[french] * 12],
            title="Convention on Harbour Lanterns",
        )


_CHINESE = "本公约缔约国同意港口的灯笼应予点亮。各缔约国应保存登记册，并向公众开放。"
# Each generated page carries its true language: E (English), F (another language),
# B (both on one page) or blank. The oracle reads only these labels, never the code's.
_TRUTH = {
    "E": [
        _EN,
        "CONVENTION ON THE HARBOUR",
        "VIENNA CONVENTION",
        "(Signed) J. Smith",
        _TABLE,
        _TABLE + " UN 1203",
        "IN WITNESS WHEREOF",
        "FOR PERU: José Pérez FOR SPAIN: Ramón Núñez FOR CHILE: Andrés",
        f"{_EN} The Secretary-General shall transmit certified true copies to all States.",
        f"{_EN} The English and French texts being equally authentic.",
        "Schedule 1 12.5 33.1 47.0 18.2 9.9 61.4 22.7 30.3 44.8 15.6 12.1 70.2 81.9 26.4 33.3",
        "Schedule 1 " + "0.1 " * 60,
        f"CERTIFIED TRUE COPY INTERNATIONAL CONVENTION ON HARBOUR LANTERNS {_EN}",
    ],
    "F": [
        _FR,
        _ES,
        _RU,
        _CHINESE,
        "CONVENTION SUR LES LANTERNES DU PORT ET DE LA RADE",
        "PROTOCOLE DE LA",
    ],
    "B": [
        " ".join([_EN, _FR, _EN, _FR]),
        f"IN WITNESS WHEREOF the Parties. {_FR} {_FR}",
        "The Parties shall maintain the register. Les Parties tiennent le registre.",
        _BILINGUAL_CLAUSES,
    ],
    "blank": [""],
}
_BLANKS_END_TEXT = 5


@st.composite
def _copies(draw: st.DrawFn) -> list[tuple[str, str]]:
    kinds = draw(
        st.lists(st.sampled_from(["E", "E", "F", "F", "B", "blank"]), min_size=1, max_size=24)
    )
    return [(k, draw(st.sampled_from(_TRUTH[k]))) for k in kinds]


@given(_copies())
@settings(max_examples=600, deadline=None)
def test_no_english_page_beside_the_cut_is_dropped_without_a_raise(
    copy: list[tuple[str, str]],
) -> None:
    truth = [k for k, _ in copy]
    try:
        pages = english_pages([t for _, t in copy])
    except EnglishBlockError:
        return
    assert all(truth[i] in ("E", "blank") for i in pages), (copy, pages)
    contiguous = pages == list(range(pages[0], pages[-1] + 1))
    # Pages a cut leaves out between kept pages must be another language.
    assert all(truth[i] == "F" for i in range(pages[0], pages[-1]) if i not in pages)
    for step, edge in ((-1, pages[0]), (1, pages[-1])):
        seen, blanks, i = 0, 0, edge + step
        while 0 <= i < len(truth) and seen < (1 if contiguous else 2):
            if truth[i] == "blank":
                blanks += 1
                if blanks >= _BLANKS_END_TEXT:
                    break
            else:
                assert truth[i] == "F", (copy, pages, i)
                seen, blanks = seen + 1, 0
            i += step


def test_a_bilingual_page_at_either_end_raises() -> None:
    bilingual = " ".join([_EN, _FR, _EN, _FR])
    with pytest.raises(MixedLanguagePages):
        english_pages([*[_EN] * 4, bilingual, _FR])
    with pytest.raises(MixedLanguagePages):
        english_pages([_FR, bilingual, *[_EN] * 4, _FR])
    testimonium = f"IN WITNESS WHEREOF the undersigned have signed this Convention. {_FR} {_FR}"
    with pytest.raises(UnclassifiedPageAfterEnglish):
        english_pages([*[_EN, _FR] * 5, testimonium, _FR])


def test_final_clause_pages_are_not_taken_for_sheets_or_foreign_pages() -> None:
    copies = f"{_EN} The Secretary-General shall transmit certified true copies to all States."
    authentic = f"{_EN} The English and French texts being equally authentic."
    assert english_pages([_FR, *[_EN] * 4, copies, authentic, _FR]) == list(range(1, 7))
    schedule = "Schedule 1 12.5 33.1 47.0 18.2 9.9 61.4 22.7 30.3 44.8 15.6 12.1 70.2 81.9 26.4"
    with pytest.raises(UnclassifiedPageAfterEnglish):
        english_pages([*[_EN, _FR] * 5, schedule, _FR])


def test_a_heading_naming_another_instrument_does_not_match_the_title() -> None:
    title = "International Convention on Harbour Lanterns"
    letterhead = "UNITED NATIONS 1961 Certified true copy XXVII-7 TREATY SERIES 1961 No. 12"
    convention = [
        f"{letterhead} INTERNATIONAL CONVENTION ON HARBOUR LANTERNS {_EN}",
        _EN,
        _EN,
    ]
    for other in ("PROTOCOL TO THE", "AMENDMENTS TO THE"):
        instrument = [
            f"{other} INTERNATIONAL CONVENTION ON HARBOUR LANTERNS {_EN}",
            _EN,
            _EN,
        ]
        texts = [*instrument, *[_FR] * 12, *convention, *[_FR] * 12]
        assert english_pages(texts, title=title) == [15, 16, 17]


def test_two_blocks_opening_with_the_title_raise() -> None:
    first = [f"INTERNATIONAL CONVENTION ON HARBOUR LANTERNS {_EN}", _EN, _EN]
    other_body = (
        "Each Contracting Party shall maintain maritime beacons, publish seasonal charts, "
        "inspect coastal lighthouses, and notify the Secretary-General of any harbour "
        "regulation adopted under this Protocol within ninety days of entry into force."
    )
    second = [
        f"INTERNATIONAL CONVENTION ON HARBOUR LANTERNS {other_body}",
        other_body,
        other_body,
    ]
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(
            [*first, *[_FR] * 12, *second, *[_FR] * 12],
            title="International Convention on Harbour Lanterns",
        )


def test_duplicate_identical_english_copy_is_deduplicated() -> None:
    block = [f"AMENDMENT TO THE HARBOUR PROTOCOL {_EN}", _EN, _EN]
    assert english_pages(
        [*block, *[_FR] * 8, *block, *[_FR] * 8],
        title="Amendment to the Harbour Protocol",
    ) == [0, 1, 2]


@pytest.mark.parametrize("heading", ["PROTOCOLE DE LA", "ACCORD RELATIF"])
def test_a_short_foreign_heading_inside_the_english_raises(heading: str) -> None:
    with pytest.raises(MixedLanguagePages):
        english_pages([*[_EN] * 3, heading, *[_EN] * 3, _FR])


@pytest.mark.parametrize(
    "bilingual",
    [
        "The Parties shall maintain the register. Les Parties tiennent le registre.",
        _BILINGUAL_CLAUSES,
    ],
)
def test_a_bilingual_page_with_little_english_inside_the_english_raises(
    bilingual: str,
) -> None:
    with pytest.raises(MixedLanguagePages):
        english_pages([_EN, bilingual, _EN, _FR])


def test_a_bilingual_clause_page_before_the_english_raises() -> None:
    with pytest.raises(UnclassifiedPageBeforeEnglish):
        english_pages([_BILINGUAL_CLAUSES, _EN, _EN, _FR])


def test_a_multilingual_title_page_before_the_english_is_left_out() -> None:
    title_page = (
        "CONVENTION ON THE LIGHTING OF LANTERNS OF THE HARBOUR CONVENTION CONCERNANT LA "
        "LUMIERE DE LANTERNES DE PORT CONVENCION SOBRE LA LUZ DE FAROLES DE PUERTO MARITIMO"
    )
    assert english_pages([title_page, _EN, _EN, _FR]) == [1, 2]


def test_garbled_ocr_with_a_stray_foreign_word_stays_inside_the_english() -> None:
    ocr = " ".join(["(3-d~tby1 l.l-di- the of 4-bu~ene) de"] * 8)
    assert english_pages([_EN, _EN, ocr, _EN, _EN, _FR]) == [0, 1, 2, 3, 4]


def test_a_bilingual_page_between_facing_pages_raises() -> None:
    bilingual = " ".join([_EN, _FR, _FR, _FR])
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages([_EN, _FR, _EN, bilingual, _EN, _FR])


def test_a_sole_block_whose_heading_names_another_instrument_raises() -> None:
    protocol = f"PROTOCOL TO THE INTERNATIONAL CONVENTION ON HARBOUR LANTERNS {_EN}"
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(
            [protocol, _EN, _EN, _FR],
            title="International Convention on Harbour Lanterns",
        )


def test_a_facing_cut_extended_to_a_closing_keeps_the_blank_page_it_crosses() -> None:
    assert english_pages([*[_EN, _FR] * 3, "", "IN WITNESS WHEREOF", _FR]) == [
        0,
        2,
        4,
        6,
        7,
    ]


def test_treaty_headings_mark_instruments_but_treaty_series_is_letterhead() -> None:
    ep = sys.modules["codify.acquisition.adapters.un.english_pages"]
    assert ep._heading(f"UNITED NATIONS TREATY SERIES No. 12 TREATY ON LANTERN OIL {_EN}") == (
        "TREATY ON LANTERN OIL"
    )
    texts = [
        *_instrument("CONVENTION ON HARBOUR LANTERNS"),
        *_instrument("TREATY ON LANTERN OIL"),
        *[_FR] * 12,
    ]
    for title in ("Treaty on Lantern Oil", "Convention on Harbour Lanterns"):
        with pytest.raises(AmbiguousEnglishBlocks):
            english_pages(texts, title=title)


def test_a_decimal_schedule_beside_facing_pages_raises_rather_than_being_dropped() -> None:
    with pytest.raises(UnclassifiedPageAfterEnglish):
        english_pages([*[_EN, _FR] * 5, "Schedule 1 " + "0.1 " * 60, _FR])


@pytest.mark.parametrize(
    "title",
    ["International Convention on Harbour Lanterns", "Treaty on Harbour Lanterns"],
)
def test_certified_true_copy_above_the_title_is_not_a_depositary_sheet(
    title: str,
) -> None:
    texts = [_FR, f"CERTIFIED TRUE COPY {title.upper()} {_EN}", _EN, _EN, _EN, _FR]
    assert english_pages(texts, title=title) == [1, 2, 3, 4]


def test_a_one_page_block_opening_with_the_title_beside_a_longer_one_raises() -> None:
    heading = "INTERNATIONAL CONVENTION ON HARBOUR LANTERNS"
    texts = [
        f"{heading} {_EN}",
        _EN,
        _EN,
        *[_FR] * 12,
        f"{heading} {_EN}"[:150],
        *[_FR] * 12,
    ]
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(texts, title="International Convention on Harbour Lanterns")


@pytest.mark.parametrize("prefix", ["TITLE:", "ENGLISH"])
def test_two_blocks_opening_with_a_prefixed_title_raise(prefix: str) -> None:
    first = [f"{prefix} INTERNATIONAL CONVENTION ON HARBOUR LANTERNS {_EN}", _EN, _EN]
    other_body = (
        "Each Contracting Party shall maintain maritime beacons, publish seasonal charts, "
        "inspect coastal lighthouses, and notify the Secretary-General of any harbour "
        "regulation adopted under this Protocol within ninety days of entry into force."
    )
    second = [
        f"{prefix} INTERNATIONAL CONVENTION ON HARBOUR LANTERNS {other_body}",
        other_body,
        other_body,
    ]
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(
            [*first, *[_FR] * 12, *second, *[_FR] * 12],
            title="International Convention on Harbour Lanterns",
        )


def test_letterhead_does_not_hide_a_change_of_instrument() -> None:
    letterhead = "UNITED NATIONS 1961 Certified true copy XXVII-7 TREATY SERIES 1961 No. 12"
    run = [
        *_instrument(f"{letterhead} CONVENTION ON HARBOUR LANTERNS"),
        *_instrument(f"{letterhead} PROTOCOL ON LANTERN OIL"),
        *[_FR] * 12,
    ]
    facing: list[str] = []
    for part in ("OIL", "WICKS", "GLASS"):
        facing += [f"{letterhead} PROTOCOL ON LANTERN {part} {_EN}", _FR]
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(run, title="Protocol on Lantern Oil")
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(facing, title="Protocol on Lantern Wicks")


@pytest.mark.parametrize(
    "page",
    [
        "(Signed) J. McDonald",
        "For El Salvador: J. de la Cruz",
        "Peru: ........................",
    ],
)
def test_names_and_dot_leaders_beside_the_cut_are_not_foreign(page: str) -> None:
    ep = sys.modules["codify.acquisition.adapters.un.english_pages"]
    assert not ep._strongly_other(page)
    with pytest.raises(UnclassifiedPageAfterEnglish):
        english_pages([*[_EN] * 4, page, _FR])
    with pytest.raises(UnclassifiedPageAfterEnglish):
        english_pages([*[_EN, _FR] * 5, page, _FR])


def test_title_scoring_stays_fast_on_a_long_facing_copy() -> None:
    texts: list[str] = []
    for n in range(3000):
        texts += [f"PROTOCOL {n} ON HARBOUR LANTERNS {_EN}", _FR]
    started = time.monotonic()
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(texts, title="Protocol 7 on Harbour Lanterns")
    assert time.monotonic() - started < 2


def test_facing_pages_keep_the_english_and_drop_the_other_language() -> None:
    texts = ["", _EN, _FR, _EN, _FR, _EN, _FR, _EN, _FR, ""]
    assert english_pages(texts) == [1, 3, 5, 7]


def test_facing_pages_keep_an_english_closing_page_after_the_last_english_page() -> None:
    texts = [_EN, _FR, _EN, _FR, _EN, "IN WITNESS WHEREOF", _FR]
    assert english_pages(texts) == [0, 2, 4, 5]


def test_short_instruments_in_a_row_are_not_taken_for_facing_pages() -> None:
    texts = [*[_EN, _EN, _FR, _FR] * 3]
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(texts)


def test_pages_printing_english_beside_another_language_raise() -> None:
    bilingual = " ".join([_EN, _FR, _EN, _FR])
    with pytest.raises(MixedLanguagePages) as err:
        english_pages([_FR, "LANTERN CONVENTION", *[bilingual] * 4, _FR])
    assert err.value.pages == [2, 3, 4, 5]
    page = " ".join([_EN] * 3)
    with pytest.raises(MixedLanguagePages) as err:
        english_pages([_FR, *[page] * 6, bilingual, page, _FR])
    assert err.value.pages == [7]


def test_bilingual_pages_beside_the_chosen_text_raise() -> None:
    page = " ".join([_EN] * 3)
    bilingual = " ".join([_EN, _FR, _EN, _FR])
    with pytest.raises(MixedLanguagePages) as err:
        english_pages([*[page] * 4, bilingual, bilingual, _FR])
    assert err.value.pages == [4, 5]
    with pytest.raises(MixedLanguagePages) as err:
        english_pages([*[page] * 6, bilingual, *[""] * 10, page, _FR])
    assert err.value.pages == [6]


def _instrument(heading: str) -> list[str]:
    return [f"{heading} {_EN}", _EN, _EN]


def test_the_title_picks_one_instrument_from_a_copy_holding_several() -> None:
    texts = [
        *_instrument("CONVENTION ON HARBOUR LANTERNS"),
        *[_FR] * 12,
        *_instrument("PROTOCOL ON LANTERN OIL"),
        *[_FR] * 12,
    ]
    assert english_pages(texts, title="Convention on Harbour Lanterns") == [0, 1, 2]
    assert english_pages(texts, title="Protocol on Lantern Oil") == [15, 16, 17]
    assert english_pages(texts, title="Protocol on Lantern Oil<superscript>1</superscript>") == [
        15,
        16,
        17,
    ]
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(texts, title="Agreement on Bridges")


def test_a_brief_instrument_named_by_the_title_is_not_passed_over() -> None:
    protocol = "PROTOCOL ON LANTERN OIL The Parties shall keep the oil in the store of the harbour."
    texts = [
        *_instrument("CONVENTION ON HARBOUR LANTERNS"),
        *[_FR] * 12,
        protocol,
        *[_FR] * 12,
    ]
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(texts, title="Protocol on Lantern Oil")
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(
            [*[_EN] * 9, *[_FR] * 12, protocol, *[_FR] * 12],
            title="Protocol on Lantern Oil",
        )


def test_one_page_instruments_each_with_a_translation_are_not_merged_as_facing_pages() -> None:
    texts: list[str] = []
    for part in ("OIL", "WICKS", "GLASS"):
        texts += [f"PROTOCOL ON LANTERN {part} {_EN}", _FR]
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(texts, title="Protocol on Lantern Wicks")


def test_short_title_pages_mark_instruments_between_facing_pages() -> None:
    texts: list[str] = []
    for part in ("OIL", "WICKS", "GLASS"):
        texts += [f"PROTOCOL ON LANTERN {part}", _EN, _FR]
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(texts, title="Protocol on Lantern Wicks")


def test_two_instruments_in_one_english_run_are_not_published_as_one() -> None:
    texts = [
        *_instrument("CONVENTION ON HARBOUR LANTERNS"),
        *_instrument("PROTOCOL ON LANTERN OIL"),
        *[_FR] * 12,
    ]
    for title in ("Protocol on Lantern Oil", "Convention on Harbour Lanterns"):
        with pytest.raises(AmbiguousEnglishBlocks):
            english_pages(texts, title=title)


def test_facing_instruments_with_numbered_or_similar_headings_are_not_merged() -> None:
    numbered: list[str] = []
    similar: list[str] = []
    for n, part in (("1", "OIL"), ("2", "WICKS"), ("3", "GLASS")):
        numbered += [f"PROTOCOL {n} ON HARBOUR LANTERNS {_EN}", _FR]
        similar += [f"PROTOCOL ON HARBOUR LANTERN {part} {_EN}", _FR]
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(numbered, title="Protocol 2 on Harbour Lanterns")
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(similar, title="Protocol on Harbour Lantern Wicks")


def test_a_running_heading_on_facing_pages_does_not_split_the_text() -> None:
    texts = [f"CONVENTION ON HARBOUR LANTERNS {_EN}", _FR] * 3
    assert english_pages(texts, title="Convention on Harbour Lanterns") == [0, 2, 4]


def test_an_annex_after_the_chosen_text_raises_rather_than_being_dropped() -> None:
    texts = [*[_EN] * 10, *[_FR] * 12, f"ANNEX I {_EN}", _EN, _EN]
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(texts)


def test_a_short_english_page_near_the_choice_raises() -> None:
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages([*[_EN] * 6, _FR, _FR, f"ANNEX {_EN}", _FR])


def test_a_cut_mostly_without_text_is_not_trusted() -> None:
    with pytest.raises(UnconfirmedEnglishPages):
        english_pages([_EN, "", "", "", _EN, _FR])


def test_classify_reads_other_scripts_and_their_latin_ocr_as_not_english() -> None:
    assert classify(_EN) == "en"
    assert classify(_FR) == "other"
    assert classify(_RU) == "other"
    assert classify(f"{_EN} {_RU}") != "en"
    chinese = (
        "本公约缔约国同意港口的灯笼应予点亮。各缔约国应保存登记册，并向公众开放。灯笼应予维护。"
    )
    assert classify(f"{_EN} {chinese}") != "en"
    assert classify(" ".join([_EN] * 4 + [_FR])) != "en"
    cyrillic_as_latin = " ".join(["HacToaiunH npOTOKOji CTaTbH KoHBeHuHH"] * 6)
    assert classify(cyrillic_as_latin) == "other"
    scatter = " ".join(["~ f t! r~ l c ;:. i e ~ f t t E r ~ l t i j k ~ c a b d g h the"] * 12)
    assert classify(scatter) != "en"
    assert classify("DOCUMENT INFORMATION FILE NAME : Ch_I_1 VOLUME : VOL-1") == "other"


def test_the_client_takes_the_acquirers_pace_when_the_config_sets_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    def fake(adapter: object, **kwargs: object) -> httpx.AsyncClient:
        seen.update(kwargs)
        return httpx.AsyncClient()

    monkeypatch.setattr("codify.acquisition.adapters.un.treaties.make_polite_client", fake)
    UnTreatyAcquirer(SourceAdapter(kind="un_treaties", name="x", base_url=BASE))
    profile = seen["profile"]
    assert (profile.rate_limit_per_minute, profile.concurrency) == (30, 1)  # type: ignore[attr-defined]


def test_roman_numerals() -> None:
    assert [roman_to_int(s) for s in ("IV", "XXVII", "XXIX", "XVIII")] == [
        4,
        27,
        29,
        18,
    ]


def test_chapter_ids_are_unique_and_keep_protocol_suffixes() -> None:
    html = (
        '<a href="ViewDetails.aspx?src=TREATY&mtdsg_no=IV-4&chapter=4">x</a>'
        '<a href="ViewDetails.aspx?src=TREATY&amp;mtdsg_no=IV-11-A&amp;chapter=4">y</a>'
        '<a href="ViewDetails.aspx?src=TREATY&mtdsg_no=IV-4&chapter=4&clang=_en">dup</a>'
    )
    assert chapter_ids(html) == ["IV-4", "IV-11-a"]


def test_status_fields_and_conclusion() -> None:
    xml = (
        '<?xml version="1.0" encoding="ISO-8859-1"?><Document><Treaty><Header><ExternalData>'
        "<Titlesect>Lantern\n Convention</Titlesect>"
        "<Conclusion>Lantern Town, 16 December 1966</Conclusion>"
        "<EIF><Label>Entry into force</Label><Labeltext>1 May 1970</Labeltext></EIF>"
        "<Registration><Label>Registration</Label><Labeltext>1 May 1970, No. 1</Labeltext>"
        "</Registration><TreatyText><Label>Text</Label><Text>UNTS vol. 9, p. 1</Text></TreatyText>"
        "</ExternalData></Header><Participants><Titlesect>Ignored</Titlesect></Participants>"
        "</Treaty></Document>"
    ).encode("latin-1")
    assert parse_status(xml) == {
        "title": "Lantern Convention",
        "conclusion": "Lantern Town, 16 December 1966",
        "entry_into_force": "1 May 1970",
        "registration": "1 May 1970, No. 1",
        "treaty_text": "UNTS vol. 9, p. 1",
    }
    assert conclusion_parts("Lantern Town, 16 December 1966") == ("Lantern Town", 1966)
    assert conclusion_parts("") == ("", 0)


def test_protocol_title_comes_from_the_subtitle() -> None:
    xml = b"<D><ExternalData><Subtitlesect>Amendment to article 4</Subtitlesect></ExternalData></D>"
    assert parse_status(xml) == {"title": "Amendment to article 4"}


def test_a_footnote_mark_is_dropped_from_the_title() -> None:
    xml = b"<D><ExternalData><Titlesect>Lantern Agreement, 2010*</Titlesect></ExternalData></D>"
    assert parse_status(xml) == {"title": "Lantern Agreement, 2010"}


def test_pdf_link_found_in_details_page() -> None:
    html = (
        '<a href="/doc/Publication/MTDSG/Volume%20I/Chapter%20IV/IV-4.en.pdf">status</a>'
        '<a id="x_hypCTC" href="/doc/Treaties/1976/x%2006-17%20AM/Ch_IV_04.pdf" target="_b">T</a>'
    )
    assert pdf_link(html) == "/doc/Treaties/1976/x%2006-17%20AM/Ch_IV_04.pdf"
    assert pdf_link('<a id="x_hypCTC" href="/doc/Publication/CTC/charter.pdf">T</a>') == (
        "/doc/Publication/CTC/charter.pdf"
    )
    assert pdf_link("<p>none</p>") is None


_PDF = make_pdf([_FR, _FR, _EN, "", _EN, _ES, _RU])
_CHAPTER = (
    '<a href="ViewDetails.aspx?src=TREATY&mtdsg_no=IV-4&chapter=4">a</a>'
    '<a href="ViewDetails.aspx?src=TREATY&mtdsg_no=XXVII-7-d&chapter=27">b</a>'
)
_STATUS = {
    "IV-4": "<D><ExternalData><Titlesect>Lantern Convention</Titlesect>"
    "<Conclusion>Lantern Town, 16 December 1966</Conclusion></ExternalData></D>",
    "XXVII-7-d": "<D><ExternalData><Titlesect>Harbour Accord</Titlesect>"
    "<Conclusion>Harbour City, 12 December 2015</Conclusion></ExternalData></D>",
}


def _handler(request: httpx.Request) -> httpx.Response:
    url = request.url
    if url.path == "/Pages/Treaties.aspx":
        return httpx.Response(200, text=_CHAPTER if url.params["id"] == "4" else "<p></p>")
    if url.path.endswith(".en.xml"):
        mtdsg = url.path.rsplit("/", 1)[-1].removesuffix(".en.xml")
        volume = "Volume I" if "Volume%20I/" in str(url) else "Volume II"
        expected = "Volume I" if mtdsg == "IV-4" else "Volume II"
        if mtdsg in _STATUS and volume == expected:
            return httpx.Response(200, content=_STATUS[mtdsg].encode())
        if volume == "Volume I":
            return httpx.Response(200, content=b"<Document><Treaty><Header/></Treaty></Document>")
        return httpx.Response(404)
    if url.path == "/Pages/ViewDetails.aspx":
        assert url.params["mtdsg_no"] in _STATUS
        return httpx.Response(
            200, text='<a id="a_hypCTC" href="/doc/Treaties/x/Ch_IV_04.pdf">t</a>'
        )
    if url.path == "/doc/Treaties/x/Ch_IV_04.pdf":
        return httpx.Response(200, content=_PDF)
    return httpx.Response(500)


def _acquirer() -> UnTreatyAcquirer:
    adapter = SourceAdapter(
        kind="un_treaties",
        name="un-treaty-collection",
        base_url=BASE,
        rate_limit_per_minute=30,
    )
    return UnTreatyAcquirer(
        adapter, client=httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    )


def test_kind_is_registered_and_config_resolves() -> None:
    assert "un_treaties" in registered_kinds()
    assert type(get_acquirer("un", kind="un_treaties")).__name__ == "UnTreatyAcquirer"


@pytest.mark.asyncio
async def test_discover_reads_status_from_either_volume() -> None:
    refs = [r async for r in _acquirer().discover(DiscoveryQuery())]
    assert [(r.doctype, r.year, r.number) for r in refs] == [
        ("treaty", 1966, "iv-4"),
        ("treaty", 2015, "xxvii-7-d"),
    ]
    assert refs[1].extra["mtdsg_no"] == "XXVII-7-d"
    assert refs[1].extra["chapter"] == "27"
    assert refs[0].extra["title"] == "Lantern Convention"
    assert refs[0].extra["place"] == "Lantern Town"


@pytest.mark.asyncio
async def test_discover_honours_limit_and_year_filter() -> None:
    assert len([r async for r in _acquirer().discover(DiscoveryQuery(limit=1))]) == 1
    refs = [r async for r in _acquirer().discover(DiscoveryQuery(year_from=2000))]
    assert [r.number for r in refs] == ["xxvii-7-d"]


@pytest.mark.asyncio
async def test_fetch_returns_the_english_pages_only() -> None:
    ref = DocumentRef(jurisdiction_code="un", doctype="treaty", year=1966, number="iv-4")
    doc = await _acquirer().fetch(ref)
    assert doc.frbr_work_uri == "/akn/un/act/treaty/1966/iv-4"
    assert doc.licence == "un_attribution"
    assert doc.source_url.endswith("mtdsg_no=IV-4&chapter=4&clang=_en")
    body = doc.primary()
    assert (body.media_type, body.language, body.role) == (
        "application/pdf",
        "eng",
        "primary",
    )
    pages = PdfReader(io.BytesIO(body.content)).pages
    assert len(pages) == 3
    assert "lanterns" in (pages[0].extract_text() or "")
    meta = doc.upstream_metadata
    assert (
        meta["total_pages"],
        meta["english_first_page"],
        meta["english_last_page"],
    ) == (7, 3, 5)
    assert meta["english_pages_without_text"] == 1
    assert meta["title"] == "Lantern Convention"


def test_cut_english_takes_the_instrument_the_title_names() -> None:
    pdf = make_pdf(
        [
            *_instrument("CONVENTION ON HARBOUR LANTERNS"),
            *[_FR] * 12,
            *_instrument("PROTOCOL ON LANTERN OIL"),
            *[_FR] * 12,
        ]
    )
    body, stats = cut_english(pdf, "Protocol on Lantern Oil")
    assert (stats["english_first_page"], stats["english_last_page"]) == (16, 18)
    assert "PROTOCOL ON LANTERN OIL" in (PdfReader(io.BytesIO(body)).pages[0].extract_text() or "")


_SCANNED = [_FR, "", "", "", "", "", _ES]
_SCANNED_READ = {1: _FR, 2: _EN, 3: _EN, 4: _EN, 5: _FR}


def _fake_tesseract(
    monkeypatch: pytest.MonkeyPatch,
    read: dict[int, str],
    *,
    binary: str | None = "tesseract",
) -> list[list[int]]:
    asked: list[list[int]] = []

    def scans(found: str, pdf: bytes, pages: list[int]) -> dict[int, str]:
        asked.append(pages)
        return {i: read.get(i, "") for i in pages}

    monkeypatch.setattr(treaties, "_tesseract", lambda: binary)
    monkeypatch.setattr(treaties, "_read_scans", scans)
    return asked


def test_cut_english_reads_the_language_of_pages_without_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _fake_tesseract(monkeypatch, _SCANNED_READ)
    body, stats = cut_english(make_pdf(_SCANNED))
    assert asked == [[1, 2, 3, 4, 5]]
    assert (stats["english_first_page"], stats["english_last_page"]) == (3, 5)
    assert (stats["english_pages_without_text"], stats["pages_read_by_tesseract"]) == (
        3,
        5,
    )
    assert all(not (p.extract_text() or "").strip() for p in PdfReader(io.BytesIO(body)).pages)


def test_cut_english_without_tesseract_raises_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _fake_tesseract(monkeypatch, _SCANNED_READ, binary=None)
    with pytest.raises(EnglishBlockNotFound):
        cut_english(make_pdf(_SCANNED))
    assert asked == []


def test_cut_english_keeps_tesseract_for_copies_the_text_layer_cuts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _fake_tesseract(monkeypatch, _SCANNED_READ)
    _, stats = cut_english(_PDF)
    assert asked == []
    assert stats["pages_read_by_tesseract"] == 0


def test_cut_english_raises_when_the_scans_read_as_no_english(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_tesseract(monkeypatch, {i: _FR for i in range(1, 6)})
    with pytest.raises(EnglishBlockNotFound):
        cut_english(make_pdf(_SCANNED))


def test_cut_english_raises_when_no_page_lacks_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _fake_tesseract(monkeypatch, _SCANNED_READ)
    with pytest.raises(EnglishBlockNotFound):
        cut_english(make_pdf([_FR, _ES, _FR]))
    assert asked == []


def test_cut_english_raises_the_cut_error_when_tesseract_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(binary: str, pdf: bytes, pages: list[int]) -> dict[int, str]:
        raise subprocess.TimeoutExpired(binary, 120)

    monkeypatch.setattr(treaties, "_tesseract", lambda: "tesseract")
    monkeypatch.setattr(treaties, "_read_scans", fail)
    with pytest.raises(EnglishBlockNotFound) as raised:
        cut_english(make_pdf(_SCANNED))
    assert isinstance(raised.value.__cause__, subprocess.TimeoutExpired)


@pytest.mark.parametrize(
    ("listed", "found"), [("eng fra spa chi_sim", True), ("eng fra spa", False)]
)
def test_tesseract_missing_a_language_counts_as_absent(
    monkeypatch: pytest.MonkeyPatch, listed: str, found: bool
) -> None:
    out = f'List of available languages in "/x":\n{listed.replace(" ", chr(10))}\n'
    monkeypatch.setattr(treaties.shutil, "which", lambda _: "/x/tesseract")
    monkeypatch.setattr(
        treaties.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, out, ""),
    )
    assert (treaties._tesseract() == "/x/tesseract") is found


def test_tesseract_that_will_not_answer_counts_as_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def hang(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired("tesseract", 120)

    monkeypatch.setattr(treaties.shutil, "which", lambda _: "/x/tesseract")
    monkeypatch.setattr(treaties.subprocess, "run", hang)
    assert treaties._tesseract() is None


@pytest.mark.skipif(treaties._tesseract() is None, reason="needs Tesseract and its languages")
def test_read_scans_reads_an_image_page() -> None:
    from PIL import Image, ImageDraw, ImageFont

    page = Image.new("L", (1275, 1650), 255)
    words = _EN.split()
    lines = [" ".join(words[k : k + 7]) for k in range(0, len(words), 7)]
    ImageDraw.Draw(page).multiline_text(
        (100, 150),
        "\n".join(lines),
        fill=0,
        font=ImageFont.load_default(size=40),
        spacing=20,
    )
    pdf = io.BytesIO()
    page.save(pdf, format="PDF", resolution=150)
    binary = treaties._tesseract()
    assert binary is not None
    read = treaties._read_scans(binary, pdf.getvalue(), [0])
    assert classify(read[0]) == "en"


@pytest.mark.asyncio
async def test_fetch_without_a_certified_text_link_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/Pages/ViewDetails.aspx":
            return httpx.Response(200, text="<p>nothing</p>")
        return _handler(request)

    adapter = SourceAdapter(kind="un_treaties", name="x", base_url=BASE, rate_limit_per_minute=30)
    acquirer = UnTreatyAcquirer(
        adapter, client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    ref = DocumentRef(jurisdiction_code="un", doctype="treaty", year=1966, number="iv-4")
    with pytest.raises(UnTreatyMissing):
        await acquirer.fetch(ref)


@pytest.mark.asyncio
async def test_ids_lists_the_chapters_without_reading_status() -> None:
    assert await _acquirer().ids() == ["IV-4", "XXVII-7-d"]


@pytest.mark.asyncio
async def test_fetch_asks_for_every_page_to_be_read_by_vision() -> None:
    ref = DocumentRef(jurisdiction_code="un", doctype="treaty", year=0, number="iv-4")
    doc = await _acquirer().fetch(ref)
    assert doc.ocr_required is True
    assert doc.ref.year == 1966
    assert doc.official is not None and doc.official.work_id == "IV-4"


def test_bilingual_testimonium_after_english_ends_the_cut() -> None:
    closing = (
        "EN FOI DE QUOI les plénipotentiaires ont signé le présent Protocole. "
        "IN FAITH WHEREOF the plenipotentiaries have signed the present Protocol. "
        "FAIT à Genève, le treize juillet mil neuf cent trente et un."
    )
    assert english_pages([_FR, _EN, _EN, closing, _FR]) == [1, 2]


def test_stray_english_tokens_on_long_foreign_facing_page_do_not_break_facing() -> None:
    long_fr = f"{_FR} {_FR} {_FR} {_FR} the of and to"
    pages = [_FR, _EN, long_fr, _EN, long_fr, _EN, _FR]
    assert english_pages(pages) == [1, 3, 5]


def test_internal_numeric_table_between_english_runs_is_bridged() -> None:
    table = "SCHEDULE A " + " ".join(f"{k} 12345 67890 0.25" for k in range(30))
    pages = [_FR, _EN, _EN, _EN, table, table, table, table, _EN, _EN, _FR]
    assert english_pages(pages) == list(range(1, 10))


def test_conference_banner_title_page_picks_sole_instrument_in_omnibus() -> None:
    banner = "UNITED NATIONS CONFERENCE ON THE LAW OF THE SEA CONVENTION ON THE HIGH SEAS 1958"
    other = "UNITED NATIONS CONFERENCE ON THE LAW OF THE SEA CONVENTION ON FISHING 1958"
    pages = [
        _FR,
        banner,
        _EN,
        _EN,
        *[_FR] * 12,
        other,
        _EN,
        _EN,
        *[_FR] * 12,
    ]
    assert english_pages(pages, title="Convention on the High Seas") == [1, 2, 3]


def test_later_protocol_past_bilingual_signatories_does_not_block_cut() -> None:
    sigs = (
        "FOR FRANCE: POUR LA FRANCE: FOR NORWAY: POUR LA NORVEGE: "
        "FOR BELGIUM: POUR LA BELGIQUE: Sous réserve de ratification"
    )
    pages = [
        _FR,
        f"CONVENTION ON THE CONTINENTAL SHELF {_EN}",
        _EN,
        _EN,
        *[_FR] * 10,
        sigs,
        sigs,
        f"Annex V OPTIONAL PROTOCOL OF SIGNATURE {_EN}",
        _EN,
        *[_FR] * 10,
    ]
    assert english_pages(pages, title="Convention on the Continental Shelf") == [
        1,
        2,
        3,
    ]


def test_short_title_cover_page_with_ocr_split_is_taken() -> None:
    cover = "COMPREHENSIVE NUCLEAR-TEST-BAN TREATY UN ITED NATIONS 1996"
    pages = [_FR, cover, "", _EN, _EN, _EN, _FR]
    assert english_pages(pages, title="Comprehensive Nuclear-Test-Ban Treaty") == [
        1,
        2,
        3,
        4,
        5,
    ]


def test_bilingual_page_with_roman_article_is_not_dropped_as_closing() -> None:
    closing = (
        f"ARTICLE XII {_EN} {_FR} "
        "EN FOI DE QUOI les plénipotentiaires ont signé le présent Protocole. "
        "IN FAITH WHEREOF the plenipotentiaries have signed the present Protocol."
    )
    with pytest.raises(EnglishBlockError):
        english_pages([_FR, _EN, _EN, closing, _FR])


def test_mixed_case_final_act_does_not_win_clear_sole_title_match() -> None:
    final_act = [
        f"Final Act of the Conference on the International Convention on Harbour Lanterns {_EN}",
        _EN,
        _EN,
    ]
    other = [_EN, _EN, _EN]
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(
            [*final_act, *[_FR] * 12, *other, *[_FR] * 12],
            title="International Convention on Harbour Lanterns",
        )


def test_repetitive_foreign_prose_between_english_runs_is_not_bridged() -> None:
    foreign = "Liste de ports et de quais. " * 12
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages([_FR, _EN, _EN, foreign, _EN, _EN, _FR])


def test_blocks_differing_only_by_a_number_are_not_deduplicated() -> None:
    first = [f"AMENDMENT TO THE HARBOUR PROTOCOL {_EN} within 30 days.", _EN]
    second = [f"AMENDMENT TO THE HARBOUR PROTOCOL {_EN} within 90 days.", _EN]
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(
            [*first, *[_FR] * 8, *second, *[_FR] * 8],
            title="Amendment to the Harbour Protocol",
        )


def test_plain_annex_past_bilingual_signatories_still_raises() -> None:
    sigs = (
        "FOR FRANCE: POUR LA FRANCE: FOR NORWAY: POUR LA NORVEGE: "
        "FOR BELGIUM: POUR LA BELGIQUE: Sous réserve de ratification"
    )
    pages = [
        _FR,
        f"CONVENTION ON HARBOUR LANTERNS {_EN}",
        _EN,
        _EN,
        *[_FR] * 10,
        sigs,
        f"ANNEX I TECHNICAL STANDARDS {_EN}",
        _EN,
        *[_FR] * 10,
    ]
    with pytest.raises(AmbiguousEnglishBlocks):
        english_pages(pages, title="Convention on Harbour Lanterns")


def test_bilingual_title_cover_before_english_is_skipped() -> None:
    cover = (
        "Convention on Harbour Lanterns Adopted by the General Assembly\n"
        "Convention sur les lanternes du port Approuvée par l'Assemblée générale des Nations Unies"
    )
    pages = [cover, f"CONVENTION ON HARBOUR LANTERNS {_EN}", _EN, _FR]
    assert english_pages(pages, title="Convention on Harbour Lanterns") == [1, 2]


def test_english_annex_separated_by_other_languages_is_joined() -> None:
    pages = [
        _FR,
        f"PROTOCOL AMENDING THE HARBOUR LANTERNS CONVENTION {_EN}",
        _EN,
        *[_FR] * 12,
        f"ANNEX TO THE PROTOCOL AMENDING THE HARBOUR LANTERNS CONVENTION {_EN}",
        _EN,
        *[_FR] * 4,
    ]
    assert english_pages(pages, title="Protocol amending the Harbour Lanterns Convention") == [
        1,
        2,
        15,
        16,
    ]


def test_english_signatory_pages_with_foreign_note_do_not_block_cut() -> None:
    sig_with_note = (
        "FOR AFGHANISTAN: A. HAIDER\nFOR AUSTRALIA: P. HASLUCK\nFOR BELGIUM: J. GRAEFFE\n"
        "Note du Secrétariat des Nations Unies: les signatures ont été apposées le 4 décembre "
        "avec les représentants des Gouvernements et des plénipotentiaires."
    )
    sig_cont = "FOR BURMA: U. NU\nFOR CANADA: J. NICHOLSON\nFOR CEYLON: W. TENNEKOON\n" + _EN[:0]
    pages = [
        _FR,
        f"AGREEMENT ESTABLISHING THE HARBOUR BANK {_EN}",
        _EN,
        _EN,
        sig_with_note,
        f"{sig_cont}FOR DENMARK: H. HANSEN\nThe Parties signed this register in the harbour.",
        _FR,
    ]
    assert english_pages(pages, title="Agreement establishing the Harbour Bank") == [1, 2, 3]


def test_depositary_emblem_cover_and_proces_verbal_are_ignored() -> None:
    emblem = (
        "UNITED NATIONS NATIONS UNIES\n"
        "~ ou ~ ~ A g\" .. .. U - . 'usu ~ .,U ~ ~ l ,,,.,,, . . ..... Reference: C.N.150.2004"
    )
    pv = (
        "CONVENTION ON HARBOUR LANTERNS\n"
        "Procès-verbal of rectification of the authentic English text\n"
        f"{_EN}"
    )
    pages = [emblem, f"CONVENTION ON HARBOUR LANTERNS {_EN}", _EN, _FR, pv]
    assert english_pages(pages, title="Convention on Harbour Lanterns") == [1, 2]


def test_earlier_final_act_and_post_closing_signatory_reservations_are_skipped() -> None:
    final_act = [
        f"FINAL ACT OF THE CONFERENCE ON HARBOUR LANTERNS {_EN}",
        _EN,
    ]
    treaty = [
        f"CONVENTION ON HARBOUR LANTERNS {_EN}",
        _EN,
        f"{_EN} IN FAITH WHEREOF the undersigned have signed this Convention.",
    ]
    sig_res = (
        "DENMARK DANEMARK In signing this Convention, the Government of Denmark declares "
        "with respect to article 1 that the obligation shall apply from the first day of May."
    )
    pages = [_FR, *final_act, _FR, *treaty, _FR, _FR, sig_res, _FR]
    assert english_pages(pages, title="Convention on Harbour Lanterns") == [4, 5, 6]


def test_cut_english_crops_two_column_bilingual_pages_to_the_english_half() -> None:
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    for _ in range(3):
        page = writer.add_blank_page(width=600, height=800)
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
        )
        stream = DecodedStreamObject()
        en_safe = _EN.replace("(", "").replace(")", "")
        fr_safe = _FR.replace("(", "").replace(")", "")
        stream.set_data(
            f"BT /F1 8 Tf 1 0 0 1 20 700 Tm ({en_safe}) Tj ET "
            f"BT /F1 8 Tf 1 0 0 1 320 700 Tm ({fr_safe}) Tj ET".encode("latin-1")
        )
        page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    body, stats = cut_english(buf.getvalue())
    assert stats["english_pages"] == 3
    assert stats["two_column_cropped"] == 1
    cropped = PdfReader(io.BytesIO(body)).pages[0]
    assert float(cropped.cropbox.left) == 0.0
    assert float(cropped.cropbox.right) < 310.0


@pytest.mark.asyncio
async def test_discover_yields_nothing_for_another_class() -> None:
    assert [r async for r in _acquirer().discover(DiscoveryQuery(doctype="resolution"))] == []


@pytest.mark.parametrize(
    "location",
    [
        "https://elsewhere.test/Ch_IV_04.pdf",
        "http://treaties.un.org/doc/Treaties/x/Ch_IV_04.pdf",
    ],
)
@pytest.mark.asyncio
async def test_a_certified_text_off_the_https_host_is_refused(location: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/Pages/ViewDetails.aspx":
            return httpx.Response(200, text=f'<a id="a_hypCTC" href="{location}">t</a>')
        return _handler(request)

    def redirecting(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/doc/Treaties/x/Ch_IV_04.pdf":
            return httpx.Response(302, headers={"location": location})
        return _handler(request)

    ref = DocumentRef(jurisdiction_code="un", doctype="treaty", year=1966, number="iv-4")
    adapter = SourceAdapter(kind="un_treaties", name="x", base_url=BASE, rate_limit_per_minute=30)
    for h in (handler, redirecting):
        acquirer = UnTreatyAcquirer(
            adapter, client=httpx.AsyncClient(transport=httpx.MockTransport(h))
        )
        with pytest.raises(UnTreatyMissing):
            await acquirer.fetch(ref)
