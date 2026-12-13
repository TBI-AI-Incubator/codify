"""Prose the structurer was given has to reach the document it writes.

A body-fill that answers with part of a unit's text reports success: the unit is not
empty, so neither recovery nor the verbatim fallback sees it. These tests pin the
measurement, the per-unit re-fill it drives, and the document-level gate behind it.
Synthetic jurisdiction throughout.
"""

from __future__ import annotations

import unicodedata

import pytest

from codify.pipeline.enrich import structure as structure_mod
from codify.pipeline.enrich.retention import missing_share
from codify.pipeline.enrich.scaffold import BodyBlock

COUNTRY = "xz"
DOCTYPE = "act"


_WORDS = (
    "river harbour tariff vessel cargo pilot customs berth anchor quay crane depot ledger "
    "permit inspector convoy beacon channel dredge levy freight manifest wharf"
).split()


def _para(tag: str) -> str:
    """A paragraph sharing no five-word run with any other tag's."""
    seed = sum(map(ord, tag))
    words = " ".join(_WORDS[(seed * 7 + i * (seed % 5 + 1)) % len(_WORDS)] for i in range(10))
    return f"Under clause {tag} the {words} binds each party."


def _document(paragraphs: int) -> str:
    out = []
    for article in (1, 2):
        out.append(f"Article {article}.")
        out += [_para(f"{article}-{i}") for i in range(paragraphs)]
    return "\n\n".join(out) + "\n"


def test_a_carried_paragraph_counts_however_it_is_wrapped() -> None:
    source = _para("a") + "\n\n" + _para("b")
    assert missing_share(source, _para("a").replace(" that ", "\nthat ") + "\n" + _para("b")) == 0


def test_a_dropped_paragraph_is_measured_by_its_words() -> None:
    source = _para("a") + "\n\n" + _para("b")
    assert missing_share(source, _para("a")) == pytest.approx(0.5)


def test_a_repeated_paragraph_must_be_repeated() -> None:
    assert missing_share(_para("a") + "\n\n" + _para("a"), _para("a")) == pytest.approx(0.5)


def test_a_truncated_paragraph_counts_its_missing_tail() -> None:
    whole = " ".join([_para("a"), _para("b")])
    assert missing_share(whole, _para("a")) == pytest.approx(0.5, abs=0.1)


def test_a_short_obligation_is_prose() -> None:
    assert missing_share(_para("a") + "\n\nEach Party shall submit annual reports.", _para("a")) > 0


def test_short_lines_are_furniture_not_prose() -> None:
    assert missing_share("Page 4\n\n" + _para("a"), _para("a")) == 0


class _Dropping:
    """Answers each window with every paragraph but the ones named."""

    def __init__(self, text: str, drop: set[str], *, until: int = 10**6) -> None:
        self.text, self.drop, self.until, self.calls = text, drop, until, 0

    async def chat_schema(self, prompt, schema, system=None, model=None):  # type: ignore[no-untyped-def]
        self.calls += 1
        bodies = []
        for eid in ("art_1", "art_2"):
            if f'eId="{eid}"' not in prompt and f"{eid}" not in prompt:
                continue
            number = eid[-1]
            lines = [
                line
                for line in self.text.split("\n\n")
                if f"clause {number}-" in line
                and not (self.calls <= self.until and any(d in line for d in self.drop))
            ]
            bodies.append(BodyBlock(eid=eid, lines=lines))
        return schema(bodies=bodies)


def _armed(monkeypatch: pytest.MonkeyPatch, limit: float = 0.025) -> None:
    from codify.jurisdictions import load_config

    config = load_config(COUNTRY)
    assert config is not None
    armed = config.model_copy(update={"max_text_loss": limit})
    monkeypatch.setattr(structure_mod, "load_config", lambda country: armed)


@pytest.mark.asyncio
async def test_a_unit_missing_a_paragraph_is_filled_again(monkeypatch: pytest.MonkeyPatch) -> None:
    _armed(monkeypatch)
    text = _document(3)
    client = _Dropping(text, {"clause 1-1 "}, until=1)
    out = await structure_mod.text_to_bluebell_scaffolded(
        text, client=client, country=COUNTRY, doctype=DOCTYPE
    )
    assert "Under clause 1-1 " in out
    assert client.calls > 1


