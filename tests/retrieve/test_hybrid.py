"""Hybrid retrieval orchestrator unit tests."""

from __future__ import annotations

import uuid
from typing import cast
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from codify.embed.client import EmbeddingClient
from codify.retrieve.hybrid import ProvisionMatch, retrieve
from codify.storage.versions import CurrentScope


@pytest.fixture
def mock_session() -> AsyncSession:
    return cast(AsyncSession, AsyncMock())


@pytest.fixture
def mock_client() -> EmbeddingClient:
    client = AsyncMock()
    client.embed_one = AsyncMock(return_value=[0.0] * 768)
    return cast(EmbeddingClient, client)


async def test_no_filter_raises(mock_session: AsyncMock, mock_client: AsyncMock) -> None:
    with pytest.raises(ValueError, match="exactly one"):
        await retrieve(mock_session, "q", embedding_client=mock_client)


async def test_two_filters_raises(mock_session: AsyncMock, mock_client: AsyncMock) -> None:
    with pytest.raises(ValueError, match="exactly one"):
        await retrieve(
            mock_session,
            "q",
            embedding_client=mock_client,
            version_id=uuid.uuid4(),
            jurisdiction_code="al",
        )


@patch("codify.retrieve.hybrid.hybrid_search", new_callable=AsyncMock)
async def test_version_id_passes_singleton_list(
    mock_hybrid: AsyncMock, mock_session: AsyncMock, mock_client: AsyncMock
) -> None:
    mock_hybrid.return_value = []
    vid = uuid.uuid4()
    await retrieve(mock_session, "q", embedding_client=mock_client, version_id=vid)
    assert mock_hybrid.await_args is not None
    assert mock_hybrid.await_args.kwargs["version_ids"] == [vid]


@patch("codify.retrieve.hybrid.latest_version_for_law", new_callable=AsyncMock)
@patch("codify.retrieve.hybrid.hybrid_search", new_callable=AsyncMock)
async def test_law_id_resolves_via_storage(
    mock_hybrid: AsyncMock,
    mock_latest: AsyncMock,
    mock_session: AsyncMock,
    mock_client: AsyncMock,
) -> None:
    resolved_vid = uuid.uuid4()
    mock_latest.return_value = type("V", (), {"id": resolved_vid})()
    mock_hybrid.return_value = []
    await retrieve(mock_session, "q", embedding_client=mock_client, law_id=uuid.uuid4())
    assert mock_hybrid.await_args is not None
    assert mock_hybrid.await_args.kwargs["version_ids"] == [resolved_vid]


@patch("codify.retrieve.hybrid.current_scope", new_callable=AsyncMock)
@patch("codify.retrieve.hybrid.hybrid_search", new_callable=AsyncMock)
async def test_jurisdiction_code_searches_its_current_versions(
    mock_hybrid: AsyncMock,
    mock_scope: AsyncMock,
    mock_session: AsyncMock,
    mock_client: AsyncMock,
) -> None:
    scope = CurrentScope(jurisdiction_ids=(uuid.uuid4(),))
    mock_scope.return_value = scope
    mock_hybrid.return_value = []
    await retrieve(
        mock_session, "q", embedding_client=mock_client, jurisdiction_code="al", doctype="act"
    )
    assert mock_scope.await_args is not None
    assert mock_scope.await_args.kwargs == {"jurisdictions": ("al",), "doctype": "act"}
    assert mock_hybrid.await_args is not None
    assert mock_hybrid.await_args.kwargs["version_ids"] == scope


@patch("codify.retrieve.hybrid.latest_versions_for_jurisdiction", new_callable=AsyncMock)
@patch("codify.retrieve.hybrid.hybrid_search", new_callable=AsyncMock)
async def test_a_preferred_language_resolves_ids(
    mock_hybrid: AsyncMock,
    mock_latest_juris: AsyncMock,
    mock_session: AsyncMock,
    mock_client: AsyncMock,
) -> None:
    vids = [uuid.uuid4(), uuid.uuid4()]
    mock_latest_juris.return_value = vids
    mock_hybrid.return_value = []
    await retrieve(
        mock_session, "q", embedding_client=mock_client, jurisdiction_code="al", language="eng"
    )
    assert mock_hybrid.await_args is not None
    assert mock_hybrid.await_args.kwargs["version_ids"] == vids
    assert mock_hybrid.await_args.kwargs["primary_doctypes"] == ()


