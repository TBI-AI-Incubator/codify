"""Work and expression citations in corrected, translated and historic text."""

from collections.abc import AsyncIterator
from datetime import date
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from codify.akn import Document, Paragraph
from codify.storage.corpora import DEFAULT_CORPUS_ID, _create_corpus
from codify.storage.models import CrossReference, Law, Provision, RegistryWork, Version
from codify.storage.repository import save_document
from codify.storage.resolve_refs import RESOLVER_VERSION, resolve_references_for_version
from codify.testing import postgres_url

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(postgres_url())
    async with AsyncSession(engine) as s:
        yield s
        await s.rollback()
    await engine.dispose()


async def _edition(
    session: AsyncSession,
    work: str,
    stamp: str = "2020-01-01",
    *,
    parent: UUID | None = None,
    language: str = "eng",
    corpus: UUID = DEFAULT_CORPUS_ID,
    xml: str = "",
) -> dict[str, Provision]:
    # The correction changes the expression URI but keeps the legal date.
    doc = Document(
        frbr_work_uri=work,
        frbr_expression_uri=f"{work}/{language}" + (f"@{stamp}" if stamp else ""),
        language=language,
        expression_date=date(2020, 1, 1),
        body=[
            Paragraph(
                akn_eid=f"art_{i}",
                akn_type="paragraph",
                position=i,
                text=f"Article {i} in {stamp}.",
            )
            for i in range(1, 3 if parent else 2)
        ],
    )
    version = await save_document(
        session,
        doc,
        corpus_id=corpus,
        jurisdiction_code="xa",
        law_title="Sample",
        akn_xml=xml,
        parent_version_id=parent,
        year=2020,
    )
    rows = await session.scalars(select(Provision).where(Provision.version_id == version))
    return {p.akn_eid: p for p in rows}


def _link(
    session: AsyncSession, source: Provision, uri: str, *, origin: str = "href"
) -> CrossReference:
    link = CrossReference(
        source_provision_id=source.id,
        target_uri=uri,
        ref_type="citation",
        edge_class="freetext_reference",
        resolution_origin=origin,
    )
    session.add(link)
    return link


async def test_qualified_self_links_follow_the_citing_edition(session: AsyncSession) -> None:
    work = f"/akn/xa/act/2020/{uuid4().hex}"
    root = (await _edition(session, work))["art_1"]
    child = await _edition(session, work, "2022-01-01", parent=root.version_id)
    current = await _edition(session, work, "2023-01-01", parent=child["art_1"].version_id)
    translated = await _edition(
        session, work, "2024-01-01", parent=current["art_1"].version_id, language="fra"
    )
    for rows in ({"art_1": root}, child, current, translated):
        source = rows["art_1"]
        links = [_link(session, source, f"{work}#{eid}") for eid in rows]
        explicit = _link(session, source, f"{work}/eng@2020-01-01#art_1")
        await resolve_references_for_version(session, source.version_id)
        assert explicit.target_provision_id == root.id
        assert [ref.target_provision_id for ref in links] == [p.id for p in rows.values()]
        assert (await resolve_references_for_version(session, source.version_id)).examined == 0


async def test_external_work_follows_source_but_named_expression_stays_pinned(
    session: AsyncSession,
) -> None:
    work = f"/akn/xa/act/2020/{uuid4().hex}"
    root = (await _edition(session, work))["art_1"]
    child = await _edition(session, work, "2021-01-01T10:00:00Z", parent=root.version_id)
    current = await _edition(session, work, "2022-01-01", parent=child["art_1"].version_id)
    await _edition(session, work, "2023-01-01", parent=current["art_1"].version_id, language="fra")
    source = (await _edition(session, f"/akn/xa/act/2020/{uuid4().hex}"))["art_1"]
    stale = _link(session, source, f"{work}#art_1")
    stale.resolver_version = 3
    stale.target_provision_id = root.id
    new = _link(session, source, f"{work}/main#art_2")
    alias = _link(session, source, work.replace("/2020/", "/2020-01-01/") + "#art_2")
    historic = _link(session, source, f"{work}/eng@2020-01-01#art_1")
    dated = _link(session, source, f"{work}/eng@2021-01-01T10:00:00Z#art_2")
    main = _link(session, source, f"{work}/eng@2020-01-01/!main#art_1")
    absent_unit = _link(session, source, f"{work}/eng@2020-01-01#art_2")
    missing = _link(session, source, f"{work}/eng@2019-01-01#art_1")
    unconfirmed = _link(session, source, f"{work}#art_2", origin="text")
    await resolve_references_for_version(session, source.version_id)
    assert stale.target_provision_id == current["art_1"].id
    assert stale.resolver_version == RESOLVER_VERSION
    assert new.target_provision_id == alias.target_provision_id == current["art_2"].id
    assert historic.target_provision_id == main.target_provision_id == root.id
    assert dated.target_provision_id == child["art_2"].id
    for ref in (missing, unconfirmed, absent_unit):
        assert ref.target_provision_id is ref.target_law_id is None