@pytest.mark.asyncio
async def test_a_unit_the_model_keeps_shortening_is_copied_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _armed(monkeypatch)
    text = _document(3)
    traces: list = []
    out = await structure_mod.text_to_bluebell_scaffolded(
        text,
        client=_Dropping(text, {"clause 1-1 "}),
        country=COUNTRY,
        doctype=DOCTYPE,
        on_scan=traces.append,
    )
    assert "Under clause 1-1 " in out
    assert "art_1" in traces[0].body_fill.verbatim


@pytest.mark.asyncio
async def test_loss_under_the_unit_limit_still_halts_the_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One paragraph in six per unit stays under the re-fill limit, so only the
    document-level gate sees it."""
    _armed(monkeypatch)
    text = _document(6)
    client = _Dropping(text, {"clause 1-0 ", "clause 2-0 "})
    with pytest.raises(structure_mod.TextLossError):
        await structure_mod.text_to_bluebell_scaffolded(
            text, client=client, country=COUNTRY, doctype=DOCTYPE
        )
    traces: list = []
    await structure_mod.text_to_bluebell_scaffolded(
        text,
        client=client,
        country=COUNTRY,
        doctype=DOCTYPE,
        halt_policy="land",
        on_scan=traces.append,
    )
    [halt] = [h for h in traces[0].halts if h.gate == "text_lost"]
    assert halt.ratio and halt.ratio > 0.025


@pytest.mark.asyncio
async def test_off_where_no_limit_is_declared() -> None:
    text = _document(6)
    client = _Dropping(text, {"clause 1-0 ", "clause 2-0 "})
    traces: list = []
    out = await structure_mod.text_to_bluebell_scaffolded(
        text, client=client, country=COUNTRY, doctype=DOCTYPE, on_scan=traces.append
    )
    assert "Under clause 1-0 " not in out
    assert client.calls == 1
    assert not traces[0].halts


class _NoBodies:
    async def chat_schema(self, prompt, schema, system=None, model=None):  # type: ignore[no-untyped-def]
        return schema(bodies=[])


@pytest.mark.asyncio
async def test_copied_tables_and_lists_are_not_read_as_loss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every body is copied in whole, so nothing is lost, though assembly puts its
    keywords between the short cells and items."""
    _armed(monkeypatch)
    table = "| Group | Substance | Potential |\n|---|---|---|\n" + "\n".join(
        f"| Group {g} | Substance {g}{n} | {n}.0 |" for g in "ABC" for n in range(1, 4)
    )
    items = "The meeting shall elect these officers from among the delegates present:\n" + (
        "\n".join(f"({c}) a {w};" for c, w in zip("abcdef", _WORDS))
    )
    text = _document(2).replace("Article 2.", f"{table}\n\n{items}\n\nArticle 2.")
    await structure_mod.text_to_bluebell_scaffolded(
        text, client=_NoBodies(), country=COUNTRY, doctype=DOCTYPE
    )


@pytest.mark.asyncio
async def test_a_captured_container_heading_is_not_loss(monkeypatch: pytest.MonkeyPatch) -> None:
    _armed(monkeypatch)
    text = (
        "CHAPTER I\n\nGeneral rules on the harbour authority and its wide duties\n\n" + _document(2)
    )
    await structure_mod.text_to_bluebell_scaffolded(
        text, client=_Dropping(text, set()), country=COUNTRY, doctype=DOCTYPE
    )


class _Whole:
    """Answers every unit with its source line, as a faithful model would."""

    async def chat_schema(self, prompt, schema, system=None, model=None):  # type: ignore[no-untyped-def]
        self.calls = getattr(self, "calls", 0) + 1
        lines = {"art_1": ["Each Party shall submit annual reports."], "art_2": [_para("b")]}
        return schema(bodies=[BodyBlock(eid=e, lines=v) for e, v in lines.items() if e in prompt])


