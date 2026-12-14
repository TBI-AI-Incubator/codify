"""Translation of preface cells and linked body cells, using invented text."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import httpx
import openai
import pytest

from codify.akn import AKN_NS
from codify.translate.table_cells import translate_table_cells

_CELL = (
    '<table eId="rates"><tr><td colspan="2"><p> وفق '
    '<ref href="#limit" eId="link">المادة ٣</ref> الرسم 14.50%&lt;br&gt; '
    '<ref href="#index">17</ref> .</p></td></tr></table>'
)
_SOURCE = f'<act xmlns="{AKN_NS}"><body><article><content>{_CELL}</content></article></body></act>'
_GOOD = [(0, "Under"), (1, "Article ٣"), (2, "fee 14.50%<br>")]


async def _translate(source: str, pairs: list[tuple[int, str]]) -> tuple[str, list[dict[str, str]]]:
    async def respond(prompt: str, schema: Any, **kwargs: Any) -> Any:
        return schema(fragments=[{"key": key, "text": text} for key, text in pairs])

    return await translate_table_cells(
        source, target_language="English", notes_block="", llm=AsyncMock(chat_schema=respond)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_text", "pairs"),
    [
        ('في ال<ref href="#x">قرار</ref>', [(0, "In the"), (1, "order")]),
        ('<ref href="#x">2003</ref>م', [(0, "AD")]),
        ('<ref href="#x">قرار</ref><ref href="#y">جديد</ref>', [(0, "New"), (1, "order")]),
    ],
)
async def test_link_inside_a_word_requires_review(
    source_text: str, pairs: list[tuple[int, str]]
) -> None:
    source = (
        f'<preface xmlns="{AKN_NS}"><table><tr><td><p>{source_text}</p></td></tr></table></preface>'
    )
    out, flags = await _translate(source, pairs)
    assert out == source
    assert flags[0]["code"] == "translate_table_cell_fallback"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "good", "bad"),
    [
        ('الرسم 1.<ref href="#x">5</ref>', "Fee 1.", "Fee 1"),
        ('<ref href="#x">1</ref> / 4 الرسم', "/ 4 fee", "4 fee"),
        ('<ref href="#x">8</ref>:30 الموعد', ":30 start", "30 start"),
    ],
)
async def test_numeric_separator_crossing_reference(body: str, good: str, bad: str) -> None:
    source = f'<preface xmlns="{AKN_NS}"><table><tr><td><p>{body}</p></td></tr></table></preface>'
    out, flags = await _translate(source, [(0, bad)])
    assert out == source
    assert flags[0]["code"] == "translate_table_cell_fallback"
    out, flags = await _translate(source, [(0, good)])
    assert out != source
    assert not flags


@pytest.mark.asyncio
async def test_keyed_fragments_preserve_links_spans_and_spacing() -> None:
    out, flags = await _translate(_SOURCE, list(reversed(_GOOD)))
    assert not flags
    assert out == (
        _SOURCE.replace("وفق", "Under").replace("المادة", "Article").replace("الرسم", "fee")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pairs",
    [
        _GOOD[:-1],
        [*_GOOD, (3, "extra")],
        [*_GOOD, _GOOD[0]],
        [(0, " "), *_GOOD[1:]],
        [(0, "Under وفق"), *_GOOD[1:]],
        [(0, "Under\x00"), *_GOOD[1:]],
        [(0, "[UNTRANSLATED]"), *_GOOD[1:]],
        [(0, "Under ٣"), (1, "Article"), _GOOD[2]],
        [*_GOOD[:2], (2, "fee 1450%<br>")],
        [*_GOOD[:2], (2, "fee 14.50<br>")],
        [*_GOOD[:2], (2, "fee 14.50%")],
        [*_GOOD[:2], (2, "fee 14.50%<br><b>")],
    ],
)
async def test_reject_whole_paragraph_on_invalid_fragment(pairs: list[tuple[int, str]]) -> None:
    out, flags = await _translate(_SOURCE, pairs)
    assert out == _SOURCE
    assert [f["code"] for f in flags] == ["translate_table_cell_fallback"]
    assert flags[0]["location"] == "rates"


@pytest.mark.asyncio
async def test_skip_unowned_or_richer_markup_and_never_send_bare_numbers() -> None:
    source = f"""<act xmlns="{AKN_NS}">
    <meta><preface>{_CELL}</preface></meta>
    <preface><table><tr><td><p>12.5%&lt;br&gt;</p></td></tr></table></preface>
    <body><article><content><table><tr><td>
      <p>Normal body slot</p>
      <p>See <ref href="#x"><b>article</b></ref></p>
      <p>See <ref href="#y">notes</ref><authorialNote>text</authorialNote></p>
      <p><ref href="#x">42</ref> %</p>
    </td></tr></table>
    <quotedStructure><article><content>{_CELL}</content></article></quotedStructure>
    </content></article></body></act>"""
    llm = AsyncMock()
    assert await translate_table_cells(
        source, target_language="English", notes_block="", llm=llm
    ) == (source, [])
    llm.chat_schema.assert_not_called()


@pytest.mark.asyncio
async def test_annex_fragments_keep_their_keys_across_batches() -> None:
    table = "<table><tr><th>" + '<p><ref href="#x">نص</ref></p>' * 21 + "</th></tr></table>"
    source = f'<attachment xmlns="{AKN_NS}"><doc><mainBody>{table}</mainBody></doc></attachment>'
    keys = []

    async def respond(prompt: str, schema: Any, **kwargs: Any) -> Any:
        groups = json.loads(prompt.split("Cells:\n")[1])
        keys.extend(f["key"] for group in groups for f in group)
        return schema(fragments=[{"key": f["key"], "text": "text"} for g in groups for f in g])

    llm = AsyncMock(chat_schema=AsyncMock(side_effect=respond))
    result, flags = await translate_table_cells(
        source, target_language="English", notes_block="", llm=llm
    )
    assert llm.chat_schema.await_count == 2
    assert keys == list(range(21))
    assert result == source.replace("نص", "text")
    assert not flags


@pytest.mark.asyncio
async def test_connection_failure_propagates_and_refusal_retains_source() -> None:
    llm = AsyncMock()
    llm.chat_schema.side_effect = openai.APIConnectionError(
        request=httpx.Request("POST", "http://x")
    )
    with pytest.raises(openai.APIConnectionError):
        await translate_table_cells(_SOURCE, target_language="English", notes_block="", llm=llm)
    llm.chat_schema.side_effect = RuntimeError("refused")
    out, flags = await translate_table_cells(
        _SOURCE, target_language="English", notes_block="", llm=llm
    )
    assert out == _SOURCE
    assert flags[0]["code"] == "translate_table_cell_fallback"


@pytest.mark.asyncio
async def test_missing_or_changed_amount_does_not_shift_a_neighbouring_cell() -> None:
    source = f"""<preface xmlns="{AKN_NS}"><table><tr>
    <th><p eId="first">الرسم ₹1,234.50</p></th>
    <th><p eId="next">المبلغ</p></th>
    </tr></table></preface>"""
    for pairs in ([(1, "Amount")], [(0, "Fee 1,234.50"), (1, "Amount")]):
        out, flags = await _translate(source, pairs)
        assert out == source.replace("المبلغ", "Amount")
        assert [f["location"] for f in flags] == ["first"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("amount", "altered"),
    [
        (".5%", "5%"),
        ("٫٥٪", "٥٪"),
        ("12％", "12"),
        ("12﹪", "12"),
        ("１２．５％", "１２ ５％"),
        ("1⁄4", "1 4"),
        ("1e3", "1 3"),
        ("1.2E-3", "1.2 -3"),
        ("10^3", "10 3"),
        ("3 * 2", "3 2"),
        ("3 x 2", "3 2"),
        ("3 × 2", "3 2"),
        ("3 ÷ 2", "3 2"),
        ("12:30", "12 30"),
        ("2.5e+6", "2.5 +6"),
        ("10⁻³", "10³"),
        ("12½%", "12¼%"),
        ("≤ 5", "≥ 5"),
        ("5–8", "5 8"),
        ("3 − 2", "3 2"),
        ("(14.50)", "14.50"),
        ("£37", "(£37)"),
        ("（١٢٫٥٠）", "١٢٫٥٠"),
        ("(42) 31", "42 (31)"),
        ("09:15", "09 15"),
        ("2 : 1", "2 1"),
        ("1 / 4", "1 4"),
        ("1 1/4", "1 1 4"),
    ],
)
async def test_preserve_fractions_signs_and_ranges(amount: str, altered: str) -> None:
    source = (
        f'<preface xmlns="{AKN_NS}"><table><tr><td><p>الرسم {amount}</p></td></tr>'
        "</table></preface>"
    )
    out, flags = await _translate(source, [(0, f"Fee {altered}")])
    assert out == source
    assert flags[0]["code"] == "translate_table_cell_fallback"
    out, flags = await _translate(source, [(0, f"Fee {amount}")])
    assert out == source.replace("الرسم", "Fee")
    assert not flags


@pytest.mark.asyncio
async def test_preserved_literal_tag_attributes_are_not_prose() -> None:
    source = _SOURCE.replace("&lt;br&gt;", '&lt;br title="رسم"&gt;')
    good = [*_GOOD[:2], (2, 'fee 14.50%<br title="رسم">')]
    out, flags = await _translate(source, good)
    assert 'fee 14.50%&lt;br title="رسم"&gt;' in out
    assert not flags
    out, flags = await _translate(source, [*_GOOD[:2], (2, 'fee 14.50%<br title="fee">')])
    assert out == source
    assert flags[0]["code"] == "translate_table_cell_fallback"


@pytest.mark.asyncio
async def test_sanitise_prose_on_both_sides_of_a_literal_tag_but_keep_attributes() -> None:
    tag = '&lt;br title="**heading**"&gt;'
    source = _SOURCE.replace("&lt;br&gt;", tag + " فقط")
    pairs = [*_GOOD[:2], (2, '**fee** 14.50%<br title="**heading**"> __only__')]
    out, flags = await _translate(source, pairs)
    assert not flags
    assert f"fee 14.50%{tag} only" in out


@pytest.mark.asyncio
async def test_truncated_fragment_keeps_whole_paragraph() -> None:
    source = _SOURCE.replace("وفق", "يدفع المستأجر أجرة المرسى عن كل شهر من أشهر السنة " * 3)
    out, flags = await _translate(source, _GOOD)
    assert out == source
    assert flags[0]["code"] == "translate_table_cell_fallback"


@pytest.mark.asyncio
async def test_flag_an_unchanged_paragraph_even_without_a_script_check() -> None:
    source = (
        f'<preface xmlns="{AKN_NS}"><table><tr><td><p>Montant dû</p></td></tr></table></preface>'
    )
    out, flags = await _translate(source, [(0, "Montant dû")])
    assert out == source
    assert flags[0]["code"] == "translate_table_cell_fallback"
