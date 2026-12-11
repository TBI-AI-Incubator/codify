"""Core corpus allocation and standalone configuration."""

import os
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from codify.storage.models import Corpus


async def create_corpus(session: AsyncSession) -> UUID:
    corpus = Corpus()
    session.add(corpus)
    await session.flush()
    return corpus.id


def configured_corpus() -> UUID:
    """Return the corpus explicitly selected by the standalone operator."""
    return UUID(os.environ["CODIFY_CORPUS_ID"])
