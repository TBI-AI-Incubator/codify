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
        ADD COLUMN work_uri text,
        ADD COLUMN extent jsonb,
        ADD COLUMN prospective boolean,
        ADD COLUMN raw_type text,
        ADD COLUMN publisher_dates jsonb,
        ADD COLUMN affected_target jsonb
    """)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.execute("""
        ALTER TABLE amendment_effects
        DROP COLUMN affected_target, DROP COLUMN publisher_dates, DROP COLUMN raw_type,
        DROP COLUMN prospective, DROP COLUMN extent, DROP COLUMN work_uri
    """)
