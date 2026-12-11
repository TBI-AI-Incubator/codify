"""UK Atom effects and the legacy CSV reader."""

from __future__ import annotations

from datetime import date

import httpx
import pytest

from codify.acquisition.effects import FeedTruncated
from codify.acquisition.effects.types import EffectsAdapter
from codify.acquisition.effects.uk import (
    RESULTS_CAP,
    UkEffectsAdapter,
    compare_version_dates,
    crosswalk,
    effects_csv_url,
    narrows,
    parse_effects_csv,
    parse_inforce_feed,
    version_dates,
)

_HEAD = (
    "ID,Affected Legislation,Affected Provision(s),Type of Effect,"
    "Affecting Legislation,Affecting Provision,IF Date,Amendment applied to Database\n"
)
_ROW = '"abc123","2018 c. 012","s. 5","words substituted","2020 c. 001","s. 3","","Y"\n'


def test_the_sidecar_dates_the_row() -> None:
    result = parse_effects_csv(_HEAD + _ROW, {"abc123": "2021-06-01"})
    assert result.effects[0].in_force_date == date(2021, 6, 1)
    assert result.dated == 1


def test_the_live_export_id_joins_the_sidecar() -> None:
    """The export writes ids as `key-<hex>` and the feed's dates are keyed bare."""
    head = (
        "ID,Affected Legislation,Affected Provision(s),Type of Effect,Affected Extent,"
        "Affecting Extent,Affecting Legislation,Affecting Provision,RA Date,IF Date,Sav,U,R,"
        "Notes,Amendment applied to Database\n"
    )
    row = (
        '"key-abc123","2018 c. 012","s. 65 heading",'
        '"word substituted","","","2026 SI0386","Sch. 2 para. 23(2)(3)","","","","","","","Y"\n'
    )
    result = parse_effects_csv(head + row, {"abc123": "2026-04-06"})
    assert result.effects[0].in_force_date == date(2026, 4, 6)
    assert result.effects[0].publisher_id == "key-abc123"


def test_without_the_sidecar_the_row_is_undated_and_counted() -> None:
    """The export leaves the column blank on every row it serves, so a loader
    that skips the second pass stores a corpus nobody can read on a date."""
    result = parse_effects_csv(_HEAD + _ROW, {})
    assert result.effects[0].in_force_date is None
    assert result.skipped["undated"] == 1


def test_the_sidecar_wins_when_both_carry_a_date() -> None:
    """The only case that decides the precedence. With the column blank, which
    is every row the publisher actually serves, either order gives the same
    answer and the rule is untested."""
    row = _ROW.replace('"s. 3","",', '"s. 3","2019-01-01",')
    result = parse_effects_csv(_HEAD + row, {"abc123": "2021-06-01"})
    assert result.effects[0].in_force_date == date(2021, 6, 1)


def test_the_column_is_read_when_the_sidecar_has_nothing() -> None:
    """Kept as a fallback: a feed that starts filling the column should not be
    ignored because it never did before."""
    row = _ROW.replace('"s. 3","",', '"s. 3","2019-01-01",')
    assert parse_effects_csv(_HEAD + row, {}).effects[0].in_force_date == date(2019, 1, 1)


def test_an_unmapped_type_keeps_its_raw_words() -> None:
    row = _ROW.replace("words substituted", "some effect nobody crosswalked")
    result = parse_effects_csv(_HEAD + row, {})
    effect = result.effects[0]
    assert effect.akn_action is None
    assert effect.raw_type == "some effect nobody crosswalked"
    assert result.skipped["unmapped_type"] == 1


def test_the_publisher_id_is_carried() -> None:
    """It is the key a re-read updates against; without it a reload can only
    delete and rebuild."""
    assert parse_effects_csv(_HEAD + _ROW, {}).effects[0].publisher_id == "abc123"


