"""Version lookups + lineage + amendment-from-suggestion."""

from __future__ import annotations

import copy
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from types import EllipsisType
from typing import Any

from lxml import etree
from pgvector.sqlalchemy import HALFVEC
from sqlalchemy import ARRAY, RowMapping, TextClause, bindparam, func, select, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from codify.akn._schema import AKN_NS, document_element
from codify.akn.elements import ElementBase
from codify.frbr import expression_uri_version, wording_date
from codify.storage.corpora import DEFAULT_CORPUS_ID
from codify.storage.models import Jurisdiction, Law, Version
from codify.storage.page_trace_pins import lock_source_versions
from codify.storage.schema_gate import gate_akn


# Recovery replaces a whole lineage, and the target is its source expression, so
# parentage leads: a translation or amendment takes today's date while the source
# keeps the legal one. The selector and the write compare share this one ordering,
# or they resolve to different rows and the write stores nothing.
def recovery_order_sql(prefix: str = "", *, id_column: str = "id") -> str:
    """The ordering, for a caller that must qualify or rename its columns. Restating
    the terms instead is what let the selector and the write resolve to different
    rows, so every site builds them here."""
    q = f"{prefix}." if prefix else ""
    return (
        f"({q}parent_version_id IS NULL) DESC, {q}expression_date DESC, "
        f"{q}ingested_at DESC, {q}{id_column} DESC"
    )


RECOVERY_ORDER_SQL = recovery_order_sql()

# Only leaf kinds carry literal `.text` an amendment is allowed to patch.
_LEAF_KINDS = frozenset({"article", "paragraph", "subparagraph", "point"})


async def get_version(
    session: AsyncSession,
    version_id: uuid.UUID,
    *,
    corpus_id: uuid.UUID = DEFAULT_CORPUS_ID,
    with_akn: bool = True,
) -> Version | None:
    """`with_akn=False` leaves the document body unloaded for a metadata read."""
    stmt = select(Version).options(*([] if with_akn else [defer(Version.akn_xml)]))
    result = await session.execute(
        stmt.where(Version.corpus_id == corpus_id, Version.id == version_id)
    )
    return result.scalar_one_or_none()


async def get_version_by_expression(
    session: AsyncSession,
    expression_uri: str,
    *,
    corpus_id: uuid.UUID = DEFAULT_CORPUS_ID,
) -> Version | None:
    rows = await session.execute(
        select(Version).where(
            Version.corpus_id == corpus_id, Version.expression_uri == expression_uri
        )
    )
    return rows.scalar_one_or_none()


async def get_version_akn_length(
    session: AsyncSession,
    version_id: uuid.UUID,
    *,
    corpus_id: uuid.UUID = DEFAULT_CORPUS_ID,
) -> int | None:
    """The body's length in characters, measured in the database; None for no such version."""
    result = await session.execute(
        select(func.length(Version.akn_xml)).where(
            Version.corpus_id == corpus_id, Version.id == version_id
        )
    )
    length = result.scalar_one_or_none()
    return None if length is None else int(length)


async def count_versions_for_law(session: AsyncSession, law_id: uuid.UUID) -> int:
    return int(
        (
            await session.execute(select(func.count(Version.id)).where(Version.law_id == law_id))
        ).scalar_one()
    )


def _base_language_sql(law: str) -> str:
    return f"""(SELECT b.language FROM versions b WHERE b.law_id = {law}
        ORDER BY (b.parent_version_id IS NOT NULL), b.ingested_at, b.id LIMIT 1)"""  # noqa: S608


def _version_candidates_sql(law: str, language: bool, provision_filter: str, named: bool) -> str:
    eligible = f"c.language = {_base_language_sql(law)}"
    if language:
        eligible = f"({eligible} OR c.language = :language)"
    if provision_filter:
        eligible += (
            " AND EXISTS (SELECT FROM provisions p WHERE p.version_id = c.id "
            f"AND {provision_filter})"
        )
    if named:
        has_content = (
            "EXISTS (SELECT FROM sections s WHERE s.version_id = c.id) OR "
            "EXISTS (SELECT FROM provisions p WHERE p.version_id = c.id)"
        )
        eligible = f"(({eligible}) OR (c.id = :named_id AND ({has_content})))"
    return eligible


def current_version_sql(
    law: str,
    *,
    allow_future: bool,
    as_at: str = "CURRENT_DATE",
    language: bool = False,
    provision_filter: str = "",
    earliest_future: bool = False,
    named: bool = False,
) -> str:
    """Select the version in force for a law. Arguments are trusted SQL fragments."""
    eligible = _version_candidates_sql(law, language, provision_filter, named)
    preference = "(c.language = :language) DESC," if language else ""
    future = (
        f"CASE WHEN c.expression_date > {as_at} THEN c.expression_date END,"
        if earliest_future
        else ""
    )
    cutoff = "" if allow_future else f"AND c.expression_date <= {as_at}"
    return f"""(SELECT c.id FROM versions c
        WHERE c.law_id = {law} AND {eligible} {cutoff}
        ORDER BY (c.expression_date <= {as_at}) DESC,
                 {future} {preference}
                 CASE WHEN c.expression_date <= {as_at} THEN c.expression_date END DESC,
                 c.expression_date, c.ingested_at DESC, c.expression_uri DESC, c.id DESC
        LIMIT 1)"""  # noqa: S608


