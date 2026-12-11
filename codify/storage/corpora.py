"""Core corpus allocation and standalone configuration."""

import logging
import os
from functools import cache
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from codify.storage.models import Corpus

DEFAULT_CORPUS_ID = UUID("00000000-0000-4000-8000-000000000001")


async def _create_corpus(session: AsyncSession) -> UUID:
    corpus = Corpus()
    session.add(corpus)
    await session.flush()
    return corpus.id


@cache
def _default_corpus() -> UUID:
    logging.getLogger(__name__).warning(
        "CODIFY_CORPUS_ID is unset; using default corpus %s", DEFAULT_CORPUS_ID
    )
    return DEFAULT_CORPUS_ID


def configured_corpus() -> UUID:
    """Select the configured standalone corpus, falling back to the migration default."""
    value = os.environ.get("CODIFY_CORPUS_ID")
    return UUID(value) if value is not None else _default_corpus()
