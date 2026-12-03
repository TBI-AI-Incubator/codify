"""Track primary class membership and keyword index preparation."""

from alembic import op

revision = "0032_primary_keyword_index"
down_revision = "0031_history_tables"
branch_labels = None
depends_on = None

_INDEX = "provisions_primary_bm25_idx"


def upgrade() -> None:
    op.execute(
        "ALTER TABLE jurisdictions ADD COLUMN IF NOT EXISTS primary_doctypes "
        "text[] NOT NULL DEFAULT '{}'"
    )
    op.execute(
        "ALTER TABLE jurisdictions ADD COLUMN IF NOT EXISTS primary_index_ready "
        "boolean NOT NULL DEFAULT false"
    )
    op.execute(
        "ALTER TABLE jurisdictions ADD COLUMN IF NOT EXISTS primary_index_after_law uuid"
    )
    op.execute(
        "ALTER TABLE provisions ADD COLUMN IF NOT EXISTS is_primary boolean NOT NULL DEFAULT false"
    )
    op.execute("""
        CREATE OR REPLACE FUNCTION classify_primary_provision() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            SELECT l.doctype = ANY(j.primary_doctypes) INTO STRICT NEW.is_primary
            FROM versions v JOIN laws l ON l.id = v.law_id
            JOIN jurisdictions j ON j.id = l.jurisdiction_id
            WHERE v.id = NEW.version_id FOR KEY SHARE OF l FOR SHARE OF j;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE OR REPLACE TRIGGER classify_primary_provision
        BEFORE INSERT OR UPDATE OF version_id ON provisions
        FOR EACH ROW EXECUTE FUNCTION classify_primary_provision()
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION reclassify_primary_law() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE member boolean;
        BEGIN
            PERFORM id FROM laws WHERE id = NEW.id FOR UPDATE;
            SELECT NEW.doctype = ANY(primary_doctypes) INTO STRICT member
            FROM jurisdictions WHERE id = NEW.jurisdiction_id FOR SHARE;
            UPDATE provisions p SET is_primary = member
            FROM versions v WHERE v.law_id = NEW.id AND p.version_id = v.id
            AND p.is_primary <> member;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE OR REPLACE TRIGGER reclassify_primary_law
        AFTER UPDATE OF doctype, jurisdiction_id ON laws
        FOR EACH ROW WHEN ((OLD.doctype, OLD.jurisdiction_id)
                         IS DISTINCT FROM (NEW.doctype, NEW.jurisdiction_id))
        EXECUTE FUNCTION reclassify_primary_law()
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION invalidate_primary_index() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            NEW.primary_index_ready := false;
            NEW.primary_index_after_law := NULL;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE OR REPLACE TRIGGER invalidate_primary_index
        BEFORE UPDATE OF primary_doctypes ON jurisdictions FOR EACH ROW
        WHEN (OLD.primary_doctypes IS DISTINCT FROM NEW.primary_doctypes)
        EXECUTE FUNCTION invalidate_primary_index()
    """)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}")
    for trigger, table in [
        ("invalidate_primary_index", "jurisdictions"),
        ("reclassify_primary_law", "laws"),
        ("classify_primary_provision", "provisions"),
    ]:
        op.execute(f"DROP TRIGGER {trigger} ON {table}")
        op.execute(f"DROP FUNCTION {trigger}()")
    op.execute("ALTER TABLE provisions DROP COLUMN is_primary")
    op.execute(
        "ALTER TABLE jurisdictions DROP COLUMN primary_index_after_law, "
        "DROP COLUMN primary_index_ready, DROP COLUMN primary_doctypes"
    )
