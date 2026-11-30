from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from codify.storage.models import Version
from codify.storage.versions import version_as_at


class _Result:
    def __init__(self, value: Version) -> None:
        self.value = value

    def scalar_one_or_none(self) -> Version:
        return self.value


class _Session:
    def __init__(self, version: Version) -> None:
        self.version = version
        self.statement = ""
        self.params: dict[str, Any] = {}

    async def execute(self, statement: Any, params: dict[str, Any]) -> _Result:
        self.statement = str(statement)
        self.params = params
        return _Result(self.version)


async def test_version_as_at_uses_a_bounded_date_and_optional_language() -> None:
    law_id = uuid.uuid4()
    version = Version(
        law_id=law_id,
        expression_uri="/akn/eu/act/reg/2023/956/eng@2025-09-30",
        language="eng",
        expression_date=date(2025, 9, 30),
        akn_xml="<akomaNtoso/>",
    )
    session: Any = _Session(version)

    selected = await version_as_at(session, law_id, date(2025, 10, 20), language="eng")

    assert selected is version
    assert session.params == {
        "law_id": law_id,
        "as_at": date(2025, 10, 20),
        "language": "eng",
    }
    assert "c.expression_date <= :as_at" in session.statement
    assert "c.language = :language" in session.statement