async def test_a_held_uri_in_another_corpus_cannot_answer(session: AsyncSession) -> None:
    work = f"/akn/xa/act/2020/{uuid4().hex}"
    await _edition(session, work)
    corpus = await _create_corpus(session)
    source = (await _edition(session, f"/akn/xa/act/2020/{uuid4().hex}", corpus=corpus))["art_1"]
    links = [
        _link(session, source, uri) for uri in (f"{work}#art_1", f"{work}/eng@2020-01-01#art_1")
    ]
    await resolve_references_for_version(session, source.version_id)
    for ref in links:
        assert ref.target_provision_id is ref.target_law_id is None
    local = await _edition(session, work, corpus=corpus)
    await resolve_references_for_version(session, source.version_id)
    assert all(ref.target_provision_id == local["art_1"].id for ref in links)


async def test_publisher_citation_uses_the_wording_held_on_its_date(session: AsyncSession) -> None:
    from codify.storage.resolve_refs import _law_version_in_force, _LawCache

    work = f"/akn/xa/act/2020/{uuid4().hex}"
    root = (await _edition(session, work))["art_1"]
    child = (await _edition(session, work, "2023-01-01", parent=root.version_id))["art_1"]
    cache = _LawCache()
    for day, expected in (
        (date(2019, 1, 1), None),
        (date(2021, 1, 1), root.version_id),
        (date(2023, 1, 1), child.version_id),
    ):
        hit = await _law_version_in_force(session, cache, work, day)
        assert hit is not None and hit[1] == expected


async def test_registry_points_to_the_local_copy_of_a_shared_work(session: AsyncSession) -> None:
    work = f"/akn/xa/act/2020/{uuid4().hex}"
    registered = await _edition(session, work)
    law = (
        await session.execute(
            select(Law)
            .join(Version, Law.id == Version.law_id)
            .where(Version.id == registered["art_1"].version_id)
        )
    ).scalar_one()
    key = uuid4().hex
    session.add(
        RegistryWork(
            jurisdiction_id=law.jurisdiction_id,
            external_id=key,
            ref=key,
            title="Shared",
            law_id=law.id,
        )
    )
    corpus = await _create_corpus(session)
    source = (await _edition(session, f"/akn/xa/act/2020/{uuid4().hex}", corpus=corpus))["art_1"]
    link = _link(session, source, f"/go/{key}")
    await resolve_references_for_version(session, source.version_id)
    assert link.target_law_id is None

    local = await _edition(session, work, corpus=corpus)
    await resolve_references_for_version(session, source.version_id)
    expected = await session.scalar(
        select(Version.law_id).where(Version.id == local["art_1"].version_id)
    )
    assert expected is not None and expected != law.id
    assert link.target_law_id == expected


async def test_named_fragment_uses_the_enclosing_row_of_that_edition(session: AsyncSession) -> None:
    work = f"/akn/xa/act/2020/{uuid4().hex}"
    xml = """<akomaNtoso xmlns="http://docs.oasis-open.org/legaldocml/ns/akn/3.0">
        <act><body><paragraph eId="art_1"><content><p eId="detail">Text.</p></content>
        </paragraph></body></act></akomaNtoso>"""
    root = (await _edition(session, work, xml=xml))["art_1"]
    child = (await _edition(session, work, "2023-01-01", parent=root.version_id, xml=xml))["art_1"]
    historical = _link(session, child, f"{work}/eng@2020-01-01#detail")
    current = _link(session, child, f"{work}#detail")
    missing = _link(session, child, f"{work}/eng@2020-01-01#absent")
    stats = await resolve_references_for_version(session, child.version_id)
    assert historical.target_provision_id == root.id
    assert current.target_provision_id == child.id
    assert missing.target_provision_id is missing.target_law_id is None
    assert stats.resolved_enclosing == 2


