"""Translation defaults for one direction in a jurisdiction's config.json."""

from __future__ import annotations

import hashlib
import unicodedata
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from codify.lang import to_iso639_3


def normalise_term(text: str) -> str:
    """Use the same equivalence for configuration, matching and precedence."""
    folded = unicodedata.normalize("NFKC", text).casefold().replace("i\u0307", "i")
    kept = (c for c in folded if not (0x64B <= ord(c) <= 0x65F or ord(c) in (0x670, 0x640)))
    return " ".join("".join(kept).split())


class GlossaryEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source: str = Field(min_length=1, max_length=256)
    target: str = Field(min_length=1, max_length=256)
    note: str = Field(default="", max_length=512)

    @field_validator("source", "target")
    @classmethod
    def validate_phrase(cls, value: str) -> str:
        if not normalise_term(value):
            raise ValueError("expected a non-empty phrase")
        return value


class TranslationProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source_language: str
    target_language: str
    guidance: str = Field(default="", max_length=4000)
    glossary: list[GlossaryEntry] = Field(default_factory=list)

    @field_validator("source_language", "target_language")
    @classmethod
    def canonical_language(cls, value: str) -> str:
        language = to_iso639_3(value)
        if not language:
            raise ValueError("language is required")
        return language

    @model_validator(mode="after")
    def validate_profile(self) -> TranslationProfile:
        if self.source_language == self.target_language:
            raise ValueError("expected two different languages")
        if not self.guidance and not self.glossary:
            raise ValueError("supply guidance or a glossary")
        if len({normalise_term(t.source) for t in self.glossary}) != len(self.glossary):
            raise ValueError("duplicate glossary source")
        return self

    def digest(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()


def select_profile(
    profiles: Sequence[TranslationProfile], source_language: str | None, target_language: str
) -> TranslationProfile | None:
    """Do not guess the source language from the jurisdiction or the script."""
    if not profiles or not source_language:
        return None
    try:
        pair = to_iso639_3(source_language), to_iso639_3(target_language)
    except ValueError:
        return None
    return next((p for p in profiles if (p.source_language, p.target_language) == pair), None)
