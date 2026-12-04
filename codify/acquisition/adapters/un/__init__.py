"""UN adapters: `UnGaResolutionsAcquirer` for General Assembly resolutions in AKN4UN."""

from __future__ import annotations

from codify.acquisition import register_adapter
from codify.acquisition.adapters.un.akn4un import UnGaResolutionsAcquirer, UnResolutionMissing

register_adapter("un_akn4un", UnGaResolutionsAcquirer.from_config)

__all__ = ["UnGaResolutionsAcquirer", "UnResolutionMissing"]