@pytest.mark.parametrize(
    ("raw", "action"),
    [
        ("words substituted", "substitution"),
        ("inserted", "insertion"),
        ("repealed", "repeal"),
        ("coming into force", "entryIntoForce"),
        ("extended", "extensionOfScope"),
        ("modified", "variation"),
    ],
)
def test_the_crosswalk_covers_the_common_verbs(raw: str, action: str) -> None:
    assert crosswalk(raw)[0] == action


# --- What the crosswalk narrowed on the way to the verb -----------------------


@pytest.mark.parametrize(
    ("raw", "narrowed"),
    [("words omitted", True), ("repealed in part", True), ("repealed", False)],
)
def test_a_narrowed_repeal_is_told_apart_from_a_whole_one(raw: str, narrowed: bool) -> None:
    """All three map to `repeal`, which a timeline reads as the end of the
    provision. Only the third is: the others take words out and leave it in
    force, and the record has to say so where the action cannot."""
    effect = parse_effects_csv(_HEAD + _ROW.replace("words substituted", raw), {}).effects[0]
    assert effect.akn_action == "repeal"
    assert effect.narrowed is narrowed
    assert effect.raw_type == raw


# The forms the publisher's Changes to Legislation export writes, with invented
# references where one is written in: (type of effect, action, category, narrowed).
_UK_EFFECT_VERBS = [
    # The whole provision, or a scope or force effect on it: not narrowed.
    ("inserted", "insertion", "textual", False),
    ("added", "insertion", "textual", False),
    ("substituted", "substitution", "textual", False),
    ("substituted (prosp.)", "substitution", "textual", False),
    ("omitted", "repeal", "textual", False),
    ("repealed", "repeal", "textual", False),
    ("repealed (6.4.2021)", "repeal", "textual", False),
    ("revoked", "repeal", "textual", False),
    ("modified", "variation", "meaning", False),
    ("modified (temp.)", "variation", "meaning", False),
    ("applied", "extensionOfScope", "scope", False),
    ("applied (with modifications)", "extensionOfScope", "scope", False),
    (
        "applied (with modifications) by S.I. 2020/9901, Sch. 2 (as substituted)",
        "extensionOfScope",
        "scope",
        False,
    ),
    ("extended", "extensionOfScope", "scope", False),
    ("excluded", "exceptionOfScope", "scope", False),
    ("restricted", "exceptionOfScope", "scope", False),
    ("coming into force", "entryIntoForce", "force", False),
    ("Commencement Order", "entryIntoForce", "force", False),
    # Words, an entry, a sum or a heading within it: narrowed.
    ("words omitted", "repeal", "textual", True),
    ("word omitted", "repeal", "textual", True),
    ("words repealed", "repeal", "textual", True),
    ("entry repealed", "repeal", "textual", True),
    ("entries repealed", "repeal", "textual", True),
    (
        "words omitted in earlier amending provision S.I. 2020/9901, reg. 36(a)",
        "repeal",
        "textual",
        True,
    ),
    ("words substituted", "substitution", "textual", True),
    ("word substituted", "substitution", "textual", True),
    ("sum substituted", "substitution", "textual", True),
    ("heading substituted", "substitution", "textual", True),
    ("entries substituted", "substitution", "textual", True),
    ("words inserted", "insertion", "textual", True),
    ("word inserted", "insertion", "textual", True),
    ("words added", "insertion", "textual", True),
    ("entry inserted", "insertion", "textual", True),
    ("entries inserted", "insertion", "textual", True),
    # Part of it: narrowed, whatever the verb.
    ("repealed in part", "repeal", "textual", True),
    ("revoked in part", "repeal", "textual", True),
    ("modified in part", "variation", "meaning", True),
    ("applied in part", "extensionOfScope", "scope", True),
    ("applied in part (with modifications)", "extensionOfScope", "scope", True),
    ("applied (with modifications) in part", "extensionOfScope", "scope", True),
    ("excluded in part", "exceptionOfScope", "scope", True),
    ("restricted in part", "exceptionOfScope", "scope", True),
]


