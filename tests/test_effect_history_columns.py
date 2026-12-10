from sqlalchemy import inspect

from codify.storage.models import AmendmentEffect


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