def _flag_answers_today(alias: str) -> str:
    """A dated flag suffices unless another expression could change the language or ordering."""
    # `versions_current_law_idx` guarantees at most one `is_current` row per law,
    # so `{alias}` is that flag row; compare siblings directly against it.
    return f"""{alias}.is_current AND {alias}.expression_date <= CURRENT_DATE
        AND NOT EXISTS (SELECT FROM versions sibling
            WHERE sibling.law_id = {alias}.law_id AND NOT sibling.is_current
              AND (sibling.language <> {alias}.language OR sibling.parent_version_id IS NOT NULL
                OR (sibling.expression_date = {alias}.expression_date
                    AND sibling.ingested_at = {alias}.ingested_at)))"""  # noqa: S608


async def latest_version_for_law(
    session: AsyncSession, law_id: uuid.UUID, language: str | None = None
) -> Version | None:
    """Current version in the requested language, falling back to the base language."""
    winner = current_version_sql(":law", allow_future=True, language=bool(language))
    stmt = select(Version).where(Version.id == text(winner))
    params = {"law": law_id, **({"language": language} if language else {})}
    return (await session.execute(stmt, params)).scalar_one_or_none()


_VERSION_LINEAGE_DEPTH = 100


async def version_id_as_at(
    session: AsyncSession,
    law_id: uuid.UUID,
    as_at: date,
    language: str | None = None,
    *,
    corpus_id: uuid.UUID = DEFAULT_CORPUS_ID,
    strict: bool = False,
    allow_future: bool = False,
    require_provisions: bool = False,
    named_id: uuid.UUID | None = None,
) -> uuid.UUID | None:
    """Return the selected expression ID using version metadata alone."""
    provision_filter = "TRUE" if require_provisions else ""
    params: dict[str, Any] = {"law_id": law_id, "corpus_id": corpus_id}
    if language:
        params["language"] = language
    if named_id is not None:
        params["named_id"] = named_id
    if strict:
        eligible = _version_candidates_sql(
            ":law_id", bool(language), provision_filter, named_id is not None
        )
        candidates = await session.execute(
            text(
                f"""SELECT c.id, c.language, c.expression_uri, c.expression_date FROM versions c
                    WHERE c.corpus_id = :corpus_id AND c.law_id = :law_id AND {eligible}
                    ORDER BY c.ingested_at DESC, c.expression_uri DESC, c.id DESC"""  # noqa: S608
            ),
            params,
        )
        best_past: tuple[bool, date, datetime] | None = None
        best_future: tuple[date, datetime] | None = None
        winner_id: uuid.UUID | None = None
        for row in candidates:
            day = wording_date(row.expression_uri, row.expression_date)
            if day > as_at and (not allow_future or best_past is not None):
                continue
            value = expression_uri_version(row.expression_uri)
            instant = (
                datetime.fromisoformat(value)
                if value and "T" in value
                else datetime.combine(day, datetime.min.time(), tzinfo=UTC)
            )
            if day <= as_at:
                past = (row.language == language, day, instant)
                if best_past is None or past > best_past:
                    best_past, winner_id = past, row.id
            else:
                future = (day, instant)
                if best_future is None or future < best_future:
                    best_future, winner_id = future, row.id
        return winner_id

    winner = current_version_sql(
        "(SELECT id FROM laws WHERE id = :law_id AND corpus_id = :corpus_id)",
        allow_future=allow_future,
        as_at=":as_at",
        language=bool(language),
        earliest_future=allow_future,
        provision_filter=provision_filter,
        named=named_id is not None,
    )
    stmt = select(Version.id).where(Version.id == text(winner))
    params["as_at"] = as_at
    return (await session.execute(stmt, params)).scalar_one_or_none()


async def version_as_at(
    session: AsyncSession,
    law_id: uuid.UUID,
    as_at: date,
    language: str | None = None,
    *,
    corpus_id: uuid.UUID = DEFAULT_CORPUS_ID,
    strict: bool = False,
    allow_future: bool = False,
    require_provisions: bool = False,
    named_id: uuid.UUID | None = None,
) -> Version | None:
    """Resolve a stored expression by column date or, in strict mode, URI wording date."""
    winner_id = await version_id_as_at(
        session,
        law_id,
        as_at,
        language,
        strict=strict,
        corpus_id=corpus_id,
        allow_future=allow_future,
        require_provisions=require_provisions,
        named_id=named_id,
    )
    return (
        await get_version(session, winner_id, corpus_id=corpus_id)
        if winner_id is not None
        else None
    )


