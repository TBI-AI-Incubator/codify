"""Retain legacy provenance and refuse to flatten independent corpora."""

import hashlib
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.exc import DBAPIError

from tests.storage.test_embeddings_by_jurisdiction import _migrate, _sync
from tests.storage.test_embeddings_by_jurisdiction import temp_db as temp_db

pytestmark = pytest.mark.integration


def test_backfill_and_guarded_downgrade(temp_db):
    _migrate(temp_db, command.upgrade, "0033_effect_history")
    engine = create_engine(_sync(temp_db))
    law, version = uuid4(), uuid4()
    digest = hashlib.sha256(b"a reed bends").hexdigest()
    try:
        with engine.begin() as conn:
            jurisdiction = conn.scalar(
                text("""
                INSERT INTO jurisdictions (code, name) VALUES ('xb', 'Reed') RETURNING id
            """)
            )
            conn.execute(
                text("""
                INSERT INTO laws (id, jurisdiction_id, title, doctype, frbr_work_uri)
                VALUES (:id, :j, 'Reeds', 'act', '/akn/xb/act/2026/1')
            """),
                {"id": law, "j": jurisdiction},
            )
            conn.execute(
                text("""
                INSERT INTO source_documents (sha256, original_filename, byte_size, object_key)
                VALUES (:hash, 'reed.txt', 12, 'archive/reed.txt')
            """),
                {"hash": digest},
            )
            conn.execute(
                text("""
                INSERT INTO versions (id, law_id, source_sha256, expression_uri,
                    expression_date, language, akn_xml)
                VALUES (:id, :law, :hash, '/akn/xb/act/2026/1/eng', current_date, 'eng', '')
            """),
                {"id": version, "law": law, "hash": digest},
            )
            before = conn.execute(text("SELECT id, updated_at FROM laws ORDER BY id")).all()

        def interrupt_validation(conn, cursor, statement, parameters, context, many):
            if statement == "ALTER TABLE versions VALIDATE CONSTRAINT versions_source_complete":
                raise RuntimeError("interrupted validation")

        event.listen(Engine, "before_cursor_execute", interrupt_validation)
        try:
            with pytest.raises(RuntimeError, match="interrupted validation"):
                _migrate(temp_db, command.upgrade, "0034_corpus_ownership")
        finally:
            event.remove(Engine, "before_cursor_execute", interrupt_validation)
        with engine.begin() as conn:
            retained_source = conn.scalar(text("SELECT source_id FROM versions"))
            assert retained_source is not None
        _migrate(temp_db, command.upgrade, "0034_corpus_ownership")
        with engine.begin() as conn:
            row = conn.execute(
                text("""
                SELECT v.id, l.id, s.sha256, s.object_key FROM versions v
                JOIN laws l ON (v.law_id, v.corpus_id) = (l.id, l.corpus_id)
                JOIN source_documents s ON (v.source_id, v.corpus_id) = (s.id, s.corpus_id)
            """)
            ).one()
            assert tuple(row) == (version, law, digest, "archive/reed.txt")
            assert conn.scalar(text("SELECT source_id FROM versions")) == retained_source
            assert conn.execute(text("SELECT id, updated_at FROM laws ORDER BY id")).all() == before
            assert (
                str(conn.scalar(text("SELECT corpus_id FROM laws WHERE id = :id"), {"id": law}))
                == "00000000-0000-4000-8000-000000000001"
            )
            assert conn.scalar(
                text("SELECT pg_get_indexdef('versions_source_id_idx'::regclass)")
            ).endswith("USING btree (source_id) WHERE (source_id IS NOT NULL)")
            other = conn.scalar(text("INSERT INTO corpora DEFAULT VALUES RETURNING id"))
            conn.execute(
                text("""
                INSERT INTO source_documents (corpus_id, sha256, original_filename,
                                              byte_size, object_key)
                VALUES (:other, :hash, 'reed.txt', 12, 'copy/reed.txt')
            """),
                {"other": other, "hash": digest},
            )
        with pytest.raises(DBAPIError, match="multiple populated corpora"):
            _migrate(temp_db, command.downgrade, "0033_effect_history")
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM source_documents WHERE corpus_id = :id"), {"id": other})
        _migrate(temp_db, command.downgrade, "0033_effect_history")
        with engine.begin() as conn:
            row = conn.execute(
                text("""
                SELECT v.id, v.law_id, s.sha256, s.object_key FROM versions v
                JOIN source_documents s ON s.sha256 = v.source_sha256
            """)
            ).one()
            assert tuple(row) == (version, law, digest, "archive/reed.txt")
    finally:
        engine.dispose()