@patch("codify.retrieve.hybrid.hybrid_search", new_callable=AsyncMock)
async def test_query_embedded_with_query_task(
    mock_hybrid: AsyncMock, mock_session: AsyncMock, mock_client: AsyncMock
) -> None:
    mock_hybrid.return_value = []
    await retrieve(
        mock_session, "trade secrets", embedding_client=mock_client, version_id=uuid.uuid4()
    )
    mock_client.embed_one.assert_awaited_once_with("trade secrets", task="query")


@patch("codify.retrieve.hybrid.hybrid_search", new_callable=AsyncMock)
async def test_projects_storage_rows_to_matches(
    mock_hybrid: AsyncMock, mock_session: AsyncMock, mock_client: AsyncMock
) -> None:
    pid_a, pid_b = uuid.uuid4(), uuid.uuid4()
    mock_hybrid.return_value = [
        (pid_a, "art_5", "Trade secrets shall...", 0.05),
        (pid_b, "art_6", "Confidentiality...", 0.03),
    ]
    matches = await retrieve(
        mock_session, "q", embedding_client=mock_client, version_id=uuid.uuid4()
    )
    assert matches == [
        ProvisionMatch(pid_a, 0.05, "Trade secrets shall...", "art_5"),
        ProvisionMatch(pid_b, 0.03, "Confidentiality...", "art_6"),
    ]


@patch("codify.retrieve.hybrid.current_scope", new_callable=AsyncMock)
async def test_empty_resolution_short_circuits_embedding(
    mock_scope: AsyncMock, mock_session: AsyncMock, mock_client: AsyncMock
) -> None:
    mock_scope.return_value = CurrentScope(jurisdiction_ids=())
    matches = await retrieve(
        mock_session, "q", embedding_client=mock_client, jurisdiction_code="zz"
    )
    assert matches == []
    mock_client.embed_one.assert_not_awaited()


def test_primary_pool_keeps_one_provision_per_law() -> None:
    from codify.storage.retrieval import _prefer_primary_laws

    ids = [uuid.uuid4() for _ in range(34)]
    laws = [uuid.uuid4() for _ in range(32)]
    primary = [(pid, "s", "primary", 0.05, law) for pid, law in zip(ids, [laws[0], *laws])]
    general = [(ids[-1], "s", "other", 0.07, laws[-1])]
    hits = _prefer_primary_laws(general, primary, 20)
    assert [row[0] for row in hits] == [ids[0], *ids[2:16], ids[-1], *ids[16:20]]


@pytest.mark.parametrize("enabled", [False, True])
async def test_indexed_classes_require_ranking_opt_in(
    mock_session: AsyncMock, mock_client: AsyncMock, enabled: bool
) -> None:
    from types import SimpleNamespace

    config = SimpleNamespace(primary_doctypes=["statute"], prefer_primary_laws=enabled)
    with (
        patch("codify.retrieve.hybrid.try_load_config", return_value=config),
        patch("codify.retrieve.hybrid.current_scope", new_callable=AsyncMock) as scope,
        patch("codify.retrieve.hybrid.hybrid_search", new_callable=AsyncMock) as search,
    ):
        scope.return_value = CurrentScope(jurisdiction_ids=(uuid.uuid4(),))
        search.return_value = []
        await retrieve(mock_session, "q", embedding_client=mock_client, jurisdiction_code="xa")
    assert search.await_args.kwargs["primary_doctypes"] == (("statute",) if enabled else ())


def test_general_provisions_fill_unused_slots() -> None:
    from codify.storage.retrieval import _prefer_primary_laws

    law = uuid.uuid4()
    general = [(uuid.uuid4(), "s", "body", 0.03, law) for _ in range(20)]
    assert _prefer_primary_laws(general, [], 20) == general
    assert _prefer_primary_laws(general, [general[-1]], 20) == [general[-1], *general[:-1]]


def test_general_matches_preserve_relevance_after_primary_slots() -> None:
    from codify.storage.retrieval import _prefer_primary_laws

    first, second = uuid.uuid4(), uuid.uuid4()
    general = [
        (uuid.uuid4(), "s", "body", score, law)
        for score, law in [(0.09, first), (0.08, first), (0.07, second)]
    ]
    primary = (uuid.uuid4(), "s", "primary", 0.06, second)
    assert _prefer_primary_laws(general, [], 2) == general[:2]
    assert _prefer_primary_laws(general, [primary], 3) == [primary, *general[:2]]
