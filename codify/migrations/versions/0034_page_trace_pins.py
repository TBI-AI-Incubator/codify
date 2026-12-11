"""Revoke pins when source text, provenance, human approval or OCR evidence changes."""

from alembic import op

from codify.storage.page_trace_pins import _ORDERED_LOCKS, ensure_page_trace_pin_table

revision = "0034_page_trace_pins"
down_revision = "0033_effect_history"
branch_labels = None
depends_on = None

_TRACE_TABLES = (
    "versions",
    "page_reads",
    "version_source_texts",
    "repair_proposals",
    "page_trace_pins",
    "page_trace_pin_fences",
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '2s'")
    ensure_page_trace_pin_table(op.execute)
    op.execute("""
        CREATE TABLE page_trace_pin_fences (
            source_version_id uuid PRIMARY KEY REFERENCES versions(id) ON DELETE CASCADE,
            revision bigint NOT NULL DEFAULT 1
        )
    """)
    # TRUNCATE skips DELETE triggers and does not advance the revision seen by
    # a reader about to register its first pin. A current pin count cannot guard it.
    op.execute("""
        CREATE FUNCTION reject_source_trace_truncate() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Cannot truncate % with source trace protection enabled', TG_TABLE_NAME
                USING ERRCODE='55000', HINT='Use DELETE on source evidence to revoke its pins.';
        END $$
    """)
    for table in _TRACE_TABLES:
        op.execute(f"""
            CREATE TRIGGER protect_source_trace BEFORE TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION reject_source_trace_truncate()
        """)
    ordered_locks = _ORDERED_LOCKS.format(sources="sources", mode="NO KEY UPDATE")
    op.execute(f"""
        CREATE FUNCTION advance_page_trace_pin_fences(sources uuid[]) RETURNS boolean
        LANGUAGE plpgsql AS $$
        BEGIN
            -- Most writes change one trace. For a transfer, lock originals before
            -- descendants, as a lineage reader does, then order peers by UUID.
            IF cardinality(sources)=1 THEN
                PERFORM 1 FROM versions WHERE id=sources[1] FOR NO KEY UPDATE;
            ELSE
                PERFORM 1 FROM ({ordered_locks}) locked_versions;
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
    _install_evidence_triggers(
        "page_reads",
        "id",
        (
            "version_id",
            "page_number",
            "engine",
            "model",
            "dpi",
            "text",
            "rival_text",
            "divergence",
            "layout",
            "metrics",
        ),
    )
    _install_evidence_triggers("version_source_texts", "version_id", ("version_id", "text"))
    # An older applied human decision still identifies a contributor after a
    # later approval has replaced the version's most recent reviewer stamp.
    _install_evidence_triggers(
        "repair_proposals",
        "id",
        ("version_id", "decided_at", "decided_by"),
        eligible="status='applied' AND (decided_by IS NOT NULL OR decided_at IS NOT NULL)",
    )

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


def _install_evidence_triggers(
    table: str, key: str, fields: tuple[str, ...], *, eligible: str = "true"
) -> None:
    """Collect every changed owner before taking locks, including on bulk updates."""
    old = ", ".join(f"o.{field}" for field in fields)
    new = ", ".join(f"n.{field}" for field in fields)
    op.execute(f"""
        CREATE FUNCTION revoke_{table}_pins() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE sources uuid[];
        BEGIN
            IF TG_OP='INSERT' THEN
                SELECT array_agg(DISTINCT version_id) INTO sources FROM new_rows
                WHERE version_id IS NOT NULL AND {eligible};
            ELSIF TG_OP='DELETE' THEN
                SELECT array_agg(DISTINCT version_id) INTO sources FROM old_rows
                WHERE version_id IS NOT NULL AND {eligible};
            ELSE
                SELECT array_agg(DISTINCT source_id) INTO sources
                FROM (SELECT * FROM old_rows WHERE {eligible}) o
                FULL JOIN (SELECT * FROM new_rows WHERE {eligible}) n USING ({key})
                CROSS JOIN LATERAL (VALUES (o.version_id), (n.version_id)) owners(source_id)
                WHERE source_id IS NOT NULL AND ({old}) IS DISTINCT FROM ({new});
            END IF;
            IF sources IS NOT NULL THEN
                PERFORM revoke_page_trace_pins(sources);
            END IF;
            RETURN NULL;
        END $$
    """)
    for event, transition in (
        ("INSERT", "NEW TABLE AS new_rows"),
        ("DELETE", "OLD TABLE AS old_rows"),
        ("UPDATE", "OLD TABLE AS old_rows NEW TABLE AS new_rows"),
    ):
        op.execute(f"""
            CREATE TRIGGER revoke_{table}_pins_{event.lower()} AFTER {event} ON {table}
            REFERENCING {transition} FOR EACH STATEMENT EXECUTE FUNCTION revoke_{table}_pins()
        """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '2s'")
    for table in _TRACE_TABLES:
        op.execute(f"DROP TRIGGER protect_source_trace ON {table}")
    op.execute("DROP FUNCTION reject_source_trace_truncate()")
    for table in ("repair_proposals", "version_source_texts", "page_reads"):
        for event in ("insert", "delete", "update"):
            op.execute(f"DROP TRIGGER revoke_{table}_pins_{event} ON {table}")
        op.execute(f"DROP FUNCTION revoke_{table}_pins()")
    op.execute("DROP TRIGGER revoke_version_evidence_pins ON versions")
    op.execute("DROP FUNCTION revoke_changed_version_pins()")
    op.execute("DROP FUNCTION revoke_page_trace_pins(uuid[])")
    op.execute("DROP FUNCTION register_page_trace_pin(uuid, uuid)")
    op.execute("DROP FUNCTION advance_page_trace_pin_fences(uuid[])")
    op.execute("DROP TABLE page_trace_pin_fences")
    op.execute("DROP TABLE page_trace_pins")
