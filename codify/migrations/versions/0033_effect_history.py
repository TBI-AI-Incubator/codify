"""Retain a publisher's work, target, timing and extent for an effect."""

from alembic import op

revision = "0033_effect_history"
down_revision = "0032_primary_keyword_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.execute("""
        ALTER TABLE amendment_effects
        ADD COLUMN IF NOT EXISTS work_uri text,
        ADD COLUMN IF NOT EXISTS extent jsonb,
        ADD COLUMN IF NOT EXISTS prospective boolean,
        ADD COLUMN IF NOT EXISTS raw_type text,
        ADD COLUMN IF NOT EXISTS publisher_dates jsonb,
        ADD COLUMN IF NOT EXISTS affected_target jsonb
    """)
    with op.get_context().autocommit_block():
        valid = (
            op.get_bind()
            .exec_driver_sql(
                "SELECT indisvalid FROM pg_index "
                "WHERE indexrelid = to_regclass('effect_work_publisher_idx')"
            )
            .scalar()
        )
        if valid is False:
            op.execute("DROP INDEX CONCURRENTLY effect_work_publisher_idx")
        op.execute("""
            CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS effect_work_publisher_idx
            ON amendment_effects (work_uri, publisher_effect_id) WHERE work_uri IS NOT NULL
        """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.execute("""
        ALTER TABLE amendment_effects
        DROP COLUMN affected_target, DROP COLUMN publisher_dates, DROP COLUMN raw_type,
        DROP COLUMN prospective, DROP COLUMN extent, DROP COLUMN work_uri
    """)