async def test_undated_expression_is_a_pin_even_in_a_later_self_link(session: AsyncSession) -> None:
    work = f"/akn/xa/act/2020/{uuid4().hex}"
    root = (await _edition(session, work, ""))["art_1"]
    child = (await _edition(session, work, "2023-01-01", parent=root.version_id))["art_1"]
    historic = _link(session, child, f"{work}/eng#art_1")
    missing = _link(session, child, f"{work}/eng#art_2")
    await resolve_references_for_version(session, child.version_id)
    assert historic.target_provision_id == root.id
    assert missing.target_provision_id is missing.target_law_id is None


async def test_publisher_link_follows_the_citing_wording_date(session: AsyncSession) -> None:
    from codify.storage.official_sources import upsert_official_ids, write_official_anchors

    work = f"/akn/xa/act/2020/{uuid4().hex}"
    target = (await _edition(session, work))["art_1"]
    revised = (await _edition(session, work, "2022-01-01", parent=target.version_id))["art_2"]
    key = str(uuid4().int)[:12]
    await upsert_official_ids(session, "riigi-teataja", [(key, work, "redaction")])
    await write_official_anchors(session, target.version_id, {"art_1": "para1"})
    await write_official_anchors(session, revised.version_id, {"art_2": "para1"})
    source_work = f"/akn/xa/act/2020/{uuid4().hex}"
    source = (await _edition(session, source_work))["art_1"]
    child = (await _edition(session, source_work, "2023-01-01", parent=source.version_id))["art_1"]
    for citing, expected in ((source, target), (child, revised)):
        link = _link(session, citing, f"https://www.riigiteataja.ee/akt/{key}#para1")
        await resolve_references_for_version(session, citing.version_id)
        assert link.target_provision_id == expected.id


@pytest.mark.parametrize("older", ["2022-01-01", "2023-01-01T09:00:00Z"])
async def test_work_links_order_corrections_by_wording_even_when_backfilled(
    session: AsyncSession, older: str
) -> None:
    work = f"/akn/xa/act/2020/{uuid4().hex}"
    root = (await _edition(session, work))["art_1"]
    latest = await _edition(session, work, "2023-01-01T10:00:00Z", parent=root.version_id)
    backfill = await _edition(session, work, older, parent=root.version_id)
    source = (await _edition(session, f"/akn/xa/act/2020/{uuid4().hex}"))["art_1"]
    direct = _link(session, source, f"{work}#art_1")
    alias = _link(session, source, work.replace("/2020/", "/2020-01-01/") + "#art_2")
    pinned = _link(session, source, f"{work}/eng@{older}#art_1")
    await resolve_references_for_version(session, source.version_id)
    assert direct.target_provision_id == latest["art_1"].id
    assert alias.target_provision_id == latest["art_2"].id
    assert pinned.target_provision_id == backfill["art_1"].id


async def test_number_lookup_counts_works_not_corrections(session: AsyncSession) -> None:
    from codify.storage.resolve_refs import _law_by_number, _LawCache

    number = str(uuid4().int)[:12]
    work = f"/akn/xa/act/2020/{number}"
    root = (await _edition(session, work))["art_1"]
    await _edition(session, work, "2023-01-01", parent=root.version_id)
    await _edition(session, work, "2022-01-01", parent=root.version_id)
    await _edition(session, work, corpus=await _create_corpus(session))
    law_id = await session.scalar(select(Version.law_id).where(Version.id == root.version_id))
    assert await _law_by_number(session, _LawCache(), "/akn/xa/act", number) == [law_id]
    await _edition(session, f"/akn/xa/act/2021/{number}")
    assert len(await _law_by_number(session, _LawCache(), "/akn/xa/act", number)) == 2
