"""Namespace source provenance, works and expressions within Core corpora."""

from alembic import op

revision = "0034_corpus_ownership"
down_revision = "0033_effect_history"
branch_labels = None
depends_on = None

_OWNED = ("laws", "versions", "source_documents", "source_spans")


def upgrade() -> None:
    op.execute("CREATE TABLE corpora (id uuid PRIMARY KEY DEFAULT gen_random_uuid())")
    op.execute("INSERT INTO corpora DEFAULT VALUES")
    for table in _OWNED:
        op.execute(f"ALTER TABLE {table} ADD COLUMN corpus_id uuid REFERENCES corpora(id)")
        op.execute(f"UPDATE {table} SET corpus_id = (SELECT id FROM corpora)")
        op.execute(f"ALTER TABLE {table} ALTER COLUMN corpus_id SET NOT NULL")
    op.execute("ALTER TABLE source_documents ADD COLUMN id uuid NOT NULL DEFAULT gen_random_uuid()")
    op.execute("ALTER TABLE versions ADD COLUMN source_id uuid")
    op.execute("""UPDATE versions v SET source_id = s.id FROM source_documents s
                  WHERE s.sha256 = v.source_sha256""")
    op.execute("ALTER TABLE versions DROP CONSTRAINT versions_source_sha256_fkey")
    op.execute("ALTER TABLE source_spans DROP CONSTRAINT source_spans_source_sha256_fkey")
    op.execute("""ALTER TABLE source_documents DROP CONSTRAINT source_documents_pkey,
                  ADD PRIMARY KEY (id), ADD UNIQUE (corpus_id, sha256),
                  ADD UNIQUE (id, sha256)""")
    for table in _OWNED:
        op.execute(f"ALTER TABLE {table} ADD UNIQUE (id, corpus_id)")
    op.execute("""ALTER TABLE laws DROP CONSTRAINT laws_frbr_work_uri_key,
                  ADD UNIQUE (corpus_id, frbr_work_uri)""")
    op.execute("""ALTER TABLE source_spans DROP CONSTRAINT source_spans_generation_ordinal_key,
                  ADD UNIQUE (corpus_id, source_sha256, generation, ordinal),
                  ADD FOREIGN KEY (corpus_id, source_sha256)
                      REFERENCES source_documents(corpus_id, sha256) ON DELETE CASCADE""")
    op.execute("""ALTER TABLE versions DROP CONSTRAINT versions_expression_uri_key,
                  ADD UNIQUE (corpus_id, expression_uri),
                  ADD FOREIGN KEY (law_id, corpus_id)
                      REFERENCES laws(id, corpus_id) ON DELETE CASCADE,
                  ADD FOREIGN KEY (parent_version_id, corpus_id) REFERENCES versions(id, corpus_id),
                  ADD FOREIGN KEY (source_span_id, corpus_id)
                      REFERENCES source_spans(id, corpus_id),
                  ADD CONSTRAINT versions_source_complete
                      CHECK ((source_id IS NULL) = (source_sha256 IS NULL)),
                  ADD FOREIGN KEY (source_id, corpus_id)
                      REFERENCES source_documents(id, corpus_id) DEFERRABLE INITIALLY DEFERRED,
                  ADD FOREIGN KEY (source_id, source_sha256)
                      REFERENCES source_documents(id, sha256) ON DELETE SET NULL""")

    op.execute("""CREATE FUNCTION enforce_corpus_owner() RETURNS trigger LANGUAGE plpgsql AS $$
                  BEGIN
                      RAISE EXCEPTION 'Corpus ownership is immutable' USING ERRCODE = '23514';
                  END $$""")
    for table in _OWNED:
        op.execute(f"""CREATE TRIGGER immutable_corpus BEFORE UPDATE OF corpus_id ON {table}
                       FOR EACH ROW WHEN (OLD.corpus_id IS DISTINCT FROM NEW.corpus_id)
                       EXECUTE FUNCTION enforce_corpus_owner()""")


def downgrade() -> None:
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
    op.execute("DROP TABLE corpora")
