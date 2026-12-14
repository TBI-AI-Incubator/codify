"""Focused DB tests for scoped citation_chain, prefix-LIKE history, and batched upserts."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import date

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from codify.storage import embeddings as embeddings_mod
from codify.storage.corpora import DEFAULT_CORPUS_ID
from codify.storage.embeddings import embed_provisions_cached, embed_version_provisions
from codify.storage.graph import amendment_history, citation_chain, law_amendment_history
from codify.storage.models import (
    AmendmentEffect,
    CrossReference,
    Jurisdiction,
    Law,
    Provision,
    ProvisionEmbedding,
    Version,
    VersionUnitEmbedding,
)
from codify.testing import postgres_url

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class _FixedClient:
    model = "fake-batch-model"

    def __init__(self, fill: float = 0.25) -> None:
        self.fill = fill

    async def embed_documents(self, items: list[tuple[str, str]]) -> list[list[float]]:
        return [[self.fill] * 768 for _ in items]


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(postgres_url(), pool_pre_ping=True)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        yield s
        await s.rollback()
    await engine.dispose()


async def _make_law_with_provisions(
    session: AsyncSession,
    *,
    jurisdiction: Jurisdiction,
    work_uri: str,
    n: int,
) -> tuple[Law, Version, list[Provision]]:
    law = Law(
        corpus_id=DEFAULT_CORPUS_ID,
        jurisdiction_id=jurisdiction.id,
        title=f"Act {work_uri}",
        doctype="act",
        frbr_work_uri=work_uri,
    )
    session.add(law)
    await session.flush()
    version = Version(
        corpus_id=DEFAULT_CORPUS_ID,
        law_id=law.id,
        expression_uri=f"{work_uri}/eng@2026-01-01",
        language="en",
        expression_date=date(2026, 1, 1),
        akn_xml="<akomaNtoso/>",
    )
    session.add(version)
    await session.flush()
    provisions: list[Provision] = []
    for i in range(n):
        p = Provision(
            version_id=version.id,
            akn_eid=f"art_{i + 1}",
            akn_wid=f"art_{i + 1}",
            akn_type="article",
            text=f"Article {i + 1} operative text for testing.",
            position=i,
        )
        session.add(p)
        provisions.append(p)
    await session.flush()
    return law, version, provisions


async def test_citation_chain_enforces_jurisdiction_scope_per_hop(session: AsyncSession) -> None:
    tag = uuid.uuid4().hex[:8]
    j_in = Jurisdiction(code=f"zi-{tag}", name="In", languages=["en"])
    j_out = Jurisdiction(code=f"zo-{tag}", name="Out", languages=["en"])
    session.add_all([j_in, j_out])
    await session.flush()

    law_a, _, provs_a = await _make_law_with_provisions(
        session, jurisdiction=j_in, work_uri=f"/akn/zi/act/2026/{tag}a", n=2
    )
    law_b, _, provs_b = await _make_law_with_provisions(
        session, jurisdiction=j_out, work_uri=f"/akn/zo/act/2026/{tag}b", n=1
    )

    session.add_all(
        [
            CrossReference(
                source_provision_id=provs_a[0].id,
                target_provision_id=provs_a[1].id,
                target_law_id=law_a.id,
                target_uri=f"{law_a.frbr_work_uri}#art_2",
                ref_type="citation",
                edge_class="freetext_reference",
            ),
            CrossReference(
                source_provision_id=provs_a[0].id,
                target_provision_id=provs_b[0].id,
                target_law_id=law_b.id,
                target_uri=f"{law_b.frbr_work_uri}#art_1",
                ref_type="citation",
                edge_class="freetext_reference",
            ),
        ]
    )
    await session.flush()

    scoped = await citation_chain(
        session,
        provs_a[0].id,
        direction="outbound",
        max_depth=2,
        jurisdictions=(j_in.code,),
    )
    assert [n.provision_id for n in scoped.nodes] == [provs_a[1].id]

    unscoped = await citation_chain(
        session,
        provs_a[0].id,
        direction="outbound",
        max_depth=2,
    )
    assert {n.provision_id for n in unscoped.nodes} == {provs_a[1].id, provs_b[0].id}


async def test_law_amendment_history_matches_prefix_and_escapes_wildcards(
    session: AsyncSession,
) -> None:
    tag = uuid.uuid4().hex[:8]
    j = Jurisdiction(code=f"za-{tag}", name="Amend", languages=["en"])
    session.add(j)
    await session.flush()

    amender_law, amender_ver, _ = await _make_law_with_provisions(
        session, jurisdiction=j, work_uri=f"/akn/za/act/2026/{tag}_amender", n=1
    )
    target_uri = f"/akn/za/act/2020/{tag}_1"
    target_law, _, target_provs = await _make_law_with_provisions(
        session, jurisdiction=j, work_uri=target_uri, n=1
    )
    decoy_uri = f"/akn/za/act/2020/{tag}X1"

    session.add_all(
        [
            AmendmentEffect(
                version_id=amender_ver.id,
                source_akn_wid="art_1",
                target_frbr_uri=f"{target_uri}/eng@2020-01-01#art_1",
                target_akn_wid="art_1",
                akn_category="textual",
                akn_action="insertion",
                authority_uri=amender_law.frbr_work_uri,
            ),
            AmendmentEffect(
                version_id=amender_ver.id,
                source_akn_wid="art_1",
                target_frbr_uri=f"{target_uri}/eng@2021-01-01#art_1",
                target_akn_wid=None,
                akn_category="textual",
                akn_action="substitution",
                authority_uri=amender_law.frbr_work_uri,
            ),
            AmendmentEffect(
                version_id=amender_ver.id,
                source_akn_wid="art_1",
                target_frbr_uri=f"{target_uri}/eng@2021-01-01#art_2",
                target_akn_wid="art_2",
                akn_category="textual",
                akn_action="repeal",
                authority_uri=amender_law.frbr_work_uri,
            ),
            # Decoy with `X` where target_uri has `_`: fails if LIKE wildcards are unescaped.
            AmendmentEffect(
                version_id=amender_ver.id,
                source_akn_wid="art_1",
                target_frbr_uri=f"{decoy_uri}/eng@2020-01-01#art_1",
                target_akn_wid="art_1",
                akn_category="textual",
                akn_action="repeal",
                authority_uri=amender_law.frbr_work_uri,
            ),
            # Sibling work sharing the prefix without `/` boundary.
            AmendmentEffect(
                version_id=amender_ver.id,
                source_akn_wid="art_1",
                target_frbr_uri=f"{target_uri}0/eng@2020-01-01#art_1",
                target_akn_wid="art_1",
                akn_category="textual",
                akn_action="repeal",
                authority_uri=amender_law.frbr_work_uri,
            ),
        ]
    )
    await session.flush()

    history = await law_amendment_history(session, target_law.id)
    assert {e.target_frbr_uri for e in history} == {
        f"{target_uri}/eng@2020-01-01#art_1",
        f"{target_uri}/eng@2021-01-01#art_1",
        f"{target_uri}/eng@2021-01-01#art_2",
    }
    assert all(e.authority_title == amender_law.title for e in history)

    unit_history = await amendment_history(session, target_provs[0].id)
    assert {e.target_frbr_uri for e in unit_history} == {
        f"{target_uri}/eng@2020-01-01#art_1",
        f"{target_uri}/eng@2021-01-01#art_1",
    }


async def test_batched_embedding_upserts_chunk_and_update_on_conflict(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(embeddings_mod, "_UPSERT_BATCH_SIZE", 2)
    tag = uuid.uuid4().hex[:8]
    j = Jurisdiction(code=f"zb-{tag}", name="Batch", languages=["en"])
    session.add(j)
    await session.flush()

    _, version, provisions = await _make_law_with_provisions(
        session, jurisdiction=j, work_uri=f"/akn/zb/act/2026/{tag}", n=5
    )

    inserted = await embed_version_provisions(session, version.id, client=_FixedClient(0.1))
    assert inserted == 5
    updated = await embed_version_provisions(
        session, version.id, client=_FixedClient(0.5), missing_only=False
    )
    assert updated == 5
    pe_count = (
        await session.execute(
            select(func.count())
            .select_from(ProvisionEmbedding)
            .where(ProvisionEmbedding.version_id == version.id)
        )
    ).scalar_one()
    assert pe_count == 5

    items = [(p.akn_eid, "", p.text) for p in provisions]
    vecs = await embed_provisions_cached(session, version.id, items, client=_FixedClient(0.2))
    assert len(vecs) == 5
    changed = [(p.akn_eid, "", f"{p.text} v2") for p in provisions]
    vecs2 = await embed_provisions_cached(session, version.id, changed, client=_FixedClient(0.4))
    assert len(vecs2) == 5
    vue_count = (
        await session.execute(
            select(func.count())
            .select_from(VersionUnitEmbedding)
            .where(VersionUnitEmbedding.version_id == version.id)
        )
    ).scalar_one()
    assert vue_count == 5
