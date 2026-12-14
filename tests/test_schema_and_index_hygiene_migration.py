"""Migration 0036 drops `provisions.text_search` and low-value indexes, replaces
wide single-column indexes with tighter composites, and adds missing FK/query indexes."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

pytestmark = pytest.mark.integration

_CORE_INI = Path(__file__).resolve().parents[1] / "alembic.ini"
_BASE_URL = os.environ.get(
    "POSTGRES_URL", "postgresql://codify:codify@localhost:5432/codify"
)
_REVISION = "0036_schema_and_index_hygiene"
_PREVIOUS = "0035_corpus_ownership"
_NIL = "'00000000-0000-0000-0000-000000000000'"

_INDEXES = """
SELECT c.relname, t.relname, am.amname,
       array(SELECT pg_get_indexdef(i.indexrelid, k, true)
             FROM generate_series(1, i.indnkeyatts) k),
       i.indisvalid
FROM pg_index i
JOIN pg_class c ON c.oid = i.indexrelid
JOIN pg_class t ON t.oid = i.indrelid
JOIN pg_am am ON am.oid = c.relam
JOIN pg_namespace n ON n.oid = t.relnamespace
WHERE n.nspname = 'public'
"""


def _sync(url: str) -> str:
    return (
        make_url(url)
        .set(drivername="postgresql+psycopg")
        .render_as_string(hide_password=False)
    )


@pytest.fixture
def temp_db() -> Iterator[str]:
    admin = create_engine(_sync(_BASE_URL), isolation_level="AUTOCOMMIT")
    try:
        admin.connect().close()
    except Exception:
        admin.dispose()
        if os.environ.get("REQUIRE_DB") == "1":
            pytest.fail("REQUIRE_DB=1 but POSTGRES_URL is not reachable")
        pytest.skip("POSTGRES_URL not reachable")
    name = f"coreidx36_{uuid.uuid4().hex[:12]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield (
            make_url(_BASE_URL).set(database=name).render_as_string(hide_password=False)
        )
    finally:
        os.environ["POSTGRES_URL"] = _BASE_URL
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def _run(url: str, fn, *args: str) -> None:
    os.environ["POSTGRES_URL"] = url
    fn(Config(str(_CORE_INI)), *args)


def _sql(url: str, statement: str) -> list[tuple]:
    engine = create_engine(_sync(url), isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            result = conn.execute(text(statement))
            return [tuple(r) for r in result] if result.returns_rows else []
    finally:
        engine.dispose()


def _indexes(url: str) -> dict[str, tuple]:
    return {r[0]: r[1:] for r in _sql(url, _INDEXES)}


def _has_text_search(url: str) -> bool:
    rows = _sql(
        url,
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'provisions' "
        "AND column_name = 'text_search'",
    )
    return bool(rows)


@pytest.mark.parametrize(
    "reader",
    [
        f"SELECT id FROM provisions WHERE version_id = {_NIL} AND akn_wid = 'art_1'",
        f"SELECT id FROM sections WHERE version_id = {_NIL} AND akn_wid = 'sec_1'",
        "SELECT id FROM amendment_effects WHERE target_frbr_uri LIKE '/akn/uk/act/2020/1/%'",
        (
            f"SELECT id FROM versions WHERE law_id = {_NIL} "
            "ORDER BY expression_date DESC, ingested_at DESC, id ASC LIMIT 1"
        ),
        (
            f"SELECT id FROM lens_runs WHERE version_id = {_NIL} AND lens_name = 'eu_acquis' "
            "ORDER BY started_at DESC, id DESC LIMIT 1"
        ),
        (
            "SELECT id FROM lens_runs WHERE lens_name = 'eu_acquis' "
            "ORDER BY started_at DESC, id DESC LIMIT 20"
        ),
        (
            f"SELECT id FROM run_artifacts WHERE run_id = {_NIL} AND kind = 'akn_xml' "
            "ORDER BY created_at DESC LIMIT 1"
        ),
        f"DELETE FROM structural_findings WHERE law_id = {_NIL}",
        f"DELETE FROM feedback WHERE version_id = {_NIL}",
    ],
)
def test_each_reader_plans_through_an_index(temp_db: str, reader: str) -> None:
    _run(temp_db, command.upgrade, "head")
    engine = create_engine(_sync(temp_db))
    try:
        with engine.begin() as conn:
            conn.execute(text("SET LOCAL enable_seqscan = off"))
            plan = "\n".join(r[0] for r in conn.execute(text("EXPLAIN " + reader)))
    finally:
        engine.dispose()
    assert "Index Cond" in plan, plan


def test_upgrade_drops_text_search_and_downgrade_restores_schema(temp_db: str) -> None:
    _run(temp_db, command.upgrade, _PREVIOUS)
    assert _has_text_search(temp_db)
    before = _indexes(temp_db)

    _run(temp_db, command.upgrade, _REVISION)
    assert not _has_text_search(temp_db)
    after = _indexes(temp_db)
    assert "provision_embeddings_model_id_idx" not in after
    assert "provisions_version_wid_idx" in after
    assert "provisions_akn_wid_idx" not in after

    _run(temp_db, command.downgrade, _PREVIOUS)
    assert _has_text_search(temp_db)
    assert _indexes(temp_db) == before
