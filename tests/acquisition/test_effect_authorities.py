"""Source references for the UK publisher's in-force dates and savings."""

from datetime import date

import httpx
import pytest

from codify.acquisition.effects.types import FeedEffect
from codify.acquisition.effects.uk import UkEffectsAdapter


async def _fetch(references: str) -> FeedEffect:
    page = f"""
    <feed xmlns:ukm="http://www.legislation.gov.uk/namespaces/metadata"
          xmlns:os="http://a9.com/-/spec/opensearch/1.1/">
      <os:totalResults>1</os:totalResults>
      <entry><content><ukm:Effect EffectId="key-test" Type="inserted" Created="2040-01-01">
        <ukm:AffectingProvisions><ukm:Section Ref="section-9"/></ukm:AffectingProvisions>
        <ukm:InForceDates>
          <ukm:InForce Date="2040-06-01" Qualification="remaining purposes"/>
          <ukm:InForce Date="2040-03-01" Qualification="licences"/>
        </ukm:InForceDates>
        {references}
      </ukm:Effect></content></entry>
    </feed>"""
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text=page))
    async with httpx.AsyncClient(transport=transport) as client:
        (effect,) = (await UkEffectsAdapter(client).fetch("ukpga/2040/99")).effects
    return effect


_TIMINGS = {
    "Created": "2040-01-01",
    "InForce": [
        {"Date": "2040-06-01", "Qualification": "remaining purposes"},
        {"Date": "2040-03-01", "Qualification": "licences"},
    ],
}


@pytest.mark.parametrize("references", ["", "<ukm:CommencementAuthority/><ukm:Savings/>"])
async def test_absent_references_leave_timing_metadata_unchanged(references: str) -> None:
    effect = await _fetch(references)
    assert effect.publisher_dates == _TIMINGS


async def test_authorities_and_savings_keep_order_independent_of_split_dates() -> None:
    effect = await _fetch("""
        <ukm:CommencementAuthority>
          <ukm:Section Ref="article-3" URI="https://example.org/a" Extent="W.">art. 3</ukm:Section>
          <ukm:SectionRange Start="article-5" End="article-7" Qualification="in part"/>
        </ukm:CommencementAuthority>
        <ukm:CommencementAuthority><ukm:Section Ref="article-2"/></ukm:CommencementAuthority>
        <ukm:Savings>
          <ukm:Section Ref="schedule-2-paragraph-7" URI="https://example.org/b"/>
          <ukm:Section Missing="true">transitional provision</ukm:Section>
        </ukm:Savings>
    """)
    assert effect.in_force_date == date(2040, 3, 1)
    assert effect.publisher_dates == {
        **_TIMINGS,
        "CommencementAuthority": [
            {"Ref": "article-3", "URI": "https://example.org/a", "Extent": "W.", "#text": "art. 3"},
            {"Start": "article-5", "End": "article-7", "Qualification": "in part"},
            {"Ref": "article-2"},
        ],
        "Savings": [
            {"Ref": "schedule-2-paragraph-7", "URI": "https://example.org/b"},
            {"Missing": "true", "#text": "transitional provision"},
        ],
    }


async def test_nested_range_sections_stay_together_without_guessing_endpoints() -> None:
    effect = await _fetch("""
        <ukm:Savings>
          <ukm:SectionRange Start="section-4" End="section-6">
            <ukm:Section Ref="section-4" URI="https://example.org/c">s. 4</ukm:Section> to
            <ukm:Section Ref="section-6" Missing="true">s. 6</ukm:Section>
          </ukm:SectionRange>
          <ukm:SectionRange><ukm:Section Ref="section-8"/></ukm:SectionRange>
          <ukm:SectionRange>
            <ukm:Section Ref="section-9"/>
            <ukm:Section Ref="section-11"/>
            <ukm:Section Ref="section-12"/>
          </ukm:SectionRange>
        </ukm:Savings>
    """)
    assert effect.publisher_dates == {
        **_TIMINGS,
        "Savings": [
            {
                "Start": "section-4",
                "End": "section-6",
                "Section[0].Ref": "section-4",
                "Section[0].URI": "https://example.org/c",
                "Section[0].#text": "s. 4",
                "Section[1].Ref": "section-6",
                "Section[1].Missing": "true",
                "Section[1].#text": "s. 6",
            },
            {"Section[0].Ref": "section-8"},
            {
                "Section[0].Ref": "section-9",
                "Section[1].Ref": "section-11",
                "Section[2].Ref": "section-12",
            },
        ],
    }