@pytest.mark.parametrize(("raw", "action", "category", "narrowed"), _UK_EFFECT_VERBS)
def test_the_uk_effect_verbs(raw: str, action: str, category: str, narrowed: bool) -> None:
    """A quantifier and "in part" narrow; a date, "(temp.)", "(prosp.)",
    "(with modifications)" and a provenance tail do not."""
    assert crosswalk(raw) == (action, category)
    assert narrows(raw) is narrowed


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "amended",
        "power to amend conferred",
        "amendment to earlier affecting provision S.I. 2020/9901, reg. 66",
        "savings for effects of commencing S.I. 2020/9902",
        "s. 901 renumbered as s. 901(1)",
    ],
)
def test_these_forms_stay_unmapped(raw: str) -> None:
    """Pinned so that mapping one is a decision. The publisher writes a
    renumbering from the provision ("s. 901 renumbered as s. 901(1)") rather
    than from its verb, so `renumbered` in the table is seldom reached."""
    assert crosswalk(raw) == (None, None)


@pytest.mark.parametrize(
    ("raw", "narrowed"),
    [
        ("repealed by provisions in Part 2 of S.I. 2020/9901", False),
        ("repealed (in part) by provisions in Part 2 of S.I. 2020/9901", True),
        ("repealed in part by provisions in Part 2 of S.I. 2020/9901", True),
        ("repealed (6.4.2021) by provisions in Part 2 of S.I. 2020/9901", False),
    ],
)
def test_a_provenance_part_reference_does_not_narrow_a_repeal(raw: str, narrowed: bool) -> None:
    effect = parse_effects_csv(_HEAD + _ROW.replace("words substituted", raw), {}).effects[0]
    assert effect.akn_action == "repeal"
    assert effect.narrowed is narrowed
    assert effect.raw_type == raw


def test_a_meta_effect_is_marked_and_still_mapped() -> None:
    """An amendment to an earlier amending provision is about the amendment,
    not the act, and `is_meta` says so; its verb still maps and still narrows."""
    raw = "words substituted in earlier amending provision S.I. 2020/9901, Sch. 2 para. 3"
    effect = parse_effects_csv(_HEAD + _ROW.replace("words substituted", raw), {}).effects[0]
    assert effect.is_meta is True
    assert (effect.akn_action, effect.narrowed) == ("substitution", True)


def test_the_earliest_in_force_date_wins() -> None:
    xml = f"""<feed xmlns:ukm="{"http://www.legislation.gov.uk/namespaces/metadata"}">
      <ukm:Effect EffectId="key-abc"><ukm:InForceDates>
        <ukm:InForce Date="2022-01-01"/><ukm:InForce Date="2021-01-01"/>
      </ukm:InForceDates></ukm:Effect></feed>""".encode()
    dates, more = parse_inforce_feed(xml)
    assert dates == {"abc": "2021-01-01"}
    assert more is True


def test_an_empty_page_ends_the_paging() -> None:
    xml = b'<feed xmlns:ukm="http://www.legislation.gov.uk/namespaces/metadata"/>'
    assert parse_inforce_feed(xml) == ({}, False)


def test_the_cap_is_in_the_url_so_the_guard_has_something_to_compare() -> None:
    assert f"results-count={RESULTS_CAP}" in effects_csv_url("ukpga/2018/12")


def test_truncation_is_an_error_type_callers_can_catch() -> None:
    assert issubclass(FeedTruncated, RuntimeError)


class _FakeResponse:
    def __init__(self, content: bytes) -> None:
        self.content = content

    def raise_for_status(self) -> None:
        return None