async def version_state_as_at(
    session: AsyncSession,
    law_id: uuid.UUID,
    as_at: date,
    language: str | None = None,
    *,
    corpus_id: uuid.UUID = DEFAULT_CORPUS_ID,
    exact_language: bool = False,
    publisher_text_only: bool = True,
) -> RowMapping | Version | None:
    """Read the publisher window, or use stored versions when the law has no dated history."""
    if exact_language and not language:
        raise ValueError("exact_language requires a language")
    result = await session.execute(
        text(
            f"""
            WITH spans AS NOT MATERIALIZED (
                SELECT d.* FROM dated_expressions d
                JOIN history_works w ON w.id = d.work_id JOIN laws l ON l.id = w.law_id
                WHERE l.id = :law_id AND l.corpus_id = :corpus_id
            ), base AS (
                SELECT {_base_language_sql(":law_id")} AS language
            ), texts AS NOT MATERIALIZED (
                SELECT spans.* FROM spans CROSS JOIN base
                WHERE variant = ''
                AND (NOT :publisher_text_only OR
                     (derivation = 'publisher_text' AND akn_xml IS NOT NULL))
                AND (spans.language = :language OR (NOT :exact_language
                    AND (base.language IS NULL OR spans.language = base.language)))
            )
            SELECT chosen.*, (SELECT max(valid_to) FROM texts
                    WHERE akn_xml IS NOT NULL AND valid_to <= :on_date) AS previous_valid_to,
                (SELECT min(valid_from) FROM texts
                    WHERE akn_xml IS NOT NULL AND valid_from > :on_date) AS next_valid_from
            FROM (SELECT 1 WHERE EXISTS (SELECT FROM spans)) present
            LEFT JOIN LATERAL (
                SELECT texts.*
                FROM texts WHERE valid_from <= :on_date
                    AND (valid_to IS NULL OR valid_to > :on_date)
                ORDER BY (language = :language) DESC, language, valid_from DESC, work_id LIMIT 1
            ) chosen ON true
            """  # noqa: S608
        ),
        {
            "law_id": law_id,
            "corpus_id": corpus_id,
            "language": language,
            "on_date": as_at,
            "publisher_text_only": publisher_text_only,
            "exact_language": exact_language,
        },
    )
    dated = result.mappings().one_or_none()
    if dated is not None:
        return dated
    stored = await version_as_at(session, law_id, as_at, language, corpus_id=corpus_id)
    return None if exact_language and stored and stored.language != language else stored


async def version_lineage(session: AsyncSession, version_id: uuid.UUID) -> list[Version]:
    """Ancestor chain, current first. Capped at 100."""
    rows = (
        (
            await session.execute(
                text(
                    f"""
                WITH RECURSIVE lineage(id, parent_version_id, depth) AS (
                    SELECT id, parent_version_id, 0 FROM versions WHERE id = :start
                    UNION ALL
                    SELECT v.id, v.parent_version_id, l.depth + 1
                    FROM versions v JOIN lineage l ON v.id = l.parent_version_id
                    WHERE l.depth < {_VERSION_LINEAGE_DEPTH}
                )
                SELECT v.* FROM versions v JOIN lineage l ON l.id = v.id
                ORDER BY l.depth ASC
                """  # noqa: S608
                ),
                {"start": version_id},
            )
        )
        .mappings()
        .all()
    )
    if len(rows) >= _VERSION_LINEAGE_DEPTH:
        import structlog

        structlog.get_logger().warning(
            "version_lineage_truncated",
            version_id=str(version_id),
            cap=_VERSION_LINEAGE_DEPTH,
        )
    return [Version(**dict(r)) for r in rows]


async def list_versions(
    session: AsyncSession,
    law_id: uuid.UUID,
    *,
    limit: int = 100,
    cursor: uuid.UUID | None = None,
    with_akn: bool = True,
) -> tuple[list[Version], uuid.UUID | None]:
    """Cursor-paginated. Order: expression_date DESC, ingested_at DESC, id ASC.
    `with_akn=False` leaves the document body unloaded for a metadata listing."""
    stmt = (
        select(Version)
        .options(*([] if with_akn else [defer(Version.akn_xml)]))
        .where(Version.law_id == law_id)
        .order_by(
            Version.expression_date.desc(),
            Version.ingested_at.desc(),
            Version.id.asc(),
        )
        .limit(limit + 1)
    )
    if cursor is not None:
        # Scope the cursor lookup to this law: a stale or malicious cursor
        # from a different law shouldn't shift the window.
        cursor_row = (
            await session.execute(
                select(Version.expression_date, Version.ingested_at, Version.id).where(
                    Version.id == cursor, Version.law_id == law_id
                )
            )
        ).first()
        if cursor_row is None:
            # Stale cursor: return empty rather than restart at page 1.
            return [], None
        cur_date, cur_ingested, cur_id = cursor_row
        stmt = stmt.where(
            (Version.expression_date < cur_date)
            | ((Version.expression_date == cur_date) & (Version.ingested_at < cur_ingested))
            | (
                (Version.expression_date == cur_date)
                & (Version.ingested_at == cur_ingested)
                & (Version.id > cur_id)
            )
        )
    rows = list((await session.execute(stmt)).scalars().all())
    page_rows = rows[:limit]
    next_cursor = page_rows[-1].id if len(rows) > limit else None
    return page_rows, next_cursor


