"""Hybrid dense + BM25 retrieval over `provisions`, RRF combined server-side.

The lexical arm ranks with BM25 over `provisions.search_tokens` rather than
`ts_rank`, which has no inverse document frequency, so a rare term and a
common one score alike. Query and text go
through the same tokeniser; applied on one side only it returns nothing,
silently.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import replace
from datetime import date
from typing import Any

from pydantic import BaseModel
from sqlalchemy import bindparam, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from codify.quality.sentinels import DOTTED_PLACEHOLDER_PATTERN
from codify.search import tokenise
from codify.storage.lexicon import expand_terms
from codify.storage.models import Jurisdiction, Law, Provision, Version
from codify.storage.versions import (
    ENACTED_LAW_SQL,
    CurrentScope,
    VersionScope,
    held_laws_sql,
    scope_filter,
    scope_languages_sql,
    scoped_text,
)

# Chosen by sweep, not convention: any unequal weight buys one language at
# another's expense, and no other k beats 60 by a margin worth taking. Equal
# weight is the SQL's `SUM(1.0 / ...)` with no per-arm term: a weight that must
# be 1.0 is not a parameter.
RRF_K = 60

# `<@>` returns the NEGATIVE BM25 score: Postgres scans an ordering operator
# ascending only, so lower is better and ORDER BY stays plain. It has no boolean
# form and scores a non-matching row 0 rather than dropping it, so `search_tsv`
# decides membership and BM25 orders what survives. The `version_id` predicate
# pre-filters through the `version_id` btree prefix, `pg_textsearch`'s documented
# best case. An empty `search_tsv` is a row the tokeniser has not reached, which
# backfill-search-tokens closes.
#
# HALFVEC binding relies on pgvector's TEXT-mode wire format, where the
# `bind_processor` serialises list[float] to '[x1,x2,...]'. Do not call
# `pgvector.asyncpg.register_vector` on this engine without adapting the query:
# the binary codec would route the text string into the binary encoder.
#
# `fused.id` is the secondary sort key. Equal arm weights make the score a bare
# `SUM(1.0 / (:rrf_k + rn))`, so two ids each seen by one arm at the same rank
# score identically; without it Postgres orders those ties any way it likes and
# the ranking is not reproducible offline.
# Both arms order and limit before numbering. A window over the whole scope
# made the lexical arm sort every match rather than keep the top `pool`.
# The dense arm orders and limits on `provision_embeddings` itself, which is
# partitioned by jurisdiction with one HNSW each: the jurisdiction predicate
# prunes to the scope's partitions and the version predicate is applied inside
# the ordered index scan. A window over the join instead sorts every embedding
# in scope exactly, which is slow on a large scope. The window
# orders by `distance + 0`: the relaxed scan is approximately ordered and the
# planner would otherwise take its order for the window's.
#
# The walk below suits a scope its terms are dense in. Where they are common in
# the corpus but rare in the scope (one language's words in another's scope), it
# reads the BM25 index past most of the corpus to find `pool` rows in scope. A
# small scope is read first and ranked instead.
_HYBRID_TEMPLATE = """
    WITH {in_scope}fts AS (
      SELECT id, ROW_NUMBER() OVER (ORDER BY score) AS rn
      FROM (
        {lexical}
        ORDER BY score
        LIMIT :pool
      ) ranked
    ),
    vec AS (
      SELECT id, ROW_NUMBER() OVER (ORDER BY distance + 0) AS rn
      FROM (
        SELECT {dense_body}
        LIMIT :pool
      ) nearest
    ),
    fused AS (
      SELECT id, SUM(1.0 / (:rrf_k + rn)) AS rrf_score
      FROM (SELECT id, rn FROM fts UNION ALL SELECT id, rn FROM vec) t
      GROUP BY id
    )
    SELECT p.id, p.akn_eid, p.text, fused.rrf_score{law_id}
    FROM fused
    JOIN provisions p ON p.id = fused.id {law_join}
    ORDER BY fused.rrf_score DESC, fused.id
    LIMIT :k
