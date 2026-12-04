"""UN adapters: General Assembly resolutions in AKN4UN and the Secretary-General's treaties."""

from __future__ import annotations

from codify.acquisition import register_adapter
from codify.acquisition.adapters.un.akn4un import UnGaResolutionsAcquirer, UnResolutionMissing
from codify.acquisition.adapters.un.english_pages import (
    AmbiguousEnglishBlocks,
    EnglishBlockNotFound,
    english_pages,
)
from codify.acquisition.adapters.un.treaties import UnTreatyAcquirer, UnTreatyMissing

register_adapter("un_akn4un", UnGaResolutionsAcquirer.from_config)
register_adapter("un_treaties", UnTreatyAcquirer.from_config)

__all__ = [
    "AmbiguousEnglishBlocks",
    "EnglishBlockNotFound",
    "UnGaResolutionsAcquirer",
    "UnResolutionMissing",
    "UnTreatyAcquirer",
    "UnTreatyMissing",
    "english_pages",
]