class _FakeClient:
    """Serves a scripted feed and records what was asked for."""

    def __init__(self, pages: dict[str, bytes]) -> None:
        self.pages = pages
        self.asked: list[str] = []

    async def get(self, url: str) -> _FakeResponse:
        self.asked.append(url)
        for fragment, body in self.pages.items():
            if fragment in url:
                return _FakeResponse(body)
        return _FakeResponse(
            b'<feed xmlns:ukm="http://www.legislation.gov.uk/namespaces/metadata"/>'
        )


_SECTION = '<ukm:Section Ref="part-9">Pt. 9</ukm:Section>'
_DATES = '<ukm:InForce Date="2024-02-01"/><ukm:InForce Date="2024-01-01"/>'


def _feed_page(
    reference: str = _SECTION,
    timing: str = _DATES,
    label: str = "Pt. 9",
    pid: str = "key-new",
    total: int = 1,
) -> bytes:
    return f"""
    <feed xmlns:ukm="http://www.legislation.gov.uk/namespaces/metadata"
          xmlns:os="http://a9.com/-/spec/opensearch/1.1/">
      <os:totalResults>{total}</os:totalResults>
      <entry><content><ukm:Effect EffectId="{pid}" Type="words substituted" Applied="false"
          AffectedURI="http://www.legislation.gov.uk/id/asp/2020/1"
          AffectingURI="http://www.legislation.gov.uk/id/ssi/2023/2"
          AffectedProvisions="{label}" AffectingProvisions="reg. 1">
        <ukm:AffectedProvisions>{reference}</ukm:AffectedProvisions>
        <ukm:AffectingProvisions><ukm:Section Ref="regulation-1"/></ukm:AffectingProvisions>
        <ukm:InForceDates>{timing}</ukm:InForceDates>
      </ukm:Effect></content></entry>
    </feed>""".encode()


@pytest.mark.asyncio
async def test_atom_dates_and_prospective_status_survive_disagreeing_csv_ids() -> None:
    client = _FakeClient(
        {
            "data.csv": (_HEAD + _ROW).encode(),
            "page=1": _feed_page(total=2),
            "page=2": _feed_page(
                timing='<ukm:InForce Prospective="true"/>', pid="key-later", total=2
            ),
        }
    )
    adapter = UkEffectsAdapter(client)  # type: ignore[arg-type]
    result = await adapter.fetch("asp/2020/1")
    first, later = result.effects
    assert [e.publisher_id for e in result.effects] == ["key-new", "key-later"]
    assert first.in_force_date == date(2024, 1, 1)
    assert later.in_force_date is None and later.prospective
    assert result.dated == 1 and result.skipped == {}
    assert first.affected_work == "/akn/gb/act/asp/2020/1"
    assert first.affecting_work == "/akn/gb/act/ssi/2023/2"
    assert adapter.target_eid(first.affecting_provision) == "regulation-1"
    assert first.narrowed and first.applied is False
    assert first.akn_action == "substitution"
    assert len(client.asked) == 2 and all("data.feed" in url for url in client.asked)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("label", "sections", "kind", "refs", "eid"),
    [
        ("Pt. 9", _SECTION, "single", ("part-9",), "part-9"),
        (
            "Pt. 9 Ch. 1",
            _SECTION + '<ukm:Section Ref="part-9-chapter-1"/>',
            "single",
            ("part-9", "part-9-chapter-1"),
            "part-9-chapter-1",
        ),
        (
            "s. 8(1)(2)",
            '<ukm:Section Ref="section-8-1"/><ukm:Section Ref="section-8-2"/>',
            "list",
            ("section-8-1", "section-8-2"),
            None,
        ),
        (
            "s. 4-8",
            '<ukm:SectionRange Start="section-4" End="section-8"/>',
            "range",
            (("section-4", "section-8"),),
            None,
        ),
        ("Act", "Act", "whole_work", (), None),
        (
            "specified amended provision(s)",
            "specified amended provision(s)",
            "unspecified",
            (),
            None,
        ),
    ],
)
async def test_the_published_target_keeps_its_scope(label, sections, kind, refs, eid) -> None:
    client = _FakeClient({"page=1": _feed_page(reference=sections, label=label)})
    adapter = UkEffectsAdapter(client)  # type: ignore[arg-type]
    (effect,) = (await adapter.fetch("asp/2020/1")).effects
    target = effect.affected_target
    assert target is not None
    assert (target.kind, target.references, target.label) == (kind, refs, label)
    assert target.eid == adapter.target_eid(effect.affected_provision) == eid


