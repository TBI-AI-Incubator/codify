"""Namespace source provenance, works and expressions within Core corpora."""

from collections.abc import Iterator
from contextlib import contextmanager

import sqlalchemy as sa
from alembic import op

revision = "0035_corpus_ownership"
down_revision = "0034_page_trace_pins"
branch_labels = None
depends_on = None

_OWNED = ("laws", "versions", "source_documents", "source_spans")
_DEFAULT = "00000000-0000-4000-8000-000000000001"
_UNIQUE = (
    ("laws", "corpus_id, frbr_work_uri"),
    ("versions", "corpus_id, expression_uri"),
    ("source_documents", "corpus_id, sha256"),
    ("source_documents", "id, sha256"),
    ("source_spans", "corpus_id, source_sha256, generation, ordinal"),
    *((table, "id, corpus_id") for table in _OWNED),
)
_LOOKUP_INDEXES = (
    ("source_documents", "sha256"),
    ("laws", "frbr_work_uri"),
    ("versions", "expression_uri"),
)
_CONSTRAINTS = (
    *(
        (table, f"{table}_corpus_id_fkey", "FOREIGN KEY (corpus_id) REFERENCES corpora(id)")
        for table in _OWNED
    ),
    ("source_documents", "sources_id_present", "CHECK (id IS NOT NULL)"),
    (
        "source_spans",
        "source_spans_corpus_id_source_sha256_fkey",
        "FOREIGN KEY (corpus_id, source_sha256) REFERENCES source_documents(corpus_id, sha256) "
        "ON DELETE CASCADE",
    ),
    (
        "versions",
        "versions_law_id_corpus_id_fkey",
        "FOREIGN KEY (law_id, corpus_id) REFERENCES laws(id, corpus_id) ON DELETE CASCADE",
    ),
    (
        "versions",
        "versions_parent_version_id_corpus_id_fkey",
        "FOREIGN KEY (parent_version_id, corpus_id) REFERENCES versions(id, corpus_id) "
        "ON DELETE SET NULL (parent_version_id)",
    ),
    (
        "versions",
        "versions_source_span_id_corpus_id_fkey",
        "FOREIGN KEY (source_span_id, corpus_id) REFERENCES source_spans(id, corpus_id) "
        "ON DELETE SET NULL (source_span_id)",
    ),
    (
        "versions",
        "versions_source_complete",
        "CHECK ((source_id IS NULL) = (source_sha256 IS NULL))",
    ),
    (
        "versions",
        "versions_source_id_corpus_id_fkey",
        "FOREIGN KEY (source_id, corpus_id) REFERENCES source_documents(id, corpus_id) "
        "DEFERRABLE INITIALLY DEFERRED",
    ),
    (
        "versions",
        "versions_source_id_source_sha256_fkey",
        "FOREIGN KEY (source_id, source_sha256) REFERENCES source_documents(id, sha256) "
        "ON DELETE SET NULL",
    ),
)


def _index(name: str, definition: str, *, unique: bool = True) -> None:
    valid = op.get_bind().scalar(
        sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"),
        {"name": name},
    )
    if valid is False:
        op.execute(f"DROP INDEX CONCURRENTLY {name}")
    kind = "UNIQUE " if unique else ""
    op.execute(f"CREATE {kind}INDEX CONCURRENTLY IF NOT EXISTS {name} ON {definition}")


def _backfill(table: str, key: str, column: str, assignment: str, predicate: str) -> None:
    after = None
    while True:
        where = f"{key} > :after AND " if after is not None else ""
        statement = sa.text(f"""
            WITH batch AS MATERIALIZED (
                SELECT {key} FROM {table} WHERE {where}{column} IS NULL AND {predicate}
                ORDER BY {key} LIMIT 2000
            ), changed AS (
                UPDATE {table} t SET {column} = {assignment}
                FROM batch WHERE t.{key} = batch.{key} RETURNING t.{key}
            )
            SELECT {key} FROM changed ORDER BY {key} DESC LIMIT 1
        """)
        after = op.get_bind().scalar(statement, {"after": after})
        if after is None:
            return


