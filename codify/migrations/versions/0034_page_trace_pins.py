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
        CREATE TABLE page_trace_pin_fences (
            source_version_id uuid PRIMARY KEY REFERENCES versions(id) ON DELETE CASCADE,
            revision bigint NOT NULL DEFAULT 1
        )
    """)
    op.execute("""
        CREATE FUNCTION advance_page_trace_pin_fences(sources uuid[]) RETURNS boolean
        LANGUAGE plpgsql AS $$
        BEGIN
            -- Most writes change one trace. For a transfer, lock originals before
            -- descendants, as a lineage reader does, then order peers by UUID.
            IF cardinality(sources)=1 THEN
                PERFORM 1 FROM versions WHERE id=sources[1] FOR NO KEY UPDATE;
            ELSE
                PERFORM 1 FROM (
                    WITH RECURSIVE ancestors AS (
                        SELECT id AS owner, id, parent_version_id
                        FROM versions WHERE id=ANY(sources)
                        UNION
                        SELECT a.owner, p.id, p.parent_version_id
                        FROM versions p JOIN ancestors a ON p.id=a.parent_version_id
                    ), depths AS (
                        SELECT owner, count(*) AS depth FROM ancestors GROUP BY owner
                    )
                    SELECT v.id FROM versions v JOIN depths d ON v.id=d.owner
                    ORDER BY d.depth, v.id FOR NO KEY UPDATE OF v
                ) locked_versions;
            END IF;
            IF NOT FOUND THEN RETURN false; END IF;
            -- A row lock alone cannot advance a repeatable-read snapshot. The
            -- conflicting write makes an obsolete reader or writer retry its transaction.
            INSERT INTO page_trace_pin_fences(source_version_id)
            SELECT id FROM versions WHERE id=ANY(sources) ORDER BY id
            ON CONFLICT (source_version_id)
            DO UPDATE SET revision=page_trace_pin_fences.revision+1;
            RETURN true;
        END $$
    """)
    op.execute("""
        CREATE FUNCTION register_page_trace_pin(source_id uuid, pin_id uuid) RETURNS boolean
        LANGUAGE plpgsql AS $$
        DECLARE whole_document boolean;
        BEGIN
            IF NOT advance_page_trace_pin_fences(ARRAY[source_id]) THEN RETURN false; END IF;
            -- A source span reads shared pages outside the version-owned trace.
            -- UNION also terminates damaged cycles, which cannot prove a complete lineage.
            WITH RECURSIVE lineage AS (
                SELECT id, parent_version_id, source_span_id FROM versions WHERE id=source_id
                UNION
                SELECT p.id, p.parent_version_id, p.source_span_id
                FROM versions p JOIN lineage c ON p.id=c.parent_version_id
            )
            SELECT bool_or(parent_version_id IS NULL) AND bool_and(source_span_id IS NULL)
            INTO whole_document FROM lineage;
            IF whole_document IS NOT TRUE THEN RETURN false; END IF;
            INSERT INTO page_trace_pins (id, source_version_id) VALUES (pin_id, source_id)
            ON CONFLICT (id) DO NOTHING;
            RETURN EXISTS (
                SELECT FROM page_trace_pins WHERE id=pin_id AND source_version_id=source_id
            );
        END $$
    """)
    op.execute("""
        CREATE FUNCTION revoke_page_trace_pins(sources uuid[]) RETURNS void
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM advance_page_trace_pin_fences(sources);
            DELETE FROM page_trace_pins WHERE source_version_id=ANY(sources);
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
                PERFORM revoke_page_trace_pins(sources);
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
            PERFORM revoke_page_trace_pins(ARRAY[NEW.id]);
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

    # An older applied human decision still identifies a contributor even after
    # a later approval has replaced the version's most recent reviewer stamp.
    op.execute("""
        CREATE FUNCTION revoke_changed_approval_pins() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE old_source uuid; new_source uuid;
        BEGIN
            IF TG_OP='UPDATE' AND
                (OLD.version_id, OLD.status, OLD.decided_by, OLD.decided_at) IS NOT DISTINCT FROM
                (NEW.version_id, NEW.status, NEW.decided_by, NEW.decided_at) THEN
                RETURN NULL;
            END IF;
            IF TG_OP<>'INSERT' AND OLD.status='applied'
                AND (OLD.decided_by IS NOT NULL OR OLD.decided_at IS NOT NULL) THEN
                old_source := OLD.version_id;
            END IF;
            IF TG_OP<>'DELETE' AND NEW.status='applied'
                AND (NEW.decided_by IS NOT NULL OR NEW.decided_at IS NOT NULL) THEN
                new_source := NEW.version_id;
            END IF;
            IF old_source IS NOT NULL OR new_source IS NOT NULL THEN
                PERFORM revoke_page_trace_pins(ARRAY[old_source, new_source]);
            END IF;
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER revoke_applied_approval_pins
        AFTER INSERT OR DELETE OR UPDATE OF version_id,status,decided_by,decided_at
        ON repair_proposals FOR EACH ROW EXECUTE FUNCTION revoke_changed_approval_pins()
    """)

    op.execute("""
        CREATE FUNCTION revoke_changed_source_text_pins() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP='INSERT' THEN
                PERFORM revoke_page_trace_pins(ARRAY[NEW.version_id]);
            ELSIF TG_OP='DELETE' THEN
                PERFORM revoke_page_trace_pins(ARRAY[OLD.version_id]);
            ELSIF (OLD.version_id, OLD.text) IS DISTINCT FROM (NEW.version_id, NEW.text) THEN
                PERFORM revoke_page_trace_pins(ARRAY[OLD.version_id, NEW.version_id]);
            END IF;
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER revoke_retained_source_text_pins
        AFTER INSERT OR DELETE OR UPDATE OF version_id,text ON version_source_texts
        FOR EACH ROW EXECUTE FUNCTION revoke_changed_source_text_pins()
    """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '2s'")
    for event in ("insert", "delete", "update"):
        op.execute(f"DROP TRIGGER revoke_page_trace_pins_{event} ON page_reads")
    op.execute("DROP TRIGGER revoke_retained_source_text_pins ON version_source_texts")
    op.execute("DROP FUNCTION revoke_changed_source_text_pins()")
    op.execute("DROP TRIGGER revoke_applied_approval_pins ON repair_proposals")
    op.execute("DROP FUNCTION revoke_changed_approval_pins()")
    op.execute("DROP TRIGGER revoke_version_evidence_pins ON versions")
    op.execute("DROP FUNCTION revoke_changed_version_pins()")
    op.execute("DROP FUNCTION revoke_changed_page_trace_pins()")
    op.execute("DROP FUNCTION revoke_page_trace_pins(uuid[])")
    op.execute("DROP FUNCTION register_page_trace_pin(uuid, uuid)")
    op.execute("DROP FUNCTION advance_page_trace_pin_fences(uuid[])")
    op.execute("DROP TABLE page_trace_pin_fences")
    op.execute("DROP TABLE page_trace_pins")
