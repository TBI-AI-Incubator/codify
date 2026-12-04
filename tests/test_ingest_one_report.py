"""What `ingest-one` tells the person running it: pages dropped with nothing to retry
them, and the identity ingest would file the document under."""

from __future__ import annotations

from codify.cli import _resolved_identity, _unreadable_warning


def test_no_warning_when_every_page_was_read() -> None:
    assert _unreadable_warning({}, None) is None


def test_no_warning_when_a_fallback_model_was_set() -> None:
    assert _unreadable_warning({9: "content_filter"}, "provider/fallback") is None


def test_unread_pages_without_a_fallback_name_the_pages_and_the_remedy() -> None:
    line = _unreadable_warning({62: "content_filter", 9: "content_filter"}, None)
    assert line is not None
    assert "2 page(s)" in line
    assert "9, 62" in line
    assert "--fallback-model" in line
    assert "LLM_CONTENT_FILTER_FALLBACK_MODEL" in line


def test_the_identity_carries_the_year_and_number_in_the_work_uri() -> None:
    identity = _resolved_identity(
        {"title": "The Invented Act", "number": "7", "year": "1992", "date": "1992-03-04"},
        "gb",
        b"",
        "invented-act",
    )
    assert identity is not None
    assert identity["number"] == "7"
    assert identity["year"] == "1992"
    assert identity["work_uri"].startswith("/akn/gb/")
    assert identity["work_uri"].endswith("/1992/7")


def test_an_unresolvable_identity_is_none_not_an_error() -> None:
    assert _resolved_identity({}, "no-such-jurisdiction", b"", "x") is None
