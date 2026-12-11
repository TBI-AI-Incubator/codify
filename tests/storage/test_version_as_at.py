from __future__ import annotations

import uuid
from datetime import date

import pytest
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncSession

from codify.storage import version_id_as_at
from codify.storage.models import Version
from codify.storage.versions import version_as_at, version_state_as_at
from tests.storage.test_current_versions import _save
from tests.storage.test_current_versions import factory as factory
from tests.storage.test_current_versions import session as session

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("strict", [True, False])
async def test_version_as_at_selects_language_within_date(
    session: AsyncSession, strict: bool
) -> None:
    number = uuid.uuid4().hex
    first = await _save(session, "xa", number, "2020-01-01")
    translation = await _save(session, "xa", number, "2021-01-01", language="fra", parent=first)
    base = await _save(session, "xa", number, "2022-01-01")
    await _save(session, "xa", number, "2024-01-01", language="fra", parent=base)
    original = await session.get(Version, first)
    assert original is not None
    law = original.law_id
    assert await version_as_at(session, law, date(2019, 1, 1)) is None
    future = await version_as_at(
        session, law, date(2019, 1, 1), language="fra", allow_future=True, strict=strict
    )
    assert future is not None and future.id == first
    for language, expected in [(None, base), ("deu", base), ("fra", translation)]:
        selected = await version_as_at(
            session, law, date(2023, 1, 1), language=language, strict=strict, allow_future=True
        )
        assert selected is not None and selected.id == expected


async def test_strict_wording_date_and_timestamp(session: AsyncSession) -> None:
    number = uuid.uuid4().hex
    later = await _save(session, "xa", number, "2030-01-01", uri_version="2020-01-01T12:00:00Z")
    earlier = await _save(
        session, "xa", number, "2019-01-01", uri_version="2020-01-01T13:00:00+02:00"
    )
    await _save(session, "xa", number, "2021-01-01", uri_version="2020-01-01T11:30:00Z")
    original = await session.get(Version, later)
    assert original is not None
    law = original.law_id
    on = date(2020, 1, 1)
    selected = await version_as_at(session, law, on, strict=True)
    assert selected is not None and selected.id == later
    selected = await version_as_at(session, law, on)
    assert selected is not None and selected.id == earlier
    before = date(2018, 1, 1)
    assert await version_as_at(session, law, before) is None
    assert await version_as_at(session, law, before, strict=True) is None
    selected = await version_as_at(session, law, before, strict=True, allow_future=True)
    assert selected is not None and selected.id == earlier
    selected = await version_as_at(session, law, before, allow_future=True)
    assert selected is not None and selected.id == earlier


async def test_strict_date_only_counts_as_midnight_utc(session: AsyncSession) -> None:
    number = uuid.uuid4().hex
    midnight = await _save(session, "xa", number, "2020-01-01")
    await _save(session, "xa", number, "2020-01-01", uri_version="2020-01-01T00:30:00+02:00")
    original = await session.get(Version, midnight)
    assert original is not None
    selected = await version_as_at(session, original.law_id, date(2020, 1, 1), strict=True)
    assert selected is not None and selected.id == midnight


async def test_strict_ties_use_ingestion_then_uri(session: AsyncSession) -> None:
    number = uuid.uuid4().hex
    first = await _save(session, "xa", number, "2020-01-01", uri_version="2020-01-01.xml")
    latest = await _save(session, "xa", number, "2020-01-01", uri_version="2020-01-01.akn")
    original = await session.get(Version, first)
    assert original is not None
    law = original.law_id
    selected = await version_as_at(session, law, date(2020, 1, 1), strict=True)
    assert selected is not None and selected.id == latest

    await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    await session.execute(text("ALTER TABLE versions DISABLE TRIGGER versions_enforce_immutable"))
    await session.execute(
        text("UPDATE versions SET ingested_at = '2020-01-01' WHERE law_id = :law"),
        {"law": law},
    )
    selected = await version_as_at(session, law, date(2020, 1, 1), strict=True)
    assert selected is not None and selected.id == first