def _register_pin_function(source_arg: str) -> None:
    op.execute("DROP FUNCTION register_page_trace_pin(uuid, uuid)")
    op.execute(f"""
        CREATE FUNCTION register_page_trace_pin(source_id uuid, pin_id uuid) RETURNS boolean
        LANGUAGE plpgsql AS $$
        DECLARE whole_document boolean;
        BEGIN
            IF NOT advance_page_trace_pin_fences(ARRAY[{source_arg}]) THEN RETURN false; END IF;
            -- A source span reads shared pages outside the version-owned trace.
            -- UNION also terminates damaged cycles, which cannot prove a complete lineage.
            WITH RECURSIVE lineage AS (
                SELECT id, parent_version_id, source_span_id FROM versions WHERE id={source_arg}
                UNION
                SELECT p.id, p.parent_version_id, p.source_span_id
                FROM versions p JOIN lineage c ON p.id=c.parent_version_id
            )
            SELECT bool_or(parent_version_id IS NULL) AND bool_and(source_span_id IS NULL)
            INTO whole_document FROM lineage;
            IF whole_document IS NOT TRUE THEN RETURN false; END IF;
            INSERT INTO page_trace_pins (id, source_version_id) VALUES (pin_id, {source_arg})
            ON CONFLICT (id) DO NOTHING;
            RETURN EXISTS (
                SELECT FROM page_trace_pins WHERE id=pin_id AND source_version_id={source_arg}
            );
        END $$
    """)


@contextmanager
def _autocommit_with_timeout() -> Iterator[None]:
    with op.get_context().autocommit_block():
        connection = op.get_bind()
        previous = connection.scalar(sa.text("SHOW lock_timeout"))
        op.execute("SET lock_timeout = '5s'")
        try:
            yield
        finally:
            connection.execute(
                sa.text("SELECT set_config('lock_timeout', :previous, false)"),
                {"previous": previous},
            )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("CREATE TABLE IF NOT EXISTS corpora (id uuid PRIMARY KEY DEFAULT gen_random_uuid())")
    op.execute(f"INSERT INTO corpora (id) VALUES ('{_DEFAULT}') ON CONFLICT DO NOTHING")
    for table in _OWNED:
        op.execute(
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS corpus_id uuid "
            f"NOT NULL DEFAULT '{_DEFAULT}'"
        )
    op.execute("ALTER TABLE source_documents ADD COLUMN IF NOT EXISTS id uuid")
    op.execute("ALTER TABLE source_documents ALTER COLUMN id SET DEFAULT gen_random_uuid()")
    op.execute("ALTER TABLE versions ADD COLUMN IF NOT EXISTS source_id uuid")

    _register_pin_function("register_page_trace_pin.source_id")

    with _autocommit_with_timeout():
        _backfill("source_documents", "sha256", "id", "gen_random_uuid()", "TRUE")
        _backfill(
            "versions",
            "id",
            "source_id",
            "(SELECT s.id FROM source_documents s WHERE s.sha256 = t.source_sha256)",
            "source_sha256 IS NOT NULL",
        )
        _index("source_documents_uuid_pk", "source_documents (id)")
        _index(
            "versions_source_id_idx",
            "versions (source_id) WHERE source_id IS NOT NULL",
            unique=False,
        )
        for table, column in _LOOKUP_INDEXES:
            _index(f"{table}_{column}_idx", f"{table} ({column})", unique=False)
        for table, columns in _UNIQUE:
            name = f"{table}_{columns.replace(', ', '_')}_key"
            _index(name, f"{table} ({columns})")
            if not _constraint_exists(table, name):
                op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} UNIQUE USING INDEX {name}")
        for table, name, definition in _CONSTRAINTS:
            if not _constraint_exists(table, name):
                op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} {definition} NOT VALID")
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")

    previous = op.get_bind().scalar(sa.text("SHOW lock_timeout"))
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE versions DROP CONSTRAINT versions_source_sha256_fkey")
    op.execute("ALTER TABLE source_spans DROP CONSTRAINT source_spans_source_sha256_fkey")
    op.execute("ALTER TABLE source_documents ALTER COLUMN id SET NOT NULL")
    op.execute(
        "ALTER TABLE source_documents DROP CONSTRAINT sources_id_present, "
        "DROP CONSTRAINT source_documents_pkey, "
        "ADD PRIMARY KEY USING INDEX source_documents_uuid_pk"
    )
    op.execute("ALTER TABLE laws DROP CONSTRAINT laws_frbr_work_uri_key")
    op.execute("ALTER TABLE source_spans DROP CONSTRAINT source_spans_generation_ordinal_key")
    op.execute("ALTER TABLE versions DROP CONSTRAINT versions_expression_uri_key")
    op.execute("""CREATE FUNCTION enforce_corpus_owner() RETURNS trigger LANGUAGE plpgsql AS $$
                  BEGIN
                      RAISE EXCEPTION 'Corpus ownership is immutable' USING ERRCODE = '23514';
                  END $$""")
    for table in _OWNED:
        op.execute(f"""CREATE TRIGGER immutable_corpus BEFORE UPDATE OF corpus_id ON {table}
                       FOR EACH ROW WHEN (OLD.corpus_id IS DISTINCT FROM NEW.corpus_id)
                       EXECUTE FUNCTION enforce_corpus_owner()""")

    _restore_local_timeout(previous)