"""


def _searchable(alias: str, law_alias: str | None = None) -> str:
    dotted_guard = f"{alias}.text !~ '{DOTTED_PLACEHOLDER_PATTERN}'"
    if law_alias is None:
        return dotted_guard
    return f"{ENACTED_LAW_SQL.format(law=law_alias)} AND {dotted_guard}"


_PROVISION_FILTER = """(CAST(:akn_type AS text) IS NULL OR p.akn_type = CAST(:akn_type AS text))
          AND (p.normative OR CAST(:include_non_normative AS boolean))
          AND p.excluded_from_pool IS NOT TRUE
          AND {eligible}"""


# In a bounded jurisdiction the planner can sort the whole vector partition,
# fetching every provision's text first. Keep the sort on IDs and distances.
# OFFSET 0 stops flattening, and the lateral lookup tests eligibility before
# the outer pool limit, so rejected neighbours do not use up places.
_SCOPED_DENSE_TEMPLATE = """
        ranked.id, ranked.distance
        FROM (
          SELECT e.provision_id AS id, e.embedding <=> :query_vec AS distance
          FROM provision_embeddings e {vec_join}
          WHERE {vec_partitions} {vec_scope}
            AND e.model_id = :model_id
          ORDER BY e.embedding <=> :query_vec
          OFFSET 0
        ) ranked
        CROSS JOIN LATERAL (
          SELECT 1 FROM provisions p
          WHERE p.id = ranked.id AND {eligible}
          LIMIT 1
        ) eligible_row
        ORDER BY ranked.distance"""


_DENSE_TEMPLATE = """
        e.provision_id AS id, p.akn_eid, p.text, e.embedding <=> :query_vec AS distance
        FROM provision_embeddings e
        JOIN provisions p ON p.id = e.provision_id {vec_join}
        WHERE {vec_partitions} {vec_scope}
          AND e.model_id = :model_id
          AND {eligible}
        ORDER BY e.embedding <=> :query_vec"""

# The relaxed scan may hand back its candidates a little out of order, so the
# limited set is sorted once more outside it; `+ 0` so the planner does not
# take the scan's claimed order for the sort's.
_DENSE_ONLY_TEMPLATE = """
    SELECT id, akn_eid, text, 0.0 AS rrf_score
    FROM (
    SELECT {dense_body}
    LIMIT :k
    ) nearest
    ORDER BY distance + 0, id
