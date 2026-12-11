"""Write-time version flags, effective dates and current-version search scopes."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import date

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from codify.akn.io import parse_akn
from codify.pipeline.enrich.bluebell import parse_to_akn
from codify.storage.corpora import configured_corpus
from codify.storage.embeddings import embed_and_stamp
from codify.storage.goods_codes import find_versions_by_goods_code, index_version_goods_codes
from codify.storage.repository import save_document
from codify.storage.retrieval import hybrid_search
from codify.storage.versions import (
    CurrentScope,
    count_embedded_versions,
    count_in_scope,
    current_scope,
    latest_version_for_law,
    latest_versions_global,
    scope_filter,
    scope_languages_sql,
)
from codify.testing import postgres_url

pytestmark = pytest.mark.integration


class _FixedVectors:
    model = "test-model"

    async def embed_documents(self, items: list[tuple[str, str]]) -> list[list[float]]:
        return [[1.0] + [0.0] * 767 for _ in items]


@pytest.fixture
async def factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(postgres_url(), pool_pre_ping=True)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def session(factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with factory() as s:
        yield s
        await s.rollback()


async def _save(
    session: AsyncSession,
    code: str,
    number: str,
    on: str,
    *,
    uri_version: str | None = None,
    body: str = "Body text.",
    language: str = "eng",
    parent: uuid.UUID | None = None,
    year: int | None = 2020,
) -> uuid.UUID:
    xml = parse_to_akn(
        f"BODY\n  ARTICLE 1\n    {body}\n",
        country=code,
        doctype="act",
        number=number,
        date="2020-01-01",
        language=language,
    )
    doc = parse_akn(xml)
    version = on if uri_version is None else uri_version
    suffix = f"@{version}" if version else ""
    doc = doc.model_copy(
        update={
            "expression_date": date.fromisoformat(on),
            "frbr_expression_uri": f"{doc.frbr_work_uri}/{language}{suffix}",
        }
    )
    return await save_document(
        session,
        doc,
        corpus_id=configured_corpus(),
        jurisdiction_code=code,
        law_title=number,
        year=year,
        akn_xml=xml,
        parent_version_id=parent,
    )


async def _current(session: AsyncSession, law_of: uuid.UUID) -> list[uuid.UUID]:
    rows = await session.execute(
        text(
            "SELECT v.id FROM versions v WHERE v.is_current AND v.law_id = "
            "(SELECT law_id FROM versions WHERE id = :vid)"
        ),
        {"vid": law_of},
    )
    return [r[0] for r in rows]


async def test_the_latest_original_is_current_and_a_delete_hands_it_back(
    session: AsyncSession,
) -> None:
    n = uuid.uuid4().hex[:8]
    first = await _save(session, "xa", n, "2020-01-01")
    assert await _current(session, first) == [first]

    newer = await _save(session, "xa", n, "2022-01-01")
    older = await _save(session, "xa", n, "2021-01-01")
    # A translation is never current, however recent.
    await _save(session, "xa", n, "2023-01-01", language="fra", parent=older)
    assert await _current(session, first) == [newer]
    flagged = set(await latest_versions_global(session, jurisdictions=("xa",)))
    assert newer in flagged and older not in flagged and first not in flagged

    # As a migration does: guard off, inside this test's rolled-back transaction.
    await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    await session.execute(text("ALTER TABLE versions DISABLE TRIGGER versions_enforce_immutable"))
    await session.execute(text("DELETE FROM versions WHERE id = :vid"), {"vid": newer})
    assert await _current(session, first) == [older]
    await session.execute(
        text("UPDATE versions SET expression_date = '2030-01-01' WHERE id = :vid"),
        {"vid": first},
    )
    assert await _current(session, first) == [first]
    await session.execute(
        text("UPDATE versions SET parent_version_id = :p WHERE id = :vid"),
        {"vid": first, "p": older},
    )
    assert await _current(session, older) == [older]


async def test_current_text_follows_the_session_date_without_a_write(
    session: AsyncSession,
) -> None:
    number = uuid.uuid4().hex
    await session.execute(text("SET LOCAL TIME ZONE 'Etc/GMT-14'"))
    later = (await session.execute(text("SELECT CURRENT_DATE"))).scalar_one()
    await session.execute(text("SET LOCAL TIME ZONE 'Etc/GMT+12'"))
    earlier = (await session.execute(text("SELECT CURRENT_DATE"))).scalar_one()
    first = await _save(session, "xa", number, earlier.isoformat())
    second = await _save(session, "xa", number, later.isoformat())
    law = (
        await session.execute(text("SELECT law_id FROM versions WHERE id = :v"), {"v": first})
    ).scalar_one()
    for zone, expected in [("Etc/GMT+12", first), ("Etc/GMT-14", second)]:
        await session.execute(text("SELECT set_config('TimeZone', :zone, true)"), {"zone": zone})
        current = await latest_version_for_law(session, law)
        assert current is not None and current.id == expected
        ids = await latest_versions_global(session, jurisdictions=("xa",))
        assert set(ids) & {first, second} == {expected}


@pytest.mark.parametrize(
    "surface", ["bulk", "count", "embedded", "lexical", "dense", "hybrid", "goods"]
)
async def test_a_future_law_enters_current_results_on_its_date_without_a_write(
    session: AsyncSession, surface: str
) -> None:
    await session.execute(text("SET LOCAL TIME ZONE 'Etc/GMT-14'"))
    start = (await session.execute(text("SELECT CURRENT_DATE"))).scalar_one()
    version = await _save(
        session,
        "xa",
        uuid.uuid4().hex,
        start.isoformat(),
        body="Thermometers under CN code 8471 30 00.",
        year=1973,
    )
    await embed_and_stamp(session, version, client=_FixedVectors(), path_context=False)  # type: ignore[arg-type]
    xml = await session.scalar(text("SELECT akn_xml FROM versions WHERE id = :v"), {"v": version})
    assert await index_version_goods_codes(session, version, xml) > 0
    scope = await current_scope(
        session, jurisdictions=("xa",), from_year=1973, to_year=1973, undated=False
    )
    for zone, eligible in [("Etc/GMT+12", False), ("Etc/GMT-14", True)]:
        await session.execute(text("SELECT set_config('TimeZone', :zone, true)"), {"zone": zone})
        if surface == "bulk":
            ids = await latest_versions_global(
                session, jurisdictions=("xa",), from_year=1973, to_year=1973
            )
            assert None not in ids and (version in ids) == eligible
        elif surface == "count":
            assert await count_in_scope(session, scope) == int(eligible)
        elif surface == "embedded":
            assert await count_embedded_versions(session, scope) == int(eligible)
        elif surface == "goods":
            rows = await find_versions_by_goods_code(session, "84713000", current_only=True)
            assert (version in {r.version_id for r in rows}) == eligible
        else:
            hits = await hybrid_search(
                session,
                query_vec=[1.0] + [0.0] * 767,
                query_text="" if surface == "dense" else "Thermometers",
                model_id="absent" if surface == "lexical" else "test-model",
                version_ids=scope,
                k=10,
                candidate_pool=30,
                rrf_k=60,
            )
            assert bool(hits) == eligible


async def test_a_newer_root_in_another_language_does_not_replace_the_base_text(
    session: AsyncSession,
) -> None:
    number = uuid.uuid4().hex
    code = "xa"
    base = await _save(session, code, number, "2020-01-01", year=1987)
    later = await _save(session, code, number, "2021-01-01", year=1987, language="fra")
    assert await _current(session, base) == [later]
    ids = await latest_versions_global(session, jurisdictions=(code,))
    assert set(ids) & {base, later} == {base}
    scope = await current_scope(
        session, jurisdictions=(code,), from_year=1987, to_year=1987, undated=False
    )
    languages, params = scope_languages_sql(scope)
    assert list(await session.scalars(text(languages), params)) == ["eng"]
    joins, predicate, params = scope_filter(scope, "v.id")
    rows = await session.scalars(
        text(f"SELECT v.id FROM versions v {joins} WHERE {predicate}"),  # noqa: S608
        params,
    )
    assert set(rows) & {base, later} == {base}


async def test_concurrent_writers_leave_one_current_version(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    n = uuid.uuid4().hex[:8]
    async with factory() as s:
        base = await _save(s, "xa", n, "2020-01-01")
        await s.commit()
    try:
        a, b = factory(), factory()
        async with a, b:
            await _save(a, "xa", n, "2021-01-01")
            # Blocks on the law's lock until `a` commits, then sees its row.
            second = asyncio.create_task(_save(b, "xa", n, "2022-01-01"))
            await asyncio.sleep(0.5)
            assert not second.done()
            await a.commit()
            winner = await second
            await b.commit()
        async with factory() as s:
            assert await _current(s, base) == [winner]
    finally:
        async with factory() as s:
            await s.execute(
                text("DELETE FROM laws WHERE id = (SELECT law_id FROM versions WHERE id = :v)"),
                {"v": base},
            )
            await s.commit()


async def test_current_scope_searches_and_counts_what_the_id_list_does(
    session: AsyncSession,
) -> None:
    code = "xy"
    tag = uuid.uuid4().hex[:6]
    old = await _save(session, code, f"{tag}a", "2020-01-01", body=f"tenancy deposit {tag}")
    new = await _save(session, code, f"{tag}a", "2021-01-01", body=f"tenancy deposit {tag}")
    future = await _save(session, code, f"{tag}a", "9999-01-01", body=f"deposit {tag}")
    dated = await _save(session, code, f"{tag}b", "2020-01-01", body=f"deposit rules {tag}")
    undated = await _save(session, code, f"{tag}c", "2020-01-01", body=f"deposit {tag}", year=None)
    for vid in (new, dated, future):
        await embed_and_stamp(session, vid, client=_FixedVectors(), path_context=False)  # type: ignore[arg-type]
    jid = (
        await session.execute(text("SELECT id FROM jurisdictions WHERE code = :c"), {"c": code})
    ).scalar_one()

    async def search(scope: object) -> set[uuid.UUID]:
        rows = await hybrid_search(
            session,
            query_vec=[1.0] + [0.0] * 767,
            query_text=f"deposit {tag}",
            version_ids=scope,  # type: ignore[arg-type]
            k=10,
            candidate_pool=30,
            rrf_k=60,
            model_id="test-model",
        )
        # A set: every test vector is equal, so plans may order the ties apart.
        return {r[0] for r in rows}

    ids = await latest_versions_global(session, jurisdictions=(code,))
    scope = await current_scope(session, jurisdictions=(code,))
    assert scope == CurrentScope(jurisdiction_ids=(jid,))
    assert future not in ids
    assert old not in ids and {new, dated, undated} <= set(ids)
    hits = await search(ids)
    hit_versions = await session.scalars(
        text("SELECT DISTINCT version_id FROM provisions WHERE id = ANY(:ids)"), {"ids": list(hits)}
    )
    assert set(hit_versions) & {old, new, future} == {new}
    assert await search(scope) == hits
    assert await count_in_scope(session, scope) == len(ids)
    assert await count_embedded_versions(session, scope) == await count_embedded_versions(
        session, ids
    )
    # A year range admits the undated law unless asked not to.
    assert await count_in_scope(
        session, CurrentScope(jurisdiction_ids=(jid,), from_year=2020)
    ) == len(ids)
    assert (
        await count_in_scope(
            session, CurrentScope(jurisdiction_ids=(jid,), from_year=2020, undated=False)
        )
        == len(ids) - 1
    )
    nowhere = await current_scope(session, jurisdictions=("no-such-code",))
    assert not nowhere and await search(nowhere) == set()
    assert await count_in_scope(session, nowhere) == 0


def test_an_id_list_binds_as_one_array() -> None:
    ids = [uuid.uuid4()]
    assert scope_filter(ids, "p.version_id") == (
        "",
        "p.version_id = ANY(:version_ids)",
        {"version_ids": ids},
    )


async def test_draft_only_scope_counts_and_selects_only_on_opt_in(session: AsyncSession) -> None:
    code = "xy"
    version = await _save(session, code, uuid.uuid4().hex, "2020-01-01", body="deposit")
    await session.execute(
        text("UPDATE laws SET status='draft' WHERE id=(SELECT law_id FROM versions WHERE id=:v)"),
        {"v": version},
    )
    await embed_and_stamp(session, version, client=_FixedVectors(), path_context=False)  # type: ignore[arg-type]
    scope = await current_scope(session, jurisdictions=(code,))
    assert (
        await count_in_scope(session, scope),
        await count_embedded_versions(session, scope),
    ) == (
        0,
        0,
    )
    for include_drafts in (False, True):
        scope = await current_scope(session, jurisdictions=(code,), include_drafts=include_drafts)
        joins, predicate, params = scope_filter(scope, "v.id")
        selected = await session.scalars(
            text(f"SELECT v.id FROM versions v {joins} WHERE {predicate}"), params
        )
        assert selected.all() == ([version] if include_drafts else [])
    assert await count_in_scope(session, scope) == 1
    assert await count_embedded_versions(session, scope) == 1
