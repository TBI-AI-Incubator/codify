"""Revocable dependencies on the source evidence of one version.

Lock the source version before reading the trace, then register the pin in the
same transaction as the result it protects. A consumer can reference the pin's
id with ON DELETE CASCADE to withdraw that result when its own OCR reads,
retained source text, AKN, source identity, halt or human approval changes.
For a derived edition, take FOR NO KEY UPDATE locks and pin the full lineage
from original to child. For several lineages, order by depth then version UUID.
Direct and inherited source spans are ineligible because they draw on shared pages.
Writers take the same version locks before modifying the evidence rows. Use DELETE
to clear evidence. The database rejects TRUNCATE, including cascaded truncations.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# The migration and supported source writers use the same physical lock order.
# Parameters substituted here are SQL fragments supplied only by these two callers.
_ORDERED_LOCKS = """
    WITH RECURSIVE ancestors AS (
        SELECT id AS owner, id, parent_version_id FROM versions WHERE id=ANY({sources})
        UNION
        SELECT a.owner, p.id, p.parent_version_id
        FROM versions p JOIN ancestors a ON p.id=a.parent_version_id
    ), depths AS (
        SELECT owner, count(*) AS depth FROM ancestors GROUP BY owner
    )
    SELECT v.id FROM versions v JOIN depths d ON v.id=d.owner
    ORDER BY d.depth, v.id FOR {mode} OF v
"""


async def lock_source_versions(
    session: AsyncSession, sources: Collection[UUID], *, exclude_dependents: bool = False
) -> None:
    """Lock version owners before changing their evidence or deleting a document."""
    if not sources:
        return
    mode = "UPDATE" if exclude_dependents else "NO KEY UPDATE"
    if len(sources) == 1:
        await session.execute(
            text(
                "SELECT id FROM versions WHERE id=:id FOR UPDATE"
                if exclude_dependents
                else "SELECT id FROM versions WHERE id=:id FOR NO KEY UPDATE"
            ),
            {"id": next(iter(sources))},
        )
    else:
        await session.execute(
            text(_ORDERED_LOCKS.format(sources="CAST(:ids AS uuid[])", mode=mode)),
            {"ids": list(sources)},
        )


def ensure_page_trace_pin_table(execute: Callable[[str], object]) -> None:
    """Create the relation for migrations that install consumer foreign keys first.

    Only the Core migration enables registration and trace invalidation. Remove
    consumer foreign keys before downgrading that migration.
    """
    execute("""
        CREATE TABLE IF NOT EXISTS page_trace_pins (
            id uuid PRIMARY KEY,
            source_version_id uuid NOT NULL REFERENCES versions(id) ON DELETE CASCADE
        )
    """)
    execute("""
        CREATE INDEX IF NOT EXISTS page_trace_pins_source_idx
        ON page_trace_pins(source_version_id)
    """)


async def register_page_trace_pin(
    session: AsyncSession, *, source_version_id: UUID, pin_id: UUID
) -> None:
    """Register a consumer's opaque pin. The caller owns the transaction.

    Repeating the same binding is safe. A fresh registration after revocation
    requires a fresh reading under the source lock. Registration is unavailable
    until Core has installed the trace-change triggers.
    """
    if not await session.scalar(
        text("SELECT register_page_trace_pin(:source, :pin)"),
        {"source": source_version_id, "pin": pin_id},
    ):
        raise ValueError(
            "A complete non-span version and an unclaimed or identically bound pin are required"
        )
