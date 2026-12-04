"""What `ingest-one` tells the person running it: pages dropped with nothing to retry
them, and the identity ingest would file the document under."""

from __future__ import annotations

import pytest

from codify.cli import _findings_for_grade, _resolved_identity, _unreadable_warning


def test_no_warning_when_every_page_was_read() -> None:
    assert _unreadable_warning({}, None) is None


def test_no_warning_when_a_fallback_model_was_set() -> None:
    assert _unreadable_warning({9: "content_filter"}, "provider/fallback") is None


def test_an_empty_read_is_not_offered_a_retry_the_client_would_not_make() -> None:
    """Only a content-filter refusal reaches the fallback model."""
    assert _unreadable_warning({4: "empty_read"}, None) is None
    line = _unreadable_warning({4: "empty_read", 9: "content_filter"}, None)
    assert line is not None
    assert "1 page(s)" in line
    assert "(9)" in line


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
        "The Invented Act. Article 1.",
    )
    assert identity is not None
    assert identity["number"] == "7"
    assert identity["year"] == "1992"
    assert identity["work_uri"].startswith("/akn/gb/")
    assert identity["work_uri"].endswith("/1992/7")


def test_an_unresolvable_identity_is_none_not_an_error() -> None:
    assert _resolved_identity({}, "no-such-jurisdiction", b"", "x", "") is None


def test_the_extracted_text_reaches_classification(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ingest classifies on the extracted text, so a class or date that depends on it must
    resolve the same in the manifest as it will on ingest."""
    import codify.pipeline.stages as stages

    seen: dict[str, object] = {}
    real = stages.resolve_descriptors

    def spy(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        seen.update(kwargs)
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(stages, "resolve_descriptors", spy)
    _resolved_identity({"title": "T", "number": "7", "year": "1992"}, "gb", b"raw", "t", "TEXT")
    assert seen["classification_text"] == "TEXT"
    assert seen["source_bytes"] == b"raw"


_URI_FINDING = {"check": "uncitable_work_uri", "severity": "warning"}
_OTHER = {"check": "empty_article", "severity": "warning"}


def test_the_clis_own_uri_finding_is_not_graded_when_the_identity_is_citable() -> None:
    identity = {"doctype": "act", "number": "7", "year": "1992", "work_uri": "/akn/gb/act/1992/7"}
    assert _findings_for_grade([_URI_FINDING, _OTHER], identity) == [_OTHER]


def test_the_uri_finding_stays_when_no_identity_resolved() -> None:
    assert _findings_for_grade([_URI_FINDING, _OTHER], None) == [_URI_FINDING, _OTHER]


def test_the_uri_finding_stays_when_the_identity_is_only_a_draft() -> None:
    draft = {
        "doctype": "act",
        "number": "draft-abc",
        "year": "0001",
        "work_uri": "/akn/gb/act/0001/draft-abc",
    }
    assert _findings_for_grade([_URI_FINDING, _OTHER], draft) == [_URI_FINDING, _OTHER]
