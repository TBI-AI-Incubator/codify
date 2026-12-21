"""Configured terminology applies only to the selected language direction."""

from typing import Any

import pytest
from pydantic import ValidationError

from codify.jurisdictions import JurisdictionConfig, load_config
from codify.translate import PinnedTerm, translate_document, translate_title
from codify.translation_profiles import TranslationProfile, select_profile
from tests.translate.test_translate import _source_akn_xml, _StubLLM

_RULE = "Retain the printed spelling of office names."
_PROFILE = {
    "source_language": "en",
    "target_language": "French",
    "guidance": _RULE,
    "glossary": [
        {"source": "Act", "target": "loi"},
        {"source": "person", "target": "default-person"},
        {"source": "missing", "target": "unrelated-term"},
    ],
}


def _config(*profiles: dict[str, Any]) -> JurisdictionConfig:
    return JurisdictionConfig.model_validate(
        {**load_config("xa").model_dump(), "translation_profiles": profiles}
    )


def test_normalised_language_pair() -> None:
    assert load_config("xa").translation_profiles == []
    profiles = _config(_PROFILE).translation_profiles
    assert select_profile(profiles, "en-GB", "fra") == profiles[0]
    assert select_profile(profiles, "fra", "eng") is None
    assert select_profile(profiles, "ara", "fra") is None
    assert select_profile(profiles, None, "fra") is None
    assert select_profile(profiles, "not a language", "fra") is None
    with pytest.raises(ValidationError, match="duplicate translation"):
        _config(_PROFILE, {**_PROFILE, "source_language": "eng", "target_language": "fr"})


@pytest.mark.parametrize(
    "change",
    [
        {"source_language": " "},
        {"target_language": "bad language"},
        {"target_language": "eng"},
        {"guidence": "typo"},
        {"guidance": " ", "glossary": []},
        {"glossary": [{"source": "x", "target": " "}]},
        {"glossary": [{"source": "ـ", "target": "x"}]},
        {"glossary": [{"source": "مَكتب", "target": "x"}, {"source": "مكتب", "target": "y"}]},
    ],
)
def test_profile_validation(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _config({**_PROFILE, **change})


class _RecordingLLM(_StubLLM):
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def chat_schema_stream(self, prompt: str, schema: Any, **kw: Any) -> Any:
        self.calls.append(("notes", prompt))
        return await super().chat_schema_stream(prompt, schema, **kw)

    async def chat_schema(self, prompt: str, schema: Any, **kw: Any) -> Any:
        self.calls.append(("body", prompt))
        return await super().chat_schema(prompt, schema, **kw)

    async def chat(self, prompt: str, **kw: Any) -> str:
        self.calls.append(("flat", prompt))
        return "[[1]] Une loi"


@pytest.mark.asyncio
async def test_import_overrides_matching_default_in_notes_and_prose() -> None:
    llm = _RecordingLLM()
    profiles = _config(_PROFILE).translation_profiles
    result = await translate_document(
        _source_akn_xml(),
        source_language="eng",
        target_language="French",
        translation_profiles=profiles,
        pinned_terms=[PinnedTerm("PERSON", "personne", origin="editor")],
        llm=llm,
    )
    assert {kind for kind, _ in llm.calls} == {"flat", "notes", "body"}
    for _, prompt in llm.calls:
        assert _RULE in prompt
        assert "Act → loi" in prompt and "PERSON → personne" in prompt
        assert "unrelated-term" not in prompt and "default-person" not in prompt
    assert result.notes["translation_profile"]["sha256"] == profiles[0].digest()
    assert [t["origin_label"] for t in result.notes["defined_terms"]] == ["editor", "jurisdiction"]


@pytest.mark.asyncio
async def test_unmatched_pair_keeps_prompts_identical() -> None:
    plain, other = _RecordingLLM(), _RecordingLLM()
    for llm, profiles in [(plain, []), (other, _config(_PROFILE).translation_profiles)]:
        result = await translate_document(
            _source_akn_xml(),
            source_language="eng",
            target_language="German",
            translation_profiles=profiles,
            llm=llm,
        )
        assert "translation_profile" not in result.notes
    assert plain.calls == other.calls


@pytest.mark.asyncio
async def test_title_context_matches_just_the_title() -> None:
    profile = TranslationProfile.model_validate(_PROFILE)
    result = await translate_document(
        _source_akn_xml(),
        source_title="An Act",
        source_language="en",
        target_language="French",
        translation_profiles=[profile],
        llm=_StubLLM(),
    )
    llm = _RecordingLLM()
    await translate_title("An Act", target_language="French", llm=llm, context=result.title_context)
    prompt = llm.calls[0][1]
    assert _RULE in prompt and "Act → loi" in prompt and "default-person" not in prompt
    assert prompt.endswith("Title to translate:\nAn Act")
