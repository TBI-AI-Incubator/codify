from __future__ import annotations

import uuid
from datetime import date

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from codify.storage.models import Version
from codify.storage.versions import version_as_at
from tests.storage.test_current_versions import _save
from tests.storage.test_current_versions import factory as factory
from tests.storage.test_current_versions import session as session

pytestmark = pytest.mark.integration


async def test_version_as_at_selects_language_within_date(session: AsyncSession) -> None:
    number = uuid.uuid4().hex
    first = await _save(session, "xa", number, "2020-01-01")
    translation = await _save(session, "xa", number, "2021-01-01", language="fra", parent=first)
    base = await _save(session, "xa", number, "2022-01-01")
    await _save(session, "xa", number, "2024-01-01", language="fra", parent=base)
    original = await session.get(Version, first)
    assert original is not None
    law = original.law_id
    assert await version_as_at(session, law, date(2019, 1, 1)) is None
    for language, expected in [(None, base), ("deu", base), ("fra", translation)]:
        selected = await version_as_at(session, law, date(2023, 1, 1), language=language)
        assert selected is not None and selected.id == expected