def _restore_local_timeout(previous: str) -> None:
    op.get_bind().execute(
        sa.text("SELECT set_config('lock_timeout', :previous, true)"), {"previous": previous}
    )


def _constraint_exists(table: str, name: str) -> bool:
    return bool(
        op.get_bind().scalar(
            sa.text(
                "SELECT EXISTS (SELECT FROM pg_constraint WHERE conrelid = to_regclass(:t) "
                "AND conname = :n)"
            ),
            {"t": table, "n": name},
        )
    )


def downgrade() -> None:
    previous = op.get_bind().scalar(sa.text("SHOW lock_timeout"))
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "LOCK TABLE corpora, laws, versions, source_documents, source_spans "
        "IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""DO $$ BEGIN IF (SELECT count(*) FROM (SELECT corpus_id FROM laws UNION
                  SELECT corpus_id FROM source_documents) owned) > 1 THEN
                  RAISE EXCEPTION 'Cannot downgrade multiple populated corpora'; END IF; END $$""")
    for table in ("versions", "source_spans", "laws", "source_documents"):
        op.execute(f"DROP TRIGGER immutable_corpus ON {table}")
        op.execute(f"ALTER TABLE {table} DROP COLUMN corpus_id")
    op.execute("ALTER TABLE versions DROP COLUMN source_id, ADD UNIQUE (expression_uri)")
    op.execute("ALTER TABLE laws ADD UNIQUE (frbr_work_uri)")
    op.execute("ALTER TABLE source_documents DROP COLUMN id, ADD PRIMARY KEY (sha256)")
    op.execute("""ALTER TABLE versions ADD FOREIGN KEY (source_sha256)
                  REFERENCES source_documents(sha256) ON DELETE SET NULL""")
    op.execute("""ALTER TABLE source_spans ADD FOREIGN KEY (source_sha256)
                  REFERENCES source_documents(sha256) ON DELETE CASCADE,
                  ADD CONSTRAINT source_spans_generation_ordinal_key
                      UNIQUE (source_sha256, generation, ordinal)""")
    op.execute("DROP FUNCTION enforce_corpus_owner()")
    _register_pin_function("source_id")
    for table, column in _LOOKUP_INDEXES:
        op.execute(f"DROP INDEX {table}_{column}_idx")
    op.execute("DROP TABLE corpora")
    _restore_local_timeout(previous)
