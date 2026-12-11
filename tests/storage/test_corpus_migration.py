"""Retain legacy provenance and refuse to flatten independent corpora."""

import hashlib
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import create_engine, text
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
