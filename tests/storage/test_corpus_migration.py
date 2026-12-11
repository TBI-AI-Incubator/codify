"""Retain legacy provenance and refuse to flatten independent corpora."""

import hashlib
from importlib import import_module
from uuid import uuid4

import pytest
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.exc import DBAPIError

from tests.storage.test_embeddings_by_jurisdiction import _migrate, _sync
from tests.storage.test_embeddings_by_jurisdiction import temp_db as temp_db

pytestmark = pytest.mark.integration


def test_backfill_and_guarded_downgrade(temp_db):
    _migrate(temp_db, command.upgrade, "0034_page_trace_pins")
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
            pin = text("SELECT register_page_trace_pin(source_id => :version, pin_id => :pin)")
            pin_args = {"version": version, "pin": uuid4()}
            assert conn.scalar(pin, pin_args)
            before = conn.execute(text("SELECT id, updated_at FROM laws ORDER BY id")).all()

        def interrupt_validation(conn, cursor, statement, parameters, context, many):
            if statement == "ALTER TABLE versions VALIDATE CONSTRAINT versions_source_complete":
                raise RuntimeError("interrupted validation")

        event.listen(Engine, "before_cursor_execute", interrupt_validation)
        try:
            with pytest.raises(RuntimeError, match="interrupted validation"):
                _migrate(temp_db, command.upgrade, "0035_corpus_ownership")
        finally:
            event.remove(Engine, "before_cursor_execute", interrupt_validation)
        with engine.begin() as conn:
            retained_source = conn.scalar(text("SELECT source_id FROM versions"))
            assert retained_source is not None
        _migrate(temp_db, command.upgrade, "0035_corpus_ownership")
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
            assert conn.scalar(pin, pin_args)
            for table, column in (
                ("laws", "frbr_work_uri"),
                ("versions", "expression_uri"),
                ("source_documents", "sha256"),
            ):
                index = f"{table}_{column}_idx"
                assert conn.scalar(
                    text("SELECT pg_get_indexdef(to_regclass(:index))"), {"index": index}
                ).endswith(f"USING btree ({column})")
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
            _migrate(temp_db, command.downgrade, "0034_page_trace_pins")
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM source_documents WHERE corpus_id = :id"), {"id": other})
        _migrate(temp_db, command.downgrade, "0034_page_trace_pins")
        with engine.begin() as conn:
            assert conn.scalar(pin, pin_args)
            row = conn.execute(
                text("""
                SELECT v.id, v.law_id, s.sha256, s.object_key FROM versions v
                JOIN source_documents s ON s.sha256 = v.source_sha256
            """)
            ).one()
            assert tuple(row) == (version, law, digest, "archive/reed.txt")
    finally:
        engine.dispose()


@pytest.mark.parametrize("composite_first", [False, True], ids=["single-first", "composite-first"])
def test_delete_referenced_span_and_parent(temp_db, composite_first):
    from codify.storage.corpora import DEFAULT_CORPUS_ID

    _migrate(temp_db, command.upgrade, "0035_corpus_ownership")
    engine = create_engine(_sync(temp_db))
    try:
        with engine.begin() as conn:
            for column in ("source_span_id", "parent_version_id"):
                first = f"versions_{column}_fkey"
                second = f"versions_{column}_corpus_id_fkey"
                if composite_first:
                    first, second = second, first
                for name in (first, second):
                    definition = conn.scalar(
                        text("""
                            SELECT pg_get_constraintdef(oid) FROM pg_constraint
                            WHERE conrelid = 'versions'::regclass AND conname = :name
                        """),
                        {"name": name},
                    )
                    assert definition
                    conn.execute(text(f"ALTER TABLE versions DROP CONSTRAINT {name}"))
                    conn.execute(text(f"ALTER TABLE versions ADD CONSTRAINT {name} {definition}"))

            jurisdiction = conn.scalar(
                text("""
                INSERT INTO jurisdictions (code, name) VALUES ('xb', 'Reed') RETURNING id
            """)
            )
            digest = hashlib.sha256(b"the reed beds").hexdigest()
            source_corpus = conn.scalar(
                text("""
                    INSERT INTO source_documents (sha256, original_filename, byte_size, object_key)
                    VALUES (:digest, 'beds.txt', 13, 'archive/beds.txt') RETURNING corpus_id
                """),
                {"digest": digest},
            )
            assert source_corpus == DEFAULT_CORPUS_ID
            span, span_corpus = conn.execute(
                text("""
                    INSERT INTO source_spans (id, source_sha256, generation, ordinal, kind,
                                             first_page, last_page, start_offset)
                    VALUES (gen_random_uuid(), :digest, 1, 1, 'act', 1, 1, 0)
                    RETURNING id, corpus_id
                """),
                {"digest": digest},
            ).one()
            assert span_corpus == DEFAULT_CORPUS_ID
            parent = None
            for work in ("/akn/xb/act/2026/1", "/akn/xb/act/2026/2"):
                law, law_corpus = conn.execute(
                    text("""
                        INSERT INTO laws (jurisdiction_id, title, doctype, frbr_work_uri)
                        VALUES (:j, 'Reeds', 'act', :work) RETURNING id, corpus_id
                    """),
                    {"j": jurisdiction, "work": work},
                ).one()
                assert law_corpus == DEFAULT_CORPUS_ID
                version, version_corpus = conn.execute(
                    text("""
                        INSERT INTO versions (law_id, expression_uri, expression_date, language,
                                              akn_xml, parent_version_id, source_span_id)
                        VALUES (:law, :uri, current_date, 'eng', '', :parent, :span)
                        RETURNING id, corpus_id
                    """),
                    {"law": law, "uri": work + "/eng", "parent": parent, "span": span},
                ).one()
                assert version_corpus == DEFAULT_CORPUS_ID
                if parent is None:
                    parent, parent_law = version, law
            conn.execute(text("DELETE FROM source_spans WHERE id = :id"), {"id": span})
            conn.execute(text("DELETE FROM laws WHERE id = :id"), {"id": parent_law})
            assert conn.execute(
                text("SELECT parent_version_id, source_span_id, corpus_id FROM versions")
            ).one() == (None, None, DEFAULT_CORPUS_ID)
    finally:
        engine.dispose()


def test_corpus_migration_restores_lock_timeout(temp_db):
    _migrate(temp_db, command.upgrade, "0034_page_trace_pins")
    migration = import_module("codify.migrations.versions.0035_corpus_ownership")
    engine = create_engine(_sync(temp_db))
    try:
        with engine.connect() as conn:
            conn.execute(text("SET lock_timeout = '17s'"))
            conn.commit()
            context = MigrationContext.configure(conn)
            with Operations.context(context), context.begin_transaction():
                migration.upgrade()
                assert conn.scalar(text("SHOW lock_timeout")) == "17s"
                migration.downgrade()
                assert conn.scalar(text("SHOW lock_timeout")) == "17s"
    finally:
        engine.dispose()