def _latest_sql(language: str | None, wheres: str) -> str:
    winner = current_version_sql("l.id", allow_future=False, language=bool(language))
    if language:
        return f"SELECT v.id FROM laws l JOIN versions v ON v.id = {winner} WHERE true {wheres}"  # noqa: S608
    return f"""
        SELECT CASE WHEN {_flag_answers_today("f")} THEN f.id ELSE {winner} END
        FROM laws l LEFT JOIN versions f ON f.law_id = l.id AND f.is_current
        WHERE {_eligible_law("l")} {wheres}
    """  # noqa: S608


_VERSIONS_OF_DOCTYPE_SQL = text(
    """
    SELECT v.id FROM versions v
    JOIN laws l ON l.id = v.law_id
    WHERE v.id = ANY(:version_ids) AND l.doctype = :doctype
    """
).bindparams(bindparam("version_ids", type_=ARRAY(PG_UUID(as_uuid=True))))


async def versions_of_doctype(
    session: AsyncSession, version_ids: list[uuid.UUID], doctype: str
) -> list[uuid.UUID]:
    """Those of `version_ids` whose law is of `doctype`.

    For the scopes that name a version or a law outright, where the doctype
    cannot be pushed into the resolution the way it is for a jurisdiction.
    """
    if not version_ids:
        return []
    result = await session.execute(
        _VERSIONS_OF_DOCTYPE_SQL, {"version_ids": version_ids, "doctype": doctype}
    )
    return [row[0] for row in result.all()]


async def latest_versions_for_jurisdiction(
    session: AsyncSession,
    jurisdiction_code: str,
    language: str | None = None,
    doctype: str | None = None,
) -> list[uuid.UUID]:
    """Latest version_id per law in the jurisdiction, preferring `language` and
    falling back to the original. `doctype` narrows here rather than after
    retrieval: sieving the results instead draws the pool from every doctype, so
    one thinly represented in the top ranks reads as absent from the corpus.
    """
    scope = "AND l.jurisdiction_id = (SELECT id FROM jurisdictions WHERE code = :code)"
    doctype_clause = "AND l.doctype = :doctype" if doctype else ""
    result = await session.execute(
        text(
            _latest_sql(
                language,
                f"{scope} {doctype_clause}",
            )
        ),
        {
            "code": jurisdiction_code,
            **({"language": language} if language else {}),
            **({"doctype": doctype} if doctype else {}),
        },
    )
    return [row[0] for row in result.all()]


@dataclass(frozen=True)
class CurrentScope:
    """Each law's current base-language version, narrowed by the law's own fields.

    `jurisdiction_ids=None` is every jurisdiction; `undated` admits a law
    with no year into a year range.
    """

    jurisdiction_ids: tuple[uuid.UUID, ...] | None = None
    from_year: int | None = None
    to_year: int | None = None
    doctype: str | None = None
    undated: bool = True
    include_drafts: bool = False

    primary_doctypes: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        """False when it names no jurisdiction, so `if not scope` reads as for a list."""
        return self.jurisdiction_ids != ()


VersionScope = Sequence[uuid.UUID] | CurrentScope


async def current_scope(
    session: AsyncSession,
    *,
    jurisdictions: Sequence[str] | None = None,
    from_year: int | None = None,
    to_year: int | None = None,
    doctype: str | None = None,
    undated: bool = True,
    include_drafts: bool = False,
) -> CurrentScope:
    """A `CurrentScope` over jurisdiction codes; a code with no row matches nothing."""
    ids = None
    if jurisdictions is not None:
        rows = await session.execute(
            select(Jurisdiction.id).where(Jurisdiction.code.in_(list(jurisdictions)))
        )
        ids = tuple(rows.scalars())
    return CurrentScope(ids, from_year, to_year, doctype, undated, include_drafts)


ENACTED_LAW_SQL = "{law}.status = 'enacted'"
ENACTED_VERSION_SQL = """{version} NOT IN (
    SELECT dv.id FROM laws dl JOIN versions dv ON dv.law_id = dl.id WHERE dl.status = 'draft'
)"""


def scope_filter(
    scope: VersionScope, version_col: str, *, enacted_ids_only: bool = False
) -> tuple[str, str, dict[str, Any]]:
    """(joins, predicate, params) holding `version_col` to the scope.

    An id list binds as one array (`:version_ids`). `enacted_ids_only` and `CurrentScope` join
    `versions sv` and `laws sl`, so callers must not use those aliases.
    """
    joins = f"JOIN versions sv ON sv.id = {version_col} JOIN laws sl ON sl.id = sv.law_id"
    if not isinstance(scope, CurrentScope):
        pred = f"{version_col} = ANY(:version_ids)"
        if enacted_ids_only:
            return (
                joins,
                f"{pred} AND {ENACTED_LAW_SQL.format(law='sl')}",
                {"version_ids": list(scope)},
            )
        return "", pred, {"version_ids": list(scope)}
    preds, params = _law_filters(scope)
    trusted = f"""SELECT FROM versions f
        WHERE f.law_id = sv.law_id AND {_flag_answers_today("f")}"""  # noqa: S608
    winner = current_version_sql("sv.law_id", allow_future=False)
    # Test the common `sv.is_current` path directly on `sv` so the planner can
    # short-circuit without re-reading `versions f` or evaluating `winner`.
    preds.append(
        f"(({_flag_answers_today('sv')}) OR (NOT EXISTS ({trusted}) AND sv.id = {winner}))"
    )
    return joins, " AND ".join(preds), params


