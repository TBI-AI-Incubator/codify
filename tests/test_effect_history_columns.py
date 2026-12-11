import uuid
from datetime import date

import pytest
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from codify.akn.io import parse_akn
from codify.pipeline.enrich.bluebell import parse_to_akn
from codify.storage.corpora import configured_corpus
from codify.storage.graph import publisher_effects_on_date
from codify.storage.models import AmendmentEffect
from codify.storage.repository import save_document
from codify.testing import postgres_url


def test_publisher_history_columns_are_optional() -> None:
    columns = inspect(AmendmentEffect).columns
    for name in (
        "work_uri",
        "extent",
        "prospective",
        "raw_type",
        "publisher_dates",
        "affected_target",
    ):
        assert columns[name].nullable
        assert columns[name].server_default is None


@pytest.mark.integration
@pytest.mark.parametrize("legacy_target", [None, "", "#art_1", "/eng@2020-01-01/main#art_1"])
async def test_date_lookup_uses_the_affected_work(legacy_target: str | None) -> None:
    engine = create_async_engine(postgres_url())
    try:
        async with AsyncSession(engine) as session:
            work = f"/akn/xu/act/2020/{uuid.uuid4().hex}"
            xml = parse_to_akn(
                "BODY\n  ARTICLE 1\n    Text.",
                country="xu",
                doctype="act",
                number=uuid.uuid4().hex,
                date="2020-01-01",
            )
            version = await save_document(
                session,
                parse_akn(xml),
                corpus_id=configured_corpus(),
                jurisdiction_code="xu",
                law_title="Source",
                akn_xml=xml,
            )
            row = AmendmentEffect(
                version_id=version,
                source_akn_wid="art_1",
                target_frbr_uri=work + (legacy_target or ""),
                work_uri=work if legacy_target is None else None,
                akn_action="insertion",
                akn_category="textual",
                publisher_effect_id="example",
                publisher_dates={"InForce": [{"Date": "2022-05-01"}]}
                if legacy_target is None
                else None,
                in_force_date=date(2022, 5, 1) if legacy_target is not None else None,
            )
            session.add(row)
            await session.flush()
            assert await publisher_effects_on_date(session, work, date(2022, 5, 1)) == [row]
    finally:
        await engine.dispose()