"""


def _dense_body(
    scope: VersionScope,
    partitioned: bool,
    include_drafts: bool,
    *,
    rank_first: bool = False,
) -> tuple[str, dict[str, Any]]:
    joins, pred, params = scope_filter(scope, "e.version_id", enacted_ids_only=not include_drafts)
    partitions = "e.jurisdiction_id = ANY(:jurisdiction_ids) AND" if partitioned else ""
    template = _SCOPED_DENSE_TEMPLATE if rank_first else _DENSE_TEMPLATE
    body = template.format(
        vec_join=joins,
        vec_partitions=partitions,
        vec_scope=pred,
        eligible=_PROVISION_FILTER.format(eligible=_searchable("p")),
    )
    return body, params


_LEXICAL_MATCH = """p.search_tsv @@ to_tsquery('simple', :query_match)
          AND (CAST(:akn_type AS text) IS NULL OR p.akn_type = CAST(:akn_type AS text))
          AND (p.normative OR CAST(:include_non_normative AS boolean))
          AND p.excluded_from_pool IS NOT TRUE
          AND {eligible}"""

_SCORE = "search_tokens <@> to_bm25query(:query_tokens, 'provisions_bm25_idx')"


def _hybrid_sql(
    scope: VersionScope,
    partitioned: bool = True,
    scope_first: bool = False,
    include_drafts: bool = False,
    with_law: bool = False,
    primary_index: bool = False,
) -> tuple[str, dict[str, Any]]:
    fts_join, fts_pred, params = scope_filter(
        scope, "p.version_id", enacted_ids_only=not include_drafts
    )
    match = _LEXICAL_MATCH.format(eligible=_searchable("p"))
    score = _SCORE
    if primary_index:
        match += " AND p.is_primary"
        score = "search_tokens <@> to_bm25query(:query_tokens, 'provisions_primary_bm25_idx')"
    rows = f"FROM provisions p {fts_join} WHERE {fts_pred} AND {match}"
    if scope_first:
        # Materialised, so no ordered index scan can stand in for reading the scope.
        in_scope = f"in_scope AS MATERIALIZED (SELECT p.id, p.search_tokens {rows}),\n    "
        lexical = f"SELECT id, {score} AS score FROM in_scope"  # noqa: S608
    else:
        in_scope, lexical = "", f"SELECT p.id, p.{score} AS score {rows}"
    body, dense_params = _dense_body(
        scope,
        partitioned,
        include_drafts,
        rank_first=scope_first and partitioned and isinstance(scope, CurrentScope),
    )
    sql = _HYBRID_TEMPLATE.format(
        in_scope=in_scope,
        lexical=lexical,
        dense_body=body,
        law_id=", v.law_id" if with_law else "",
        law_join="JOIN versions v ON v.id = p.version_id" if with_law else "",
    )
    return sql, params | dense_params


# Cap on rows read scope-first, sized to keep the read near a second.
SCOPE_FIRST_MAX_ROWS = 150_000
# Counting a large scope is itself slow: past this many laws it is walked uncounted.
SCOPE_FIRST_MAX_VERSIONS = 10_000

# The LIMIT inside LATERAL keeps the count driven by the scope's versions: a
# join the planner flattens reads the provisions index from its start.
_SCOPE_ROWS_IDS = """
    SELECT count(*) FROM (
      SELECT 1 FROM unnest(:version_ids) AS sv(id)
      CROSS JOIN LATERAL (SELECT 1 FROM provisions p WHERE p.version_id = sv.id LIMIT :cap) x
      LIMIT :cap
    ) capped
"""
_SCOPE_ROWS_CURRENT = """
    SELECT count(*) FROM (
      SELECT 1 FROM versions sv JOIN laws sl ON sl.id = sv.law_id
      CROSS JOIN LATERAL (SELECT 1 FROM provisions p WHERE p.version_id = sv.id LIMIT :cap) x
      WHERE {pred}
      LIMIT :cap
    ) capped
"""
_SCOPE_VERSIONS_CURRENT = """
    SELECT count(*) FROM (
      SELECT 1 {held} LIMIT :cap
    ) capped