async def test_strict_undated_uri_uses_stored_date(session: AsyncSession) -> None:
    number = uuid.uuid4().hex
    await _save(session, "xa", number, "2019-01-01")
    undated = await _save(session, "xa", number, "2020-01-01", uri_version="")
    original = await session.get(Version, undated)
    assert original is not None
    selected = await version_as_at(session, original.law_id, date(2020, 1, 1), strict=True)
    assert selected is not None and selected.id == undated


@pytest.mark.parametrize("strict", [True, False])
async def test_eligible_provisions_or_named_sections(session: AsyncSession, strict: bool) -> None:
    number = uuid.uuid4().hex
    original_id = await _save(session, "xa", number, "2020-01-01")
    empty = await _save(session, "xa", number, "2021-01-01")
    translation = await _save(session, "xa", number, "2022-01-01", language="fra", parent=empty)
    await session.execute(
        text("DELETE FROM provisions WHERE version_id IN (:empty, :translation)"),
        {"empty": empty, "translation": translation},
    )
    original = await session.get(Version, original_id)
    assert original is not None
    for named, expected in [(None, original_id), (translation, translation)]:
        selected = await version_as_at(
            session,
            original.law_id,
            date(2023, 1, 1),
            strict=strict,
            require_provisions=True,
            named_id=named,
        )
        assert selected is not None and selected.id == expected
    await session.execute(text("DELETE FROM sections WHERE version_id = :id"), {"id": translation})
    selected = await version_as_at(
        session,
        original.law_id,
        date(2023, 1, 1),
        strict=strict,
        require_provisions=True,
        named_id=translation,
    )
    assert selected is not None and selected.id == original_id


@pytest.mark.parametrize("strict", [True, False])
async def test_named_translation_with_only_provisions(session: AsyncSession, strict: bool) -> None:
    number = uuid.uuid4().hex
    base = await _save(session, "xa", number, "2020-01-01")
    translation = await _save(session, "xa", number, "2021-01-01", language="fra", parent=base)
    await session.execute(
        text("UPDATE provisions SET section_id = NULL WHERE version_id = :id"), {"id": translation}
    )
    await session.execute(text("DELETE FROM sections WHERE version_id = :id"), {"id": translation})
    original = await session.get(Version, base)
    assert original is not None
    selected_id = await version_id_as_at(
        session,
        original.law_id,
        date(2021, 1, 1),
        strict=strict,
        require_provisions=True,
        named_id=translation,
    )
    assert selected_id == translation


async def test_exact_language_without_matching_stored_text(session: AsyncSession) -> None:
    vid = await _save(session, "xa", uuid.uuid4().hex, "2020-01-01")
    original = await session.get(Version, vid)
    assert original is not None
    on = date(2020, 1, 1)
    with pytest.raises(ValueError, match="exact_language requires a language"):
        await version_state_as_at(session, original.law_id, on, exact_language=True)
    assert (
        await version_state_as_at(session, original.law_id, on, "fra", exact_language=True) is None
    )


async def _add_windows(session: AsyncSession, law_id: uuid.UUID) -> None:
    work = await session.scalar(
        text(
            "INSERT INTO history_works (jurisdiction_id, law_id) "
            "SELECT jurisdiction_id, id FROM laws WHERE id = :law RETURNING id"
        ),
        {"law": law_id},
    )
    await session.execute(
        text("""
            INSERT INTO dated_expressions (work_id, jurisdiction_id, language, valid_from,
                valid_to, akn_xml, gap_reason, derivation, official, source_ref, converter_rev,
                builder_rev, recorded_at)
            SELECT w.id, w.jurisdiction_id, lang, start_date::date, end_date::date, body,
                   CASE WHEN body IS NULL THEN 'repealed' END,
                   CASE WHEN body = 'derived' THEN 'consolidated' ELSE 'publisher_text' END,
                   true, 'ref', '1', '1', now() FROM history_works w CROSS JOIN (VALUES
                ('eng','2020-01-01','2021-01-01','eng'),
                ('fra','2020-01-01','2021-01-01','fra'),
                ('eng','2021-01-01','2022-01-01',NULL),
                ('eng','2022-01-01','2023-01-01','next'),
                ('fra','2022-01-01','2023-01-01','derived')
            ) AS spans(lang,start_date,end_date,body) WHERE w.id = :work
        """),
        {"work": work},
    )