def _law_filters(scope: CurrentScope) -> tuple[list[str], dict[str, Any]]:
    preds = [] if scope.include_drafts else [ENACTED_LAW_SQL.format(law="sl")]
    params: dict[str, Any] = {}
    if scope.jurisdiction_ids is not None:
        preds.append("sl.jurisdiction_id = ANY(:scope_jurisdiction_ids)")
        params["scope_jurisdiction_ids"] = list(scope.jurisdiction_ids)
    undated = " OR sl.year IS NULL" if scope.undated else ""
    if scope.from_year is not None:
        preds.append(f"(sl.year >= :scope_from_year{undated})")
        params["scope_from_year"] = scope.from_year
    if scope.to_year is not None:
        preds.append(f"(sl.year <= :scope_to_year{undated})")
        params["scope_to_year"] = scope.to_year
    if scope.doctype:
        preds.append("sl.doctype = :scope_doctype")
        params["scope_doctype"] = scope.doctype
    if scope.primary_doctypes:
        preds.append("sl.doctype = ANY(CAST(:primary_doctypes AS text[]))")
        params["primary_doctypes"] = list(scope.primary_doctypes)
    return preds, params


def scope_languages_sql(scope: VersionScope) -> tuple[str, dict[str, Any]]:
    if not isinstance(scope, CurrentScope):
        _, pred, params = scope_filter(scope, "v.id")
        return f"SELECT DISTINCT v.language FROM versions v WHERE {pred}", params  # noqa: S608
    predicates, params = _law_filters(scope)
    where = " AND ".join(predicates) or "true"
    # One witness law suffices for each language; translations alone are not witnesses.
    return (
        f"""
        SELECT candidate.language FROM (
            SELECT v.language, array_agg(v.law_id) AS laws
            FROM versions v JOIN laws sl ON sl.id = v.law_id
            WHERE {where} AND v.expression_date <= CURRENT_DATE GROUP BY v.language
        ) candidate
        WHERE EXISTS (
            SELECT FROM unnest(candidate.laws) AS witness(law_id)
            WHERE candidate.language = {_base_language_sql("witness.law_id")}
        )
    """,  # noqa: S608
        params,
    )


def _eligible_law(alias: str) -> str:
    # Only laws with a future expression can have held versions but no eligible base text.
    winner = current_version_sql("future.law_id", allow_future=False)
    return f"""EXISTS (SELECT FROM versions v WHERE v.law_id = {alias}.id)
        AND {alias}.id NOT IN (SELECT future.law_id FROM versions future
            WHERE future.expression_date > CURRENT_DATE AND {winner} IS NULL)"""  # noqa: S608


def held_laws_sql(scope: CurrentScope) -> tuple[str, dict[str, Any]]:
    predicates, params = _law_filters(scope)
    predicates.append(_eligible_law("sl"))
    return f"FROM laws sl WHERE {' AND '.join(predicates)}", params


def scoped_text(sql: str, params: dict[str, Any]) -> TextClause:
    """`text(sql)` with the array and vector parameters `params` carries typed."""
    types = {"query_vec": HALFVEC(768)}
    binds = [
        bindparam(name, type_=types.get(name, ARRAY(PG_UUID(as_uuid=True))))
        for name in params
        if name in types or name.endswith("_ids")
    ]
    return text(sql).bindparams(*binds)


# Coverage reads the stamp `embed_and_stamp` writes, through the primary key.
# Probing `provision_embeddings` instead joined on a column, so no partition was
# pruned and every partition's model index was read.
_COUNT_EMBEDDED_SQL = text(
    """
    SELECT count(*) FROM versions v
    WHERE v.id = ANY(:version_ids) AND v.embedded_at IS NOT NULL
    """
).bindparams(bindparam("version_ids", type_=ARRAY(PG_UUID(as_uuid=True))))


async def count_embedded_versions(
    session: AsyncSession,
    version_ids: VersionScope,
) -> int:
    """How many of these versions have finished embedding, each counted once.
    An array parameter, because a corpus-wide IN list exceeds the bind limit.

    The stamp names no model, so a version embedded only under a model the
    reader no longer queries still counts. A model switch must re-embed.
    """
    if not isinstance(version_ids, CurrentScope):
        if not version_ids:
            return 0
        result = await session.execute(_COUNT_EMBEDDED_SQL, {"version_ids": list(version_ids)})
        return int(result.scalar_one())
    missing = f"""sl.id NOT IN (
        SELECT sv.law_id FROM versions sv WHERE sv.embedded_at IS NULL
        AND sv.id = {current_version_sql("sv.law_id", allow_future=False)})"""  # noqa: S608
    return await _count_laws(session, version_ids, f"AND {missing}")


