from __future__ import annotations

import uuid
from datetime import date

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from codify.storage.models import Version
from codify.storage.versions import version_as_at
from tests.storage.test_current_versions import _save
from tests.storage.test_current_versions import factory as factory
from tests.storage.test_current_versions import session as session

pytestmark = pytest.mark.integration


async def test_version_as_at_selects_language_within_date(session: AsyncSession) -> None:
    number = uuid.uuid4().hex
    first = await _save(session, "xa", number, "2020-01-01")
    translation = await _save(session, "xa", number, "2021-01-01", language="fra", parent=first)
    base = await _save(session, "xa", number, "2022-01-01")
    await _save(session, "xa", number, "2024-01-01", language="fra", parent=base)
    original = await session.get(Version, first)
    assert original is not None
    law = original.law_id
    assert await version_as_at(session, law, date(2019, 1, 1)) is None
    for language, expected in [(None, base), ("deu", base), ("fra", translation)]:
        selected = await version_as_at(session, law, date(2023, 1, 1), language=language)
        assert selected is not None and selected.id == expected


@pytest.mark.parametrize(
    ("on", "language", "expected", "previous", "following"),
    [
        ("2020-01-01", None, "eng", None, None),
        ("2021-01-01", None, None, "2021-01-01", "2022-01-01"),
        ("2023-01-01", None, None, "2023-01-01", None),
        ("2019-01-01", None, None, None, "2020-01-01"),
        ("2020-02-01", "fra", "fra", None, None),
        ("2020-02-01", "history_only", "eng", None, None),
        ("2020-02-01", "stored", "stored_version", None, None),
    ],
)
async def test_dated_state(session, on, language, expected, previous, following):
    from contextlib import asynccontextmanager

    from sqlalchemy import text

    pytest.importorskip("mcp")
    from codify.mcp import create_server
    from tests.test_mcp import _call

    version_id = await _save(session, "xa", uuid.uuid4().hex, "2018-01-01")
    version = await session.get(Version, version_id)
    law_id = version.law_id
    if language == "history_only":
        law_id = await session.scalar(
            text("""
                INSERT INTO laws (jurisdiction_id, title, doctype, frbr_work_uri)
                SELECT jurisdiction_id, title, doctype, frbr_work_uri || '-history'
                FROM laws WHERE id = :law RETURNING id
            """),
            {"law": law_id},
        )
        language = None
    if language != "stored":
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
                       CASE WHEN body IS NULL THEN 'unavailable' END, 'publisher_text', true,
                       'ref', '1', '1', now() FROM history_works w CROSS JOIN (VALUES
                    ('eng','2020-01-01','2021-01-01','eng'),
                    ('fra','2020-01-01','2021-01-01','fra'),
                    ('eng','2021-01-01','2022-01-01',NULL),
                    ('eng','2022-01-01','2023-01-01','next')
                ) AS spans(lang,start_date,end_date,body) WHERE w.id = :work
            """),
            {"work": work},
        )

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
    else:
        assert out["basis"] == "dated_publisher_text"
        assert out["akn_xml"] == out["language"] == expected
        assert (out["valid_from"], out["valid_to"]) == ("2020-01-01", "2021-01-01")
        assert out["official"] is True and out["source_ref"] == "ref"
