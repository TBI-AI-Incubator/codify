"""Index the configured primary classes for keyword retrieval."""

from alembic import op
from sqlalchemy import text

from codify.migrations.primary_classes import sync_primary_classes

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
        CREATE OR REPLACE FUNCTION reclassify_primary_jurisdiction() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            UPDATE provisions p SET is_primary = (l.doctype = ANY(NEW.primary_doctypes))
            FROM laws l JOIN versions v ON v.law_id = l.id
            WHERE l.jurisdiction_id = NEW.id AND p.version_id = v.id
            AND (l.doctype = ANY(OLD.primary_doctypes)) <> (l.doctype = ANY(NEW.primary_doctypes))
            AND p.is_primary <> (l.doctype = ANY(NEW.primary_doctypes));
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE OR REPLACE TRIGGER reclassify_primary_jurisdiction
        AFTER UPDATE OF primary_doctypes ON jurisdictions FOR EACH ROW
        WHEN (OLD.primary_doctypes IS DISTINCT FROM NEW.primary_doctypes)
        EXECUTE FUNCTION reclassify_primary_jurisdiction()
    """)
    with op.get_context().autocommit_block():
        sync_primary_classes(op.get_bind())
        valid = (
            op.get_bind()
            .execute(
                text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"),
                {"name": _INDEX},
            )
            .scalar_one_or_none()
        )
        if valid is False:
            op.execute(f"DROP INDEX CONCURRENTLY {_INDEX}")
        op.execute(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX} ON provisions "
            "USING bm25 (search_tokens) WITH (text_config='simple', k1=1.6, b=0.5) "
            "WHERE is_primary"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}")
    for trigger, table in [
        ("reclassify_primary_jurisdiction", "jurisdictions"),
        ("reclassify_primary_law", "laws"),
        ("classify_primary_provision", "provisions"),
    ]:
        op.execute(f"DROP TRIGGER {trigger} ON {table}")
        op.execute(f"DROP FUNCTION {trigger}()")
    op.execute("ALTER TABLE provisions DROP COLUMN is_primary")
    op.execute("ALTER TABLE jurisdictions DROP COLUMN primary_doctypes")