async def count_in_scope(session: AsyncSession, scope: VersionScope) -> int:
    """How many versions the scope holds: one per law for a `CurrentScope`."""
    if not isinstance(scope, CurrentScope):
        return len(scope)
    return await _count_laws(session, scope)


async def _count_laws(session: AsyncSession, scope: CurrentScope, extra: str = "") -> int:
    if not scope:
        return 0
    held, params = held_laws_sql(scope)
    statement = scoped_text(f"SELECT count(*) {held} {extra}", params)  # noqa: S608
    return int((await session.execute(statement, params)).scalar_one())


async def latest_versions_global(
    session: AsyncSession,
    language: str | None = None,
    jurisdictions: tuple[str, ...] | None = None,
    from_year: int | None = None,
    to_year: int | None = None,
    doctype: str | None = None,
) -> list[uuid.UUID]:
    """Latest version_id per law; a `None` filter is unbounded.

    `doctype` narrows here for the same reason it does in the per-jurisdiction
    resolver: sieving after retrieval reports a thinly-ranked doctype as absent.
    """
    params: dict[str, object] = {}
    if language:
        params["language"] = language
    wheres: list[str] = []
    if jurisdictions is not None:
        if not jurisdictions:
            return []
        wheres.append(
            "AND l.jurisdiction_id IN (SELECT id FROM jurisdictions WHERE code IN :jurisdictions)"
        )
        params["jurisdictions"] = tuple(jurisdictions)
    if from_year is not None:
        wheres.append("AND (l.year IS NULL OR l.year >= :from_year)")
        params["from_year"] = from_year
    if to_year is not None:
        wheres.append("AND (l.year IS NULL OR l.year <= :to_year)")
        params["to_year"] = to_year
    if doctype:
        wheres.append("AND l.doctype = :doctype")
        params["doctype"] = doctype
    stmt = text(_latest_sql(language, " ".join(wheres)))
    binds: list[Any] = [
        bindparam(name, expanding=True) for name in ("jurisdictions",) if name in params
    ]
    if binds:
        stmt = stmt.bindparams(*binds)
    result = await session.execute(stmt, params)
    return [row[0] for row in result.all()]


def _carry_version_status(src_doc: Any, out_doc: Any) -> bool:
    """Copy a non-original `contains` and a `FRBRauthoritative` the model does not hold,
    so a correction to a consolidated text still says it is not the authentic act."""
    ns = {"a": AKN_NS}
    carried = False
    if src_doc.get("contains", "originalVersion") != "originalVersion":
        out_doc.set("contains", src_doc.get("contains"))
        carried = True
    expression = "a:meta/a:identification/a:FRBRExpression"
    flag = src_doc.find(f"{expression}/a:FRBRauthoritative", ns)
    if flag is not None:
        out_doc.find(f"{expression}/a:FRBRlanguage", ns).addprevious(copy.deepcopy(flag))
        carried = True
    return carried


def _restore_non_body(source_xml: str, emitted_xml: str) -> str:
    """Put back the document children `to_akn` does not model: `<preface>`,
    `<preamble>`, `<conclusions>` and `<coverPage>`, which are absent from the
    domain model so an emit drops them. The emitted `<meta>` is kept instead,
    because the caller has just rewritten the FRBR expression URI in it.
    """
    src_root = etree.fromstring(source_xml.encode("utf-8"))
    out_root = etree.fromstring(emitted_xml.encode("utf-8"))
    src_doc = document_element(src_root)
    out_doc = document_element(out_root)
    if src_doc is None or out_doc is None:
        return emitted_xml

    def _names(doc: Any) -> list[str]:
        return [etree.QName(c).localname for c in doc]

    emitted = set(_names(out_doc))
    missing = [c for c in src_doc if etree.QName(c).localname not in emitted | {"meta"}]
    carried = _carry_version_status(src_doc, out_doc)
    if not missing and not carried:
        # Nothing to put back, so do not re-serialise: the round-trip would
        # drop the XML declaration and change bytes for no reason.
        return emitted_xml

    body = next((c for c in out_doc if etree.QName(c).localname == "body"), None)
    anchor = body
    for child in missing:
        name = etree.QName(child).localname
        # Front matter precedes the body, back matter follows it; AKN element
        # order is fixed, so an append would put `<preface>` after `<body>`.
        if body is not None and name in ("coverPage", "preface", "preamble"):
            body.addprevious(child)
        elif anchor is not None:
            # Each back-matter element follows the one before it. Inserting
            # them all after `<body>` would reverse conclusions and attachments.
            anchor.addnext(child)
            anchor = child
        else:
            out_doc.append(child)
    rendered: str = etree.tostring(out_root, encoding="unicode")
    return rendered