@pytest.mark.asyncio
async def test_a_marker_on_the_first_body_line_is_not_loss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _armed(monkeypatch)
    text = f"Article 1.\nEach Party shall submit annual reports.\n\nArticle 2.\n{_para('b')}\n"
    client = _Whole()
    await structure_mod.text_to_bluebell_scaffolded(
        text, client=client, country=COUNTRY, doctype=DOCTYPE
    )
    assert client.calls == 1


@pytest.mark.asyncio
async def test_declared_furniture_is_not_loss(monkeypatch: pytest.MonkeyPatch) -> None:
    from codify.jurisdictions import load_config

    config = load_config(COUNTRY)
    assert config is not None
    armed = config.model_copy(
        update={"max_text_loss": 0.025, "furniture_line_patterns": [r"^POSTAL ADDRESS.*$"]}
    )
    monkeypatch.setattr(structure_mod, "load_config", lambda country: armed)
    letterhead = "POSTAL ADDRESS: UNITED NATIONS, NEW YORK, TEN SEVENTEEN"
    text = _document(1).replace("Article 2.", f"{letterhead}\n\nArticle 2.")
    client = _Dropping(text, set())
    await structure_mod.text_to_bluebell_scaffolded(
        text, client=client, country=COUNTRY, doctype=DOCTYPE
    )
    assert client.calls == 1


def test_assembly_keywords_and_markers_leave_the_measure() -> None:
    from codify.pipeline.enrich.anchors import cached_regex, scan_anchors

    row = structure_mod._INSERTED_KEYWORD_RE.sub(r"\1", "    TC{rowspan 2} Group A")
    assert row.strip() == "Group A"
    text = "Article 1.\nEach Party shall report.\n\n" + " " * 30 + "Article 2.\nThey cooperate."
    anchors = scan_anchors(text, cached_regex(COUNTRY, DOCTYPE), country=COUNTRY, doctype=DOCTYPE)
    assert "Article" not in structure_mod._without_markers(text, anchors)


class _Lines:
    def __init__(self, lines: dict[str, list[str]]) -> None:
        self.lines = lines

    async def chat_schema(self, prompt, schema, system=None, model=None):  # type: ignore[no-untyped-def]
        bodies = [BodyBlock(eid=e, lines=v) for e, v in self.lines.items() if e in prompt]
        return schema(bodies=bodies)


@pytest.mark.asyncio
async def test_markers_on_single_line_breaks_are_not_loss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _armed(monkeypatch)
    first, second = "Reservations shall be prohibited.", "Ratification shall be required."
    text = f"Article 1.\n{first}\nArticle 2.\n{second}\n"
    client = _Lines({"art_1": [first], "art_2": [second]})
    await structure_mod.text_to_bluebell_scaffolded(
        text, client=client, country=COUNTRY, doctype=DOCTYPE
    )


def test_unspaced_script_paragraphs_count() -> None:
    first = "缔约各方应采取一切适当措施履行本公约规定的义务。"
    second = "秘书长应将本公约的核证副本分送所有国家政府。"
    assert missing_share(first + "\n\n" + second, first) == pytest.approx(0.5, abs=0.05)


def test_escaped_literals_read_as_their_text() -> None:
    assert structure_mod._BLUEBELL_ESCAPE_RE.sub(r"\1", r"the harbour\_code field") == (
        "the harbour_code field"
    )


def test_a_word_hyphenated_across_lines_reads_whole() -> None:
    source = "The parties shall take all appropriate inter-\nnational measures without delay."
    assert missing_share(source, source.replace("inter-\nnational", "international")) == 0
    assert missing_share(source, source.replace("inter-\nnational", "inter- national")) == 0
    named = "The Secretary-\nGeneral shall transmit certified copies to all States."
    assert missing_share(named, named.replace("-\n", "-")) == 0


@pytest.mark.asyncio
async def test_soft_wrapped_hyphenation_copied_in_is_not_loss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _armed(monkeypatch)
    wrapped = "The parties shall take all appropriate inter-\nnational measures without delay."
    text = f"Article 1.\n\n{wrapped}\n\nArticle 2.\n\n{_para('b')}\n"
    await structure_mod.text_to_bluebell_scaffolded(
        text, client=_NoBodies(), country=COUNTRY, doctype=DOCTYPE
    )


