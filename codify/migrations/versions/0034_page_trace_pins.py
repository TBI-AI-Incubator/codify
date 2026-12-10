"""Revoke pins when source text, provenance, human approval or OCR evidence changes."""

from alembic import op

from codify.storage.page_trace_pins import ensure_page_trace_pin_table

revision = "0034_page_trace_pins"
down_revision = "0033_effect_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '2s'")
    ensure_page_trace_pin_table(op.execute)
    op.execute("""
        CREATE FUNCTION register_page_trace_pin(source_id uuid, pin_id uuid) RETURNS boolean
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM 1 FROM versions WHERE id=source_id FOR NO KEY UPDATE;
            IF NOT FOUND THEN RETURN false; END IF;
            INSERT INTO page_trace_pins (id, source_version_id) VALUES (pin_id, source_id)
            ON CONFLICT (id) DO NOTHING;
            RETURN EXISTS (
                SELECT FROM page_trace_pins WHERE id=pin_id AND source_version_id=source_id
            );
        END $$
    """)
    op.execute("""
        CREATE FUNCTION revoke_changed_page_trace_pins() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE sources uuid[];
        BEGIN
            IF TG_OP='INSERT' THEN
                SELECT array_agg(DISTINCT version_id) INTO sources FROM new_pages
                WHERE version_id IS NOT NULL;
            ELSIF TG_OP='DELETE' THEN
                SELECT array_agg(DISTINCT version_id) INTO sources FROM old_pages
                WHERE version_id IS NOT NULL;
            ELSE
                SELECT array_agg(DISTINCT source_id) INTO sources
                FROM old_pages o FULL JOIN new_pages n USING (id)
                CROSS JOIN LATERAL (VALUES (o.version_id), (n.version_id)) owners(source_id)
                WHERE source_id IS NOT NULL AND
                    (o.version_id,o.page_number,o.engine,o.model,o.dpi,o.text,o.rival_text,
                     o.divergence,o.layout,o.metrics) IS DISTINCT FROM
                    (n.version_id,n.page_number,n.engine,n.model,n.dpi,n.text,n.rival_text,
                     n.divergence,n.layout,n.metrics);
            END IF;
            IF sources IS NOT NULL THEN
                -- Wait for an in-flight first registration even if no pin is visible yet.
                -- The following statement reads a fresh snapshot after the lock is granted.
                PERFORM 1 FROM versions WHERE id=ANY(sources) ORDER BY id FOR NO KEY UPDATE;
                DELETE FROM page_trace_pins WHERE source_version_id=ANY(sources);
            END IF;
            RETURN NULL;
        END $$
    """)
    for event, tables in (
        ("INSERT", "NEW TABLE AS new_pages"),
        ("DELETE", "OLD TABLE AS old_pages"),
        ("UPDATE", "OLD TABLE AS old_pages NEW TABLE AS new_pages"),
    ):
        op.execute(f"""
            CREATE TRIGGER revoke_page_trace_pins_{event.lower()} AFTER {event} ON page_reads
            REFERENCING {tables} FOR EACH STATEMENT
            EXECUTE FUNCTION revoke_changed_page_trace_pins()
        """)

    op.execute("""
        CREATE FUNCTION revoke_changed_version_pins() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            DELETE FROM page_trace_pins WHERE source_version_id=NEW.id;
            RETURN NULL;
        END $$
    """)
    # Narrow the event to source evidence: grading the same text should not
    # revoke the consumer pin used to write that very grade.
    fields = (
        "akn_xml",
        "reviewed_at",
        "reviewed_by",
        "source_sha256",
        "source_akn_sha256",
        "parent_version_id",
        "source_span_id",
        "law_id",
        "expression_uri",
        "expression_date",
        "language",
        "ocr_source",
        "ocr_model",
        "structure_halt",
    )
    old = ", ".join(f"OLD.{field}" for field in fields)
    new = ", ".join(f"NEW.{field}" for field in fields)
    op.execute(f"""
        CREATE TRIGGER revoke_version_evidence_pins AFTER UPDATE OF {", ".join(fields)} ON versions
        FOR EACH ROW WHEN (({old}) IS DISTINCT FROM ({new}))
        EXECUTE FUNCTION revoke_changed_version_pins()
    """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '2s'")
    for event in ("insert", "delete", "update"):
        op.execute(f"DROP TRIGGER revoke_page_trace_pins_{event} ON page_reads")
    op.execute("DROP TRIGGER revoke_version_evidence_pins ON versions")
    op.execute("DROP FUNCTION revoke_changed_version_pins()")
    op.execute("DROP FUNCTION revoke_changed_page_trace_pins()")
    op.execute("DROP FUNCTION register_page_trace_pin(uuid, uuid)")
    op.execute("DROP TABLE page_trace_pins")