@pytest.mark.asyncio
@pytest.mark.parametrize("next_page", [b"<feed/>", _feed_page(total=2)])
async def test_an_incomplete_or_repeated_page_is_refused(next_page: bytes) -> None:
    client = _FakeClient({"page=1": _feed_page(total=2), "page=2": next_page})
    with pytest.raises(FeedTruncated):
        await UkEffectsAdapter(client).fetch("asp/2020/1")  # type: ignore[arg-type]


def test_the_work_uris_are_ours_not_the_publishers() -> None:
    """`authority_uri` has to join `laws.frbr_work_uri`, so an adapter converts
    the publisher's own URL rather than passing it through."""
    row = '"abc","2018 c. 012","s. 5","inserted","2020 c. 001","s. 3","","Y"\n'
    effect = parse_effects_csv(_HEAD + row, {}).effects[0]
    assert effect.affected_work is not None
    assert effect.affected_work.startswith("/akn/"), effect.affected_work
    assert effect.affecting_work is not None
    assert effect.affecting_work.startswith("/akn/"), effect.affecting_work


@pytest.mark.asyncio
async def test_fetch_many_answers_for_every_path_asked() -> None:
    """The default is a loop; a publisher that batches overrides it. Either way
    the caller gets one result per path."""
    from codify.acquisition.effects.uk import UkEffectsAdapter

    row = '"a","2018 c. 012","s. 1","inserted","2020 c. 001","s. 1","","Y"\n'
    client = _FakeClient({"data.csv": (_HEAD + row).encode()})
    out = await UkEffectsAdapter(client).fetch_many(["ukpga/2018/1", "ukpga/2018/2"])  # type: ignore[arg-type]
    assert sorted(out) == ["ukpga/2018/1", "ukpga/2018/2"]


@pytest.mark.asyncio
async def test_an_adapter_that_does_not_override_the_batch_still_answers() -> None:
    """The optional method's body is the loop its docstring promises. An empty
    body would have every inheriting adapter return None from a call the
    protocol says answers for each path asked."""

    class _Minimal:
        jurisdiction_code = "xa"
        calls: list[str] = []

        async def fetch(self, publisher_path: str) -> object:
            self.calls.append(publisher_path)
            return publisher_path

        fetch_many = EffectsAdapter.fetch_many

    adapter = _Minimal()
    out = await adapter.fetch_many(["a/1", "b/2"])
    assert out == {"a/1": "a/1", "b/2": "b/2"}


def test_version_date_disagreements_keep_unpublished_dates_separate() -> None:
    content = b"""<akomaNtoso xmlns="http://docs.oasis-open.org/legaldocml/ns/akn/3.0">
      <act><meta><lifecycle><eventRef eId="a" date="2000-03-01"/>
      <eventRef eId="b" date="2000-04-01"/></lifecycle><temporalData>
      <temporalGroup eId="period"><timeInterval start="#a"/></temporalGroup>
      </temporalData></meta></act></akomaNtoso>"""
    comparison = compare_version_dates(
        [date(2000, 3, 1), date(2001, 1, 1)], content, [None, date(1999, 1, 1)]
    )
    assert comparison.publisher_only == [date(2001, 1, 1)]
    assert comparison.derived_only == [date(1999, 1, 1)]


