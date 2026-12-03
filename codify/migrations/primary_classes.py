"""Synchronise the keyword index classification when deploying jurisdiction configuration."""

from sqlalchemy import Connection, text

from codify.jurisdictions import configured_primary_doctypes


def sync_primary_classes(connection: Connection) -> None:
    rows = connection.execute(text("SELECT id, code, primary_doctypes FROM jurisdictions")).all()
    for jid, code, stored in rows:
        configured = configured_primary_doctypes(code)
        if configured is not None and configured != stored:
            connection.execute(
                text("UPDATE jurisdictions SET primary_doctypes = :types WHERE id = :jid"),
                {"types": configured, "jid": jid},
            )