def test_unicode_forms_compare_alike() -> None:
    composed = "Les Parties décident de coopérer pleinement afin de réaliser les objectifs."
    decomposed = unicodedata.normalize("NFD", composed).replace("fi", "\ufb01")
    assert missing_share(decomposed, composed) == 0


@pytest.mark.asyncio
async def test_escaped_literals_copied_in_are_not_loss(monkeypatch: pytest.MonkeyPatch) -> None:
    _armed(monkeypatch)
    rows = "\n".join(f"| field_{i} | harbour_code_{i} | lantern_value_{i} |" for i in range(8))
    text = _document(1).replace("Article 2.", f"| a | b | c |\n|---|---|---|\n{rows}\n\nArticle 2.")
    await structure_mod.text_to_bluebell_scaffolded(
        text, client=_NoBodies(), country=COUNTRY, doctype=DOCTYPE
    )


@pytest.mark.asyncio
async def test_furniture_inside_a_unit_does_not_refill_it(monkeypatch: pytest.MonkeyPatch) -> None:
    from codify.jurisdictions import load_config

    config = load_config(COUNTRY)
    assert config is not None
    armed = config.model_copy(
        update={"max_text_loss": 0.025, "furniture_line_patterns": [r"^POSTAL ADDRESS.*$"]}
    )
    monkeypatch.setattr(structure_mod, "load_config", lambda country: armed)
    body = "The Parties shall\nPOSTAL ADDRESS: UNITED NATIONS NEW YORK\ncooperate without delay."
    text = f"Article 1.\n\n{body}\n\nArticle 2.\n\n{_para('b')}\n"
    client = _Lines({"art_1": body.split("\n"), "art_2": [_para("b")]})
    client.calls = 0  # type: ignore[attr-defined]
    original = client.chat_schema

    async def counted(*a, **k):  # type: ignore[no-untyped-def]
        client.calls += 1  # type: ignore[attr-defined]
        return await original(*a, **k)

    client.chat_schema = counted  # type: ignore[method-assign]
    await structure_mod.text_to_bluebell_scaffolded(
        text, client=client, country=COUNTRY, doctype=DOCTYPE, halt_policy="land"
    )
    assert client.calls == 1  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_document_of_containers_only_is_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    from codify.jurisdictions import load_config

    config = load_config(COUNTRY)
    assert config is not None
    armed = config.model_copy(update={"max_text_loss": 0.025, "min_anchor_coverage": 0.0})
    monkeypatch.setattr(structure_mod, "load_config", lambda country: armed)
    text = f"CHAPTER I\n\n{_para('a')}\n\nCHAPTER II\n\n{_para('b')}\n"
    with pytest.raises(structure_mod.TextLossError):
        await structure_mod.text_to_bluebell_scaffolded(
            text, client=_NoBodies(), country=COUNTRY, doctype=DOCTYPE
        )
    traces: list = []
    await structure_mod.text_to_bluebell_scaffolded(
        text,
        client=_NoBodies(),
        country=COUNTRY,
        doctype=DOCTYPE,
        halt_policy="land",
        on_scan=traces.append,
    )
    assert [h for h in traces[-1].halts if h.gate == "text_lost"]


@pytest.mark.asyncio
async def test_furniture_kept_in_a_body_is_left_out_of_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codify.jurisdictions import load_config

    config = load_config(COUNTRY)
    assert config is not None
    armed = config.model_copy(
        update={"max_text_loss": 0.025, "furniture_line_patterns": [r"^POSTAL ADDRESS.*$"]}
    )
    monkeypatch.setattr(structure_mod, "load_config", lambda country: armed)
    body = "The Parties shall\nPOSTAL ADDRESS: UNITED NATIONS NEW YORK\ncooperate without delay."
    text = f"Article 1.\n\n{body}\n\nArticle 2.\n\n{_para('b')}\n"
    client = _Lines({"art_1": body.split("\n"), "art_2": [_para("b")]})
    out = await structure_mod.text_to_bluebell_scaffolded(
        text, client=client, country=COUNTRY, doctype=DOCTYPE
    )
    assert "POSTAL ADDRESS" not in out
    assert "cooperate without delay" in out