async def test_version_dates_fetch_only_dated_links_for_the_work() -> None:
    path = "ukpga/1999/17"
    links = [
        (path, "2000-02-01"),
        (path, "enacted"),
        ("ukpga/1999/18", "2001-01-01"),
        (path, "1999-03-01"),
        (path, "2000-02-01"),
        (path, "prospective"),
        (path, "1999-02-31"),
    ]
    elements = "".join(
        f'<atom:link rel="http://purl.org/dc/terms/hasVersion" '
        f'href="http://www.legislation.gov.uk/{work}/contents/{edition}"/>'
        for work, edition in links
    )

    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"https://www.legislation.gov.uk/{path}/contents/data.xml"
        return httpx.Response(
            200,
            text=(
                '<Legislation xmlns="http://www.legislation.gov.uk/namespaces/legislation" '
                'xmlns:ukm="http://www.legislation.gov.uk/namespaces/metadata" '
                'xmlns:atom="http://www.w3.org/2005/Atom" '
                f'DocumentURI="http://www.legislation.gov.uk/{path}">'
                f"<ukm:Metadata>{elements}</ukm:Metadata></Legislation>"
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        assert await version_dates(client, f"/akn/gb/act/{path}") == [
            date(1999, 3, 1),
            date(2000, 2, 1),
        ]


@pytest.mark.asyncio
async def test_atom_preserves_the_published_timing_entries_and_extent() -> None:
    page = _feed_page().replace(
        b'Applied="false"',
        b'Applied="false" AffectingEffectsExtent="E.W." AppliedModified="2024-03-01T09:15:00Z"',
    )
    adapter = UkEffectsAdapter(_FakeClient({"page=1": page}))  # type: ignore[arg-type]
    (effect,) = (await adapter.fetch("asp/2020/1")).effects
    assert effect.extent == {"AffectingEffectsExtent": "E.W."}
    assert effect.publisher_dates == {
        "AppliedModified": "2024-03-01T09:15:00Z",
        "InForce": [{"Date": "2024-02-01"}, {"Date": "2024-01-01"}],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("year", ["1809", "1810"])
async def test_version_dates_regnal_redirect(year: str) -> None:
    host = "https://www.legislation.gov.uk"
    alias = "/ukpga/Geo3/49/14"
    xml = f"""<Legislation DocumentURI="{host}{alias}"
        xmlns:ukm="http://www.legislation.gov.uk/namespaces/metadata"
        xmlns:atom="http://www.w3.org/2005/Atom">
        <ukm:Metadata><ukm:PrimaryMetadata>
        <ukm:Year Value="{year}"/><ukm:Number Value="14"/></ukm:PrimaryMetadata>
        <atom:link rel="http://purl.org/dc/terms/hasVersion"
            href="{host}{alias}/contents/1991-02-01"/></ukm:Metadata></Legislation>"""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ukpga/1809/14/contents/data.xml":
            return httpx.Response(301, headers={"Location": f"{host}{alias}/contents/data.xml"})
        assert request.url.path == f"{alias}/contents/data.xml"
        return httpx.Response(200, text=xml)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), follow_redirects=True
    ) as client:
        work = "/akn/gb/act/ukpga/1809/14"
        if year == "1809":
            assert await version_dates(client, work) == [date(1991, 2, 1)]
        else:
            with pytest.raises(ValueError, match="did not identify"):
                await version_dates(client, work)


@pytest.mark.asyncio
async def test_version_dates_refuses_ambiguous_short_citation() -> None:
    choices = """<html xmlns="http://www.w3.org/1999/xhtml"><body>
        <a href="/ukpga/Vict/22-23/19/contents">Act A</a>
        <a href="/ukpga/Vict/22/19/contents">Act B</a></body></html>"""

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/ukpga/1859/19/contents/data.xml"
        return httpx.Response(300, text=choices)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(ValueError, match="ambiguous.*1859/19"):
            await version_dates(client, "/akn/gb/act/ukpga/1859/19")