def _walk_patch(node: Any, target_eid: str, new_text: str) -> bool:
    """Mutate the first descendant whose `akn_eid` matches; return True if found.

    Raises ValueError when the match is a structural element (Title / Chapter /
    Section) rather than a text-carrying leaf: patching those loses data in `to_akn`.
    """
    if isinstance(node, ElementBase) and node.akn_eid == target_eid:
        if node.kind not in _LEAF_KINDS:
            raise ValueError(
                f"provision_eid {target_eid!r} is a structural element "
                f"({node.kind}); cannot patch text"
            )
        node.text = new_text
        return True
    children = getattr(node, "children", None) or []
    for child in children:
        if _walk_patch(child, target_eid, new_text):
            return True
    return False


async def amend_provision(
    session: AsyncSession,
    *,
    corpus_id: uuid.UUID = DEFAULT_CORPUS_ID,
    parent_version_id: uuid.UUID,
    finding_id: uuid.UUID,
    provision_eid: str,
    new_text: str,
) -> Version:
    """Create a new Version with `provision_eid` patched to `new_text`, chained via
    `parent_version_id`.

    The new expression_uri is an auto-incremented `.{n}` step off the parent
    (FRBR-spec-aligned; Cobalt / Indigo / Laws.Africa parsers handle it). The
    finding to version linkage lives in a `version.amended_via_finding` C5 event,
    not in the URI.

    Raises:
      LookupError, parent version / law / jurisdiction missing.
      ValueError, provision_eid not present, eid points at a structural
                   element, or a concurrent amendment raced the URI uniqueness.
    """
    from codify.akn.io import parse_akn, to_akn
    from codify.storage.events import Event, save_event
    from codify.storage.repository import save_document

    parent = await get_version(session, parent_version_id, corpus_id=corpus_id)
    if parent is None:
        raise LookupError(f"parent version {parent_version_id} not found")

    law = (await session.execute(select(Law).where(Law.id == parent.law_id))).scalar_one_or_none()
    if law is None:
        raise LookupError(f"law {parent.law_id} not found for parent version")
    jurisdiction = (
        await session.execute(select(Jurisdiction).where(Jurisdiction.id == law.jurisdiction_id))
    ).scalar_one_or_none()
    if jurisdiction is None:
        raise LookupError(f"jurisdiction {law.jurisdiction_id} not found")

    doc = parse_akn(parent.akn_xml)
    patched = False
    for root in doc.body:
        if _walk_patch(root, provision_eid, new_text):
            patched = True
            break
    if not patched:
        raise ValueError(f"provision eid {provision_eid!r} not present in parent version body")

    # FRBR-spec-aligned `.{n}` step; the unique expression URI is the
    # concurrency safety net.
    child_count = int(
        (
            await session.execute(
                select(func.count(Version.id)).where(Version.parent_version_id == parent_version_id)
            )
        ).scalar_one()
    )
    n = child_count + 1
    doc.frbr_expression_uri = f"{parent.expression_uri}.{n}"

    # `to_akn` emits only the body, so preserve untouched preface, preamble and
    # conclusions from the parent rather than widening the body-shaped model.
    new_xml = _restore_non_body(parent.akn_xml, to_akn(doc))
    # The splice reassembles the complete document; validate it before storage.
    gate_akn(new_xml, where="amend_provision")
    try:
        new_version_id = await save_document(
            session,
            doc,
            corpus_id=corpus_id,
            jurisdiction_code=jurisdiction.code,
            law_title=law.title,
            doctype=law.doctype,
            year=law.year,
            number=law.number,
            akn_xml=new_xml,
            parent_version_id=parent_version_id,
        )
    except IntegrityError as exc:
        # The unique-on-expression_uri constraint is the concurrency safety net.
        raise ValueError("concurrent amendment; retry") from exc

    new_version = (
        await session.execute(select(Version).where(Version.id == new_version_id))
    ).scalar_one()

    # Link the new Version back to the finding via the events log. The
    # URI no longer carries the finding id; this event is the canonical
    # finding ↔ version linkage.
    await save_event(
        session,
        Event(
            actor_id="system",
            entity_type="version",
            entity_id=new_version.id,
            event_type="version.amended_via_finding",
            payload={
                "finding_id": str(finding_id),
                "parent_version_id": str(parent_version_id),
                "new_version_id": str(new_version.id),
                "provision_eid": provision_eid,
            },
        ),
    )

    return new_version


async def mark_version_embedded(session: AsyncSession, version_id: uuid.UUID) -> None:
    await session.execute(
        text("UPDATE versions SET embedded_at = NOW() WHERE id = :vid"),
        {"vid": version_id},
    )


async def mark_version_acquis_chapter(
    session: AsyncSession, version_id: uuid.UUID, chapter: int
) -> None:
    """EU acquis chapter 1-35; EU directives only."""
    if not 1 <= chapter <= 35:
        raise ValueError(f"acquis_chapter must be 1-35, got {chapter}")
    await session.execute(
        text("UPDATE versions SET acquis_chapter = :ch WHERE id = :vid"),
        {"ch": chapter, "vid": version_id},
    )