"""


async def _count(session: AsyncSession, sql: str, params: dict[str, Any], cap: int) -> int:
    bound = params | {"cap": cap + 1}
    return int((await session.execute(scoped_text(sql, bound), bound)).scalar_one())


async def _reads_scope_first(session: AsyncSession, scope: VersionScope) -> bool:
    """Whether the lexical arm reads the scope before ranking: at most
    `SCOPE_FIRST_MAX_VERSIONS` laws holding at most `SCOPE_FIRST_MAX_ROWS`
    provisions, each counted no further than its limit."""
    if isinstance(scope, CurrentScope):
        if scope == CurrentScope(undated=scope.undated, include_drafts=scope.include_drafts):
            return False  # the whole corpus: the walk discards nothing
        _, pred, params = scope_filter(scope, "sv.id")
        held, law_params = held_laws_sql(scope)
        versions_sql = _SCOPE_VERSIONS_CURRENT.format(held=held)
        versions = await _count(session, versions_sql, law_params, SCOPE_FIRST_MAX_VERSIONS)
        rows_sql = _SCOPE_ROWS_CURRENT.format(pred=pred)
    else:
        # Distinct, as the search's `= ANY` reads them: a repeated id is one version.
        ids = list(dict.fromkeys(scope))
        versions, rows_sql, params = len(ids), _SCOPE_ROWS_IDS, {"version_ids": ids}
    if versions > SCOPE_FIRST_MAX_VERSIONS:
        return False
    return await _count(session, rows_sql, params, SCOPE_FIRST_MAX_ROWS) <= SCOPE_FIRST_MAX_ROWS


def _dense_only_sql(
    scope: VersionScope, partitioned: bool = True, include_drafts: bool = False
) -> tuple[str, dict[str, Any]]:
    body, params = _dense_body(scope, partitioned, include_drafts)
    return _DENSE_ONLY_TEMPLATE.format(dense_body=body), params


# The id-list forms, named so tests and the benchmark can read them.
_HYBRID_SQL = scoped_text(
    _hybrid_sql([])[0], {"query_vec": 0, "version_ids": 0, "jurisdiction_ids": 0}
)
_DENSE_ONLY_SQL = scoped_text(
    _dense_only_sql([])[0], {"query_vec": 0, "version_ids": 0, "jurisdiction_ids": 0}
)


async def query_tokens_for(session: AsyncSession, query_text: str, scope: VersionScope) -> str:
    """Tokenise `query_text` under every language present in the searched set. A
    mixed set has no single right language and guessing would stem the query
    wrongly. Tokens from different scripts cannot collide, and a term absent from
    the corpus contributes nothing to BM25, so the union costs less than a guess.
    """
    # `= ANY(array)` rather than `IN (...)`: a global search passes one version
    # per law across every jurisdiction, and `.in_()` renders a bind parameter
    # each, against a 32767 cap.
    sql, params = scope_languages_sql(scope)
    languages = (await session.execute(scoped_text(sql, params), params)).scalars().all()
    seen: set[str] = set()
    tokens: list[str] = []
    for language in languages or ["eng"]:
        for token in tokenise(query_text, language):
            if token not in seen:
                seen.add(token)
                tokens.append(token)
    # Widened against the corpus's own vocabulary, which is what reaches a
    # clitic form, an OCR corruption or a typo. Stemming cannot: the stemmers
    # are per-language and three of the corpus's languages have none.
    return " ".join(await expand_terms(session, tokens))


_JURISDICTIONS_SQL = text(
    "SELECT DISTINCT l.jurisdiction_id FROM versions v JOIN laws l ON l.id = v.law_id "
    "WHERE v.id = ANY(:version_ids)"
).bindparams(bindparam("version_ids", type_=ARRAY(PG_UUID(as_uuid=True))))


async def scope_jurisdictions(
    session: AsyncSession, version_ids: list[uuid.UUID]
) -> list[uuid.UUID]:
    """The partitions a version set lives in, so the planner prunes to them."""
    rows = await session.execute(_JURISDICTIONS_SQL, {"version_ids": version_ids})
    return [row[0] for row in rows.all()]


async def _partitions(session: AsyncSession, scope: VersionScope) -> list[uuid.UUID] | None:
    """The partitions to prune to, or None to read them all."""
    if isinstance(scope, CurrentScope):
        return None if scope.jurisdiction_ids is None else list(scope.jurisdiction_ids)
    return await scope_jurisdictions(session, list(scope))


async def _dense_only(
    session: AsyncSession,
    query_vec: list[float],
    scope: VersionScope,
    jurisdiction_ids: list[uuid.UUID] | None,
    k: int,
    model_id: str,
    akn_type: str | None = None,
    include_non_normative: bool = False,
    include_drafts: bool = False,
) -> list[tuple[uuid.UUID, str, str, float]]:
    """Dense arm alone, for a query the tokeniser finds nothing lexical in."""
    sql, params = _dense_only_sql(scope, jurisdiction_ids is not None, include_drafts)
    params |= {
        "query_vec": query_vec,
        "k": k,
        "model_id": model_id,
        "akn_type": akn_type,
        "include_non_normative": include_non_normative,
    }
    if jurisdiction_ids is not None:
        params["jurisdiction_ids"] = jurisdiction_ids
    result = await session.execute(scoped_text(sql, params), params)
    return [(row[0], row[1], row[2], float(row[3])) for row in result.all()]


_LawHit = tuple[uuid.UUID, str, str, float, uuid.UUID]


def _prefer_primary_laws(general: list[_LawHit], primary: list[_LawHit], k: int) -> list[_LawHit]:
    first: dict[uuid.UUID, _LawHit] = {}
    for row in primary:
        first.setdefault(row[4], row)
    by_law = list(first.values())
    seen: set[uuid.UUID] = set()
    ranked = []
    for row in [*by_law[:15], *general[:20], *by_law[15:]]:
        if row[0] not in seen:
            seen.add(row[0])
            ranked.append(row)
        if len(ranked) == min(k, 20):
            break
    if k > 20:
        ids = {row[0] for row in ranked}
        ranked.extend(row for row in general if row[0] not in ids)
    return ranked[:k]


async def _bounded_primary(
    session: AsyncSession, sql: str, params: dict[str, Any], prior_ms: int, deadline: float
) -> list[_LawHit] | None:
    remaining = min(int((deadline - time.monotonic()) * 1000), prior_ms or 8000)
    if remaining <= 0:
        return None
    timeout_sql = text("SELECT set_config('statement_timeout', :ms, true)")
    try:
        async with session.begin_nested():
            await session.execute(timeout_sql, {"ms": str(remaining)})
            result = await session.execute(scoped_text(sql, params), params)
            await session.execute(timeout_sql, {"ms": str(prior_ms)})
        return [(r[0], r[1], r[2], float(r[3]), r[4]) for r in result]
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == "57014" and "statement timeout" in str(exc.orig):
            return None
        raise


async def _pooled_primary(
    engine: AsyncEngine,
    sql: str,
    params: dict[str, Any],
    prior_ms: int,
    deadline: float,
    role: str,
    path: str,
    zone: str,
    today: date,
) -> list[_LawHit] | None:
    try:
        async with asyncio.timeout(max(0, deadline - time.monotonic())):
            async with AsyncSession(engine) as session:
                async with asyncio.timeout(0.25):
                    await session.connection()
                await session.execute(text("SET TRANSACTION READ ONLY"))
                await session.execute(text("SET LOCAL default_transaction_read_only = on"))
                await session.execute(text("SET LOCAL hnsw.iterative_scan = 'relaxed_order'"))
                settings = await session.execute(
                    text(
                        "SELECT set_config('role', :role, true), "
                        "set_config('search_path', :path, true), "
                        "set_config('TimeZone', :zone, true), "
                        "timezone(:zone, transaction_timestamp())::date"
                    ),
                    {"role": role, "path": path, "zone": zone},
                )
                if settings.one()[3] != today:
                    return None
                return await _bounded_primary(session, sql, params, prior_ms, deadline)
    except (TimeoutError, PoolTimeout):
        return None


async def hybrid_search(
    session: AsyncSession,
    *,
    query_vec: list[float],
    query_text: str,
    version_ids: VersionScope,
    k: int,
    candidate_pool: int,
    rrf_k: int,
    model_id: str,
    akn_type: str | None = None,
    include_non_normative: bool = False,
    include_drafts: bool = False,
    primary_doctypes: tuple[str, ...] = (),
) -> list[tuple[uuid.UUID, str, str, float]]:
    """RRF-fused dense + BM25.

    `version_ids` is an id list or a `CurrentScope`; pass the latter for a
    jurisdiction-wide search, which otherwise spends seconds planning.

    Returns (provision_id, akn_eid, text, rrf_score).
    Normative only unless `include_non_normative`: an elucidation cannot be a
    legal basis, so it does not compete with law for a first page. On the flag
    alone, never on where a provision sits, because a normative annex is law."""
    deadline = time.monotonic() + 8
    scope = version_ids
    if include_drafts and isinstance(scope, CurrentScope):
        scope = replace(scope, include_drafts=True)
    if not scope:
        return []
    # Continue the approximate index scan past rows the version and model
    # filters discard, rather than stopping at pgvector's default 40 candidates.
    # Relaxed: strict order re-reads the graph per candidate, and the window
    # above re-sorts the pool anyway.
    # Transaction-local: never change the next borrower's search settings.
    await session.execute(text("SET LOCAL hnsw.iterative_scan = 'relaxed_order'"))
    jurisdiction_ids = await _partitions(session, scope)
    tokens = (await query_tokens_for(session, query_text, scope)).split()
    if not tokens:
        # An empty tokenisation means the query carried no letters or digits.
        # Dense-only rather than the raw text, which scores every row zero:
        # an arm that looks like it fired and did nothing.
        return await _dense_only(
            session,
            query_vec,
            scope,
            jurisdiction_ids,
            k,
            model_id,
            akn_type,
            include_non_normative,
            include_drafts,
        )
    scope_first = await _reads_scope_first(session, scope)
    prefer_primary = bool(primary_doctypes) and isinstance(scope, CurrentScope)
    sql, params = _hybrid_sql(
        scope, jurisdiction_ids is not None, scope_first, include_drafts, with_law=prefer_primary
    )
    params |= {
        "query_vec": query_vec,
        "query_tokens": " ".join(tokens),
        # ORed: the tokens span every language in the searched set, so an
        # AND would demand one language's stem and another's at once.
        "query_match": " | ".join(tokens),
        "k": max(k, 20) if prefer_primary else k,
        "pool": candidate_pool,
        "rrf_k": rrf_k,
        "model_id": model_id,
        "akn_type": akn_type,
        "include_non_normative": include_non_normative,
    }
    if jurisdiction_ids is not None:
        params["jurisdiction_ids"] = jurisdiction_ids
    if not prefer_primary or not isinstance(scope, CurrentScope):
        result = await session.execute(scoped_text(sql, params), params)
        return [(r[0], r[1], r[2], float(r[3])) for r in result]

    prior, shareable, role, path, zone, today, indexed = (
        await session.execute(
            text(
                "SELECT setting::integer, pg_current_xact_id_if_assigned() IS NULL "
                "AND current_setting('transaction_isolation') = 'read committed', "
                "current_setting('role'), current_setting('search_path'), "
                "current_setting('TimeZone'), CURRENT_DATE, "
                "EXISTS (SELECT FROM pg_index WHERE "
                "indexrelid=to_regclass('provisions_primary_bm25_idx') "
                "AND indisvalid) AND COALESCE((SELECT bool_and(j.primary_index_ready "
                "AND CAST(:requested AS text[]) <@ j.primary_doctypes) "
                "FROM jurisdictions j WHERE j.id = ANY(CAST(:jids AS uuid[]))), false) "
                "FROM pg_settings WHERE name = 'statement_timeout'"
            ),
            {"requested": list(primary_doctypes), "jids": list(scope.jurisdiction_ids or ())},
        )
    ).one()
    primary_sql, narrowed = _hybrid_sql(
        replace(scope, primary_doctypes=primary_doctypes),
        jurisdiction_ids is not None,
        scope_first,
        include_drafts,
        with_law=True,
        primary_index=indexed,
    )
    narrowed = params | narrowed | {"k": 100, "pool": 50}
    task = None
    if shareable and isinstance(session.bind, AsyncEngine):
        task = asyncio.create_task(
            _pooled_primary(
                session.bind, primary_sql, narrowed, prior, deadline, role, path, zone, today
            )
        )
    try:
        result = await session.execute(scoped_text(sql, params), params)
        general = [(r[0], r[1], r[2], float(r[3]), r[4]) for r in result]
        if not general:
            return []
        primary = (
            await task
            if task is not None
            else await _bounded_primary(session, primary_sql, narrowed, prior, deadline)
        )
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    ordered = general[:k] if primary is None else _prefer_primary_laws(general, primary, k)
    return [(pid, eid, body, score) for pid, eid, body, score, _ in ordered]


class ProvisionContext(BaseModel):
    """Per-match metadata: law, jurisdiction, AKN type. Joined in one round trip."""

    provision_id: uuid.UUID
    law_id: uuid.UUID
    version_id: uuid.UUID
    law_title: str
    status: str = "enacted"
    # Short display name where the law has one; `law_title` is the fallback.
    law_short_title: str | None = None
    jurisdiction_code: str
    frbr_work_uri: str
    doctype: str
    year: int | None
    akn_type: str
    # Whether this provision carries norm. A widened search returns law and the
    # apparatus explaining it together, and neither eId nor type separates them.
    normative: bool = True


async def enrich_matches(
    session: AsyncSession, provision_ids: list[uuid.UUID], *, include_drafts: bool = False
) -> dict[uuid.UUID, ProvisionContext]:
    """Resolve law + jurisdiction metadata for a batch of provisions."""
    if not provision_ids:
        return {}
    rows = (
        await session.execute(
            select(
                Provision.id,
                Provision.akn_type,
                Provision.normative,
                Provision.version_id,
                Law.id,
                Law.title,
                Law.status,
                Law.short_title,
                Law.frbr_work_uri,
                Law.doctype,
                Law.year,
                Jurisdiction.code,
            )
            .join(Version, Version.id == Provision.version_id)
            .join(Law, Law.id == Version.law_id)
            .join(Jurisdiction, Jurisdiction.id == Law.jurisdiction_id)
            .where(
                Provision.id.in_(provision_ids),
                text(_searchable("provisions", None if include_drafts else "laws")),
            )
        )
    ).all()
    return {
        pid: ProvisionContext(
            provision_id=pid,
            law_id=law_id,
            version_id=version_id,
            law_title=law_title,
            status=status,
            law_short_title=law_short_title,
            jurisdiction_code=code,
            frbr_work_uri=frbr,
            doctype=doctype,
            year=year,
            akn_type=akn_type,
            normative=normative,
        )
        for (
            pid,
            akn_type,
            normative,
            version_id,
            law_id,
            law_title,
            status,
            law_short_title,
            frbr,
            doctype,
            year,
            code,
        ) in rows
    }


# Metadata orders for the grouped search. Relevance is absent on purpose: it is
# the BM25 index-ordered path above, and routing it through here would give up
# the early termination that makes it fast.
_LAW_ORDERS = {
    "title": "min(coalesce(l.short_title, l.title)) ASC",
    "year_desc": "min(l.year) DESC NULLS LAST",
    "year_asc": "min(l.year) ASC NULLS LAST",
    # Across every version of the law, not the expression this search selected:
    # with a language chosen, an older translation would make a recently
    # updated law sort as old, and "recently added" would differ per tab.
    "ingested": (
        "max((SELECT max(av.ingested_at) FROM versions av WHERE av.law_id = v.law_id))"
        " DESC NULLS LAST"
    ),
}


async def matching_laws_ordered(
    session: AsyncSession,
    *,
    version_ids: list[uuid.UUID],
    query_match: str,
    sort: str,
    limit: int,
    offset: int,
    akn_type: str | None = None,
    include_non_normative: bool = False,
    include_drafts: bool = False,
) -> tuple[list[tuple[uuid.UUID, int]], int]:
    """Laws with a matching provision ordered by law metadata, as
    `([(law_id, match_count)], total_laws)`.

    Reordering the relevance pool cannot serve a metadata sort: the pool is the
    top-ranked slice, so sorting it by year answers which of the 200 best matches is
    newest while presenting itself as an ordering of every match. Membership is the
    lexical population, so a provision only the dense arm surfaces is not counted;
    relevance order is the path that sees both arms.
    """
    if not version_ids or sort not in _LAW_ORDERS:
        return [], 0
    match = _LEXICAL_MATCH.format(eligible=_searchable("p", None if include_drafts else "l"))
    stmt = text(
        f"""
        SELECT v.law_id,
               count(*) AS match_count,
               count(*) OVER () AS total_laws
        FROM provisions p
        JOIN versions v ON v.id = p.version_id
        JOIN laws l ON l.id = v.law_id
        WHERE p.version_id = ANY(:version_ids)
          AND {match}
        GROUP BY v.law_id
        ORDER BY {_LAW_ORDERS[sort]}, v.law_id
        LIMIT :limit OFFSET :offset
        """  # noqa: S608
    ).bindparams(bindparam("version_ids", type_=ARRAY(PG_UUID(as_uuid=True))))
    rows = (
        await session.execute(
            stmt,
            {
                "version_ids": version_ids,
                "query_match": query_match,
                "akn_type": akn_type,
                "include_non_normative": include_non_normative,
                "limit": limit,
                "offset": offset,
            },
        )
    ).all()
    if not rows:
        return [], 0
    return [(r[0], int(r[1])) for r in rows], int(rows[0][2])


async def provisions_for_laws(
    session: AsyncSession,
    *,
    version_ids: list[uuid.UUID],
    law_ids: list[uuid.UUID],
    query_match: str,
    query_tokens: str,
    per_law: int,
    akn_type: str | None = None,
    include_non_normative: bool = False,
    include_drafts: bool = False,
) -> dict[uuid.UUID, list[tuple[uuid.UUID, str, str]]]:
    """Best-matching provisions for each law on a page, BM25 first within a law.
    Bounded by `page size x per_law` because the cap is a window function inside
    the query; capping after the fetch would read every match for every law.
    """
    if not law_ids:
        return {}
    # Capped here, not after the fetch: capping in Python still transfers every
    # match, so one broad term against one large law reads thousands of full
    # provision texts and throws them away.
    match = _LEXICAL_MATCH.format(eligible=_searchable("p", None if include_drafts else "l"))
    stmt = text(
        f"""
        SELECT law_id, id, akn_eid, text FROM (
            SELECT v.law_id, p.id, p.akn_eid, p.text,
                   row_number() OVER (
                       PARTITION BY v.law_id
                       ORDER BY p.search_tokens
                                <@> to_bm25query(:query_tokens, 'provisions_bm25_idx')
                   ) AS rn
            FROM provisions p
            JOIN versions v ON v.id = p.version_id
            JOIN laws l ON l.id = v.law_id
            WHERE p.version_id = ANY(:version_ids)
              AND v.law_id = ANY(:law_ids)
              AND {match}
        ) ranked
        WHERE rn <= :per_law
        ORDER BY law_id, rn
        """  # noqa: S608
    ).bindparams(
        bindparam("version_ids", type_=ARRAY(PG_UUID(as_uuid=True))),
        bindparam("law_ids", type_=ARRAY(PG_UUID(as_uuid=True))),
    )
    rows = (
        await session.execute(
            stmt,
            {
                "version_ids": version_ids,
                "law_ids": law_ids,
                "query_match": query_match,
                "query_tokens": query_tokens,
                "akn_type": akn_type,
                "per_law": per_law,
                "include_non_normative": include_non_normative,
            },
        )
    ).all()
    out: dict[uuid.UUID, list[tuple[uuid.UUID, str, str]]] = {}
    for law_id, pid, eid, txt in rows:
        out.setdefault(law_id, []).append((pid, eid, txt))
    return out


__all__ = [
    "ProvisionContext",
    "enrich_matches",
    "hybrid_search",
    "matching_laws_ordered",
    "provisions_for_laws",
    "query_tokens_for",
]
