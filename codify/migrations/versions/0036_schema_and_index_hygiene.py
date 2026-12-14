"""Drop dead text_search column and low-value indexes; add composite and FK indexes.

Dropped column:
- `provisions.text_search`: unread generated tsvector (~11.7 GB on the demo corpus)
  whose GIN index was removed in `0027_query_index_hygiene`. `DROP COLUMN` marks
  the column dropped without rewriting the table; existing heap/TOAST space is
  reclaimed as rows are rewritten or via compaction (`pg_repack` / `VACUUM FULL`).
  Downgrade restores the stored generated column, which rewrites `provisions`
  under `ACCESS EXCLUSIVE` (offline-only on a large corpus).

Replaced with tighter composites (built before dropping the old index):
- `provisions_akn_wid_idx (akn_wid)` -> `provisions_version_wid_idx (version_id, akn_wid)`
- `versions_law_id_idx (law_id)`
  -> `versions_law_date_ingested_idx (law_id, expression_date DESC, ingested_at DESC, id ASC)`
- `lens_runs_version_lens_started_idx (version_id, lens_name, started_at DESC)`
  -> `lens_runs_version_lens_started_id_idx (version_id, lens_name, started_at DESC, id DESC)`

Added:
- `sections_version_wid_idx`: matches `(version_id, akn_wid)` lookups in reference resolution.
- `amendment_effects_target_frbr_pattern_idx`: `text_pattern_ops` for prefix `LIKE` under UTF-8.
- `lens_runs_lens_started_id_idx`: serves global `lens_name` rollups (`started_at DESC, id DESC`).
- `run_artifacts_run_kind_created_idx`: serves `get_latest_artifact_by_kind`.
- `structural_findings_law_id_idx` and `feedback_version_id_idx`: `ON DELETE CASCADE` FK indexes.

Dropped unused / redundant / low-cardinality indexes:
- `provision_embeddings_model_id_idx` (partitioned; unread after #90)
- `cross_references_edge_class_idx`, `amendment_effects_target_wid_idx`,
  `amendment_effects_version_id_idx` (prefix of `ix_amendment_effects_version_in_force`),
  `amendment_effects_akn_category_idx`, `versions_repaired_at_idx`,
  `ix_versions_translation_quality_grade`, `ix_versions_structural_quality_grade`,
  `versions_acquis_chapter_idx`, `feedback_assessment_idx`.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0036_schema_and_index_hygiene"
down_revision: str | Sequence[str] | None = "0035_corpus_ownership"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ADDED: dict[str, str] = {
    "provisions_version_wid_idx": "provisions (version_id, akn_wid) WHERE akn_wid IS NOT NULL",
    "sections_version_wid_idx": "sections (version_id, akn_wid) WHERE akn_wid IS NOT NULL",
    "amendment_effects_target_frbr_pattern_idx": (
        "amendment_effects (target_frbr_uri text_pattern_ops)"
    ),
    "versions_law_date_ingested_idx": (
        "versions (law_id, expression_date DESC, ingested_at DESC, id ASC)"
    ),
    "lens_runs_version_lens_started_id_idx": (
        "lens_runs (version_id, lens_name, started_at DESC, id DESC)"
    ),
    "lens_runs_lens_started_id_idx": "lens_runs (lens_name, started_at DESC, id DESC)",
    "run_artifacts_run_kind_created_idx": "run_artifacts (run_id, kind, created_at DESC)",
    "structural_findings_law_id_idx": "structural_findings (law_id)",
    "feedback_version_id_idx": "feedback (version_id)",
}

# Restored by downgrade in the baseline's exact definitions.
_DROPPED_NON_PARTITIONED: dict[str, str] = {
    "provisions_akn_wid_idx": "provisions (akn_wid)",
    "versions_law_id_idx": "versions (law_id)",
    "lens_runs_version_lens_started_idx": "lens_runs (version_id, lens_name, started_at DESC)",
    "cross_references_edge_class_idx": "cross_references (edge_class)",
    "amendment_effects_target_wid_idx": (
        "amendment_effects (target_akn_wid) WHERE (target_akn_wid IS NOT NULL)"
    ),
    "amendment_effects_version_id_idx": "amendment_effects (version_id)",
    "amendment_effects_akn_category_idx": "amendment_effects (akn_category)",
    "versions_repaired_at_idx": "versions (repaired_at) WHERE (repaired_at IS NOT NULL)",
    "ix_versions_translation_quality_grade": "versions (translation_quality_grade)",
    "ix_versions_structural_quality_grade": "versions (structural_quality_grade)",
    "versions_acquis_chapter_idx": "versions (acquis_chapter) WHERE (acquis_chapter IS NOT NULL)",
    "feedback_assessment_idx": (
        "feedback (assessment_id, created_at DESC) WHERE (assessment_id IS NOT NULL)"
    ),
}

_DROPPED_PARTITIONED = "provision_embeddings_model_id_idx"


def _index_valid(name: str) -> bool | None:
    row = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT i.indisvalid FROM pg_index i WHERE i.indexrelid = to_regclass(:n)"
            ),
            {"n": name},
        )
        .one_or_none()
    )
    return None if row is None else bool(row[0])


def _build(name: str, definition: str) -> None:
    if _index_valid(name) is False:
        op.execute(f"DROP INDEX CONCURRENTLY {name}")
    op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {definition}")


def _run_concurrent(
    to_build: dict[str, str],
    to_drop: dict[str, str],
) -> None:
    # `env.py` sets a 30 s session lock_timeout, which aborts CONCURRENTLY waits
    # behind live queries and leaves INVALID indexes. CONCURRENTLY only holds
    # SHARE UPDATE EXCLUSIVE, so normal reads and writes do not queue.
    with op.get_context().autocommit_block():
        prev_timeout = op.get_bind().execute(sa.text("SHOW lock_timeout")).scalar_one()
        op.execute("SET lock_timeout = '0'")
        try:
            for name, definition in to_build.items():
                _build(name, definition)
            for name in to_drop:
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        finally:
            op.get_bind().execute(
                sa.text("SELECT set_config('lock_timeout', :t, false)"),
                {"t": prev_timeout},
            )


def upgrade() -> None:
    # Partitioned indexes cannot be dropped CONCURRENTLY in PostgreSQL. Run
    # this in its own transaction before the autocommit block so `provisions`
    # and `provision_embeddings` are never ACCESS EXCLUSIVE locked together
    # (dense search locks `provision_embeddings` then `provisions`).
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(f"DROP INDEX IF EXISTS {_DROPPED_PARTITIONED}")
    _run_concurrent(_ADDED, _DROPPED_NON_PARTITIONED)
    # Run the irreversible column drop last in its own transaction after every
    # CONCURRENTLY step succeeds.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE provisions DROP COLUMN IF EXISTS text_search")


def downgrade() -> None:
    # Split the two non-concurrent table locks across separate transactions,
    # mirroring upgrade(). Note: adding the stored generated column rewrites
    # `provisions` under ACCESS EXCLUSIVE (offline-only on a large corpus).
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        f"CREATE INDEX IF NOT EXISTS {_DROPPED_PARTITIONED} ON provision_embeddings (model_id)"
    )
    _run_concurrent(_DROPPED_NON_PARTITIONED, _ADDED)
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE provisions ADD COLUMN IF NOT EXISTS text_search tsvector "
        "GENERATED ALWAYS AS (to_tsvector('simple'::regconfig, text)) STORED"
    )