async def test_exact_history_windows_include_repeals_and_derived_text(
    session: AsyncSession,
) -> None:
    version_id = await _save(session, "xa", uuid.uuid4().hex, "2018-01-01")
    version = await session.get(Version, version_id)
    assert version is not None
    law_id = version.law_id
    await _add_windows(session, law_id)
    for lang, reason in [("eng", "repealed"), ("deu", None)]:
        state = await version_state_as_at(
            session,
            law_id,
            date(2021, 1, 1),
            lang,
            exact_language=True,
            publisher_text_only=False,
        )
        assert isinstance(state, RowMapping)
        assert state["gap_reason"] == reason
        assert state["language"] == (lang if reason else None)
        assert state["previous_valid_to"] == (date(2021, 1, 1) if reason else None)
        assert state["next_valid_from"] == (date(2022, 1, 1) if reason else None)
    derived = await version_state_as_at(
        session, law_id, date(2022, 1, 1), "fra", exact_language=True, publisher_text_only=False
    )
    assert isinstance(derived, RowMapping)
    assert derived["akn_xml"] == "derived"


@pytest.mark.parametrize(
    ("on", "language", "expected", "previous", "following"),
    [
        ("2020-01-01", None, "eng", None, None),
        ("2021-01-01", None, None, "2021-01-01", "2022-01-01"),
        ("2023-01-01", None, None, "2023-01-01", None),
        ("2019-01-01", None, None, None, "2020-01-01"),
        ("2020-02-01", "fra", "fra", None, None),
        ("2022-02-01", "fra", "next", None, None),
        ("2020-02-01", "history_only", "eng", None, None),
        ("2020-02-01", "stored", "stored_version", None, None),
    ],
)
async def test_dated_state(session, on, language, expected, previous, following):
    from contextlib import asynccontextmanager

    pytest.importorskip("mcp")
    from codify.mcp import create_server
    from tests.test_mcp import _call

    version_id = await _save(session, "xa", uuid.uuid4().hex, "2018-01-01")
    version = await session.get(Version, version_id)
    law_id = version.law_id
    if language == "history_only":
        law_id = await session.scalar(
            text("""
                INSERT INTO laws (corpus_id, jurisdiction_id, title, doctype, frbr_work_uri)
                SELECT corpus_id, jurisdiction_id, title, doctype, frbr_work_uri || '-history'
                FROM laws WHERE id = :law RETURNING id
            """),
            {"law": law_id},
        )
        language = None
    if language != "stored":
        await _add_windows(session, law_id)

    @asynccontextmanager
    async def sessions():
        yield session

    result = await _call(
        create_server(sessions=sessions),
        "get_version_state",
        law_id=str(law_id),
        as_at=on,
        language=language,
    )
    out = result.structured_content
    if expected == "stored_version":
        assert out["basis"] == expected and out["akn_xml"] == version.akn_xml
    elif expected is None:
        assert out["basis"] == "dated_publisher_text"
        assert out["previous_valid_to"] == previous and out["next_valid_from"] == following
        assert out["akn_xml"] is None and out["language"] is None
    elif expected == "next":
        assert out["akn_xml"] == "next" and out["language"] == "eng"
    else:
        assert out["basis"] == "dated_publisher_text"
        assert out["akn_xml"] == out["language"] == expected
        assert (out["valid_from"], out["valid_to"]) == ("2020-01-01", "2021-01-01")
        assert out["official"] is True and out["source_ref"] == "ref"
