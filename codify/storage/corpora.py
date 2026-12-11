"""Core corpus allocation."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from codify.storage.models import DEFAULT_CORPUS_ID as DEFAULT_CORPUS_ID
from codify.storage.models import Corpus


async def _create_corpus(session: AsyncSession) -> UUID:
    corpus = Corpus()
    session.add(corpus)
    await session.flush()
    return corpus.id