async def save_version_source_text(
    session: AsyncSession, version_id: uuid.UUID, source_text: str
) -> None:
    """Retain the text a version was structured from. Idempotent on re-ingest of
    the same version id. Caller commits."""
    await lock_source_versions(session, [version_id])
    await session.execute(
        text(
            "INSERT INTO version_source_texts (version_id, text) VALUES (:vid, :txt) "
            "ON CONFLICT (version_id) DO UPDATE SET text = EXCLUDED.text"
        ),
        {"vid": version_id, "txt": source_text},
    )


async def retain_source(
    session: AsyncSession,
    version_id: uuid.UUID,
    source_text: str | None,
    source_legibility: float | None,
) -> None:
    """Store what a version was structured from, skipping either half the caller
    could not supply. Idempotent, so a re-ingest backfills rather than forking."""
    if source_text is not None:
        await save_version_source_text(session, version_id, source_text)
    if source_legibility is not None:
        await session.execute(
            text("UPDATE versions SET source_legibility = :leg WHERE id = :vid"),
            {"leg": source_legibility, "vid": version_id},
        )


async def get_version_source_text(session: AsyncSession, version_id: uuid.UUID) -> str | None:
    return (
        await session.execute(
            text("SELECT text FROM version_source_texts WHERE version_id = :vid"),
            {"vid": version_id},
        )
    ).scalar_one_or_none()


__all__ = [
    "CurrentScope",
    "VersionScope",
    "amend_provision",
    "count_embedded_versions",
    "count_in_scope",
    "current_scope",
    "current_version_sql",
    "count_versions_for_law",
    "get_version",
    "get_version_by_expression",
    "get_version_akn_length",
    "get_version_source_text",
    "retain_source",
    "save_version_source_text",
    "latest_version_for_law",
    "latest_versions_for_jurisdiction",
    "latest_versions_global",
    "list_versions",
    "version_as_at",
    "version_id_as_at",
    "version_state_as_at",
    "mark_version_acquis_chapter",
    "mark_version_embedded",
    "scope_filter",
    "scoped_text",
    "stale_translation_ids",
    "version_lineage",
]


async def update_repaired_akn(
    session: AsyncSession,
    version_id: uuid.UUID,
    new_akn_xml: str,
    attribution: str,
    *,
    source_akn_sha256: str | None | EllipsisType = ...,
    reviewed_by: str = "",
) -> None:
    """Persist a deterministic-repair update to an existing version. Caller commits.

    ``repaired_at`` and ``repair_attribution`` go in the same UPDATE because the
    0042 trigger rejects an akn_xml change unless both are set. ``source_akn_sha256``
    re-stamps the translation-staleness hash on the force-retranslate path: a string
    sets it, ``None`` clears it to unknown, and the default Ellipsis leaves it alone
    for repair and re-OCR callers.

    ``reviewed_by`` additionally stamps ``reviewed_at`` and means a HUMAN approved
    this write, so it belongs to ``persist_approved_repair`` alone and never to a
    workflow's own judgement. Every bulk pass overwrites the two repair columns, so
    they answer who wrote last and cannot answer whether this expression was
    reviewed; ``reviewed_at`` can, and the 0106 trigger only lets it move forward.
    """
    set_sha = ", source_akn_sha256 = :src_sha" if source_akn_sha256 is not ... else ""
    set_reviewed = ", reviewed_at = NOW(), reviewed_by = :rev_by" if reviewed_by else ""
    stmt = text(
        "UPDATE versions "  # noqa: S608, only the bound-param column list varies
        "SET akn_xml = :akn, "
        "    repaired_at = NOW(), "
        f"    repair_attribution = :attr{set_sha}{set_reviewed} "
        "WHERE id = :vid"
    ).bindparams(
        bindparam("akn", value=new_akn_xml),
        bindparam("attr", value=attribution),
        bindparam("vid", value=version_id),
    )
    if source_akn_sha256 is not ...:
        stmt = stmt.bindparams(bindparam("src_sha", value=source_akn_sha256))
    if reviewed_by:
        stmt = stmt.bindparams(bindparam("rev_by", value=reviewed_by))
    await session.execute(stmt)
    # Anchors name elements of the text just replaced; a re-read of the source writes them again.
    await session.execute(
        text("DELETE FROM official_anchors WHERE version_id = :vid"),
        {"vid": version_id},
    )


async def stale_translation_ids(session: AsyncSession, law_id: uuid.UUID) -> set[uuid.UUID]:
    """Translation version ids whose parent akn_xml no longer hashes to the
    stored source_akn_sha256. Hashing runs in Postgres (pgcrypto, enabled
    since 0001) so multi-MB XML never crosses the wire; a paired test pins
    the digest to hashlib.sha256(xml.encode("utf-8")).hexdigest()."""
    rows = await session.execute(
        text(
            "SELECT c.id FROM versions c "
            "JOIN versions p ON p.id = c.parent_version_id "
            "WHERE c.law_id = :law_id AND c.source_akn_sha256 IS NOT NULL "
            "AND encode(digest(convert_to(p.akn_xml, 'UTF8'), 'sha256'), 'hex') "
            "    <> c.source_akn_sha256"
        ).bindparams(bindparam("law_id", value=law_id))
    )
    return {row[0] for row in rows}
