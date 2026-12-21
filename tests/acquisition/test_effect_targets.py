"""An incomplete UK Atom target must never resolve to a provision."""

from __future__ import annotations

import httpx
import pytest

from codify.acquisition.effects.types import FeedEffect
from codify.acquisition.effects.uk import UkEffectsAdapter

_PARENT = '<ukm:Section Ref="section-62"/>'


def _effect(pid: str, sections: str, label: str = "s. 62(3)") -> str:
    return f"""
    <ukm:Effect EffectId="{pid}" Type="inserted"
                AffectedProvisions="{label}" AffectingProvisions="{label}">
        <ukm:AffectedProvisions>{sections}</ukm:AffectedProvisions>
        <ukm:AffectingProvisions>{sections}</ukm:AffectingProvisions>
    </ukm:Effect>"""


async def _fetch(*effects: str) -> list[FeedEffect]:
    xml = f"""
    <feed xmlns:ukm="http://www.legislation.gov.uk/namespaces/metadata"
          xmlns:os="http://a9.com/-/spec/opensearch/1.1/">
        <os:totalResults>{len(effects)}</os:totalResults>
        {"".join(effects)}
    </feed>"""
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=xml))
    async with httpx.AsyncClient(transport=transport) as client:
        return (await UkEffectsAdapter(client).fetch("ukpga/2041/17")).effects


def _assert_unresolved(effect: FeedEffect) -> None:
    assert effect.affected_target is not None
    assert effect.affected_target.kind != "single"
    assert effect.affected_target.eid is None
    for locator in (effect.affected_provision, effect.affecting_provision):
        assert effect.affected_target.label in locator
        assert UkEffectsAdapter.target_eid(locator) is None


async def test_missing_section_preserves_the_publisher_ref_without_resolving_it() -> None:
    marked = '<ukm:Section Ref="section-62-3" Missing="true"/>'
    (effect,) = await _fetch(_effect("marked", _PARENT + marked))
    _assert_unresolved(effect)
    target = effect.affected_target
    assert target is not None
    assert target.label == "s. 62(3)"
    assert target.references == ("section-62", "section-62-3")
    assert target.reference_attributes[-1] == {"Ref": "section-62-3", "Missing": "true"}


@pytest.mark.parametrize(
    ("child", "ref"),
    [
        ("<ukm:Section/>", ""),
        ('<ukm:Section Ref=" "/>', ""),
        ('<ukm:SectionRange End="section-62-5"/>', ("", "section-62-5")),
        ('<ukm:SectionRange Start="section-62-3"/>', ("section-62-3", "")),
        ('<ukm:SectionRange Start="section-62-3" End=" "/>', ("section-62-3", "")),
    ],
)
async def test_incomplete_child_keeps_its_place_on_a_mixed_page(child, ref) -> None:
    valid = _PARENT + '<ukm:Section Ref="section-62-3" Missing="false"/>'
    broken, complete = await _fetch(_effect("broken", _PARENT + child), _effect("valid", valid))
    _assert_unresolved(broken)
    assert broken.affected_target.references == ("section-62", ref)
    assert complete.affected_target.eid == "section-62-3"
    assert complete.affected_provision == complete.affecting_provision == "#section-62-3"


async def test_unlabelled_incomplete_reference_differs_from_an_absent_provision() -> None:
    broken, absent = await _fetch(
        _effect("broken", "<ukm:Section/>", ""), _effect("absent", "", "")
    )
    _assert_unresolved(broken)
    assert broken.affected_provision == broken.affecting_provision == "unspecified"
    assert absent.affected_provision == absent.affecting_provision == ""


async def test_incomplete_reference_overrides_a_whole_work_label() -> None:
    (effect,) = await _fetch(_effect("empty", "<ukm:SectionRange/>", "Act"))
    _assert_unresolved(effect)
    assert effect.affected_target.kind == "unspecified"


@pytest.mark.parametrize("flag", ["MissingStart", "MissingEnd"])
async def test_range_keeps_endpoint_markers(flag: str) -> None:
    attrs = f'Start="section-62-3" End="section-62-5" {flag}="true" FoundEnd="section-62-4"'
    (effect,) = await _fetch(_effect("range", f"<ukm:SectionRange {attrs}/>"))
    _assert_unresolved(effect)
    target = effect.affected_target
    assert target.kind == "range"
    assert target.references == (("section-62-3", "section-62-5"),)
    assert target.reference_attributes[0][flag] == "true"
    assert target.reference_attributes[0]["FoundEnd"] == "section-62-4"


async def test_range_keeps_a_nested_missing_marker() -> None:
    span = (
        '<ukm:SectionRange Start="section-62" End="section-65">'
        '<ukm:Section Ref="section-65" Missing="1"/></ukm:SectionRange>'
    )
    (effect,) = await _fetch(_effect("nested", span))
    _assert_unresolved(effect)
    assert effect.affected_target.reference_attributes[-1] == {"Ref": "section-65", "Missing": "1"}


async def test_complete_lists_and_ranges_keep_their_scope() -> None:
    siblings = _PARENT + '<ukm:Section Ref="section-65"/>'
    span = '<ukm:SectionRange Start="section-62" End="section-65" MissingEnd="false"/>'
    listed, ranged = await _fetch(_effect("list", siblings), _effect("range", span))
    _assert_unresolved(listed)
    _assert_unresolved(ranged)
    assert listed.affected_target.kind == "list"
    assert listed.affected_target.references == ("section-62", "section-65")
    assert ranged.affected_target.kind == "range"
    assert ranged.affected_target.references == (("section-62", "section-65"),)
