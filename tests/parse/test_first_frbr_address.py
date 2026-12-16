"""The first FRBR address `parse_to_akn` writes carries the config's address country.

A jurisdiction can publish under a different country segment than its code (`ecowas` under
`aa-ecowas`). The bare code is not a form Cobalt parses, so an address opened with it breaks the
pass that later pins the real one."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from cobalt import FrbrUri
from lxml import etree

from codify import jurisdictions as jurisdictions_module
from codify.jurisdictions import JurisdictionConfig, load_config
from codify.pipeline.enrich import bluebell as bluebell_module
from codify.pipeline.enrich.bluebell import parse_to_akn

_NS = {"a": "http://docs.oasis-open.org/legaldocml/ns/akn/3.0"}
_TEXT = "BODY\n  SECTION 1\n    One.\n"


def _mapped(code: str, country: str | None) -> JurisdictionConfig:
    raw = load_config("xa").model_dump()
    raw["code"] = code
    if country is None:
        raw["frbr"] = None
    else:
        raw["frbr"]["country_code"] = country
    return JurisdictionConfig.model_validate(raw)


@pytest.fixture(autouse=True)
def _configs(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    stubs = {"xqr": _mapped("xqr", "aa-xqr"), "xnf": _mapped("xnf", None)}
    real_load, real_try = jurisdictions_module.load_config, jurisdictions_module.try_load_config
    monkeypatch.setattr(jurisdictions_module, "load_config", lambda c: stubs.get(c) or real_load(c))
    monkeypatch.setattr(
        jurisdictions_module, "try_load_config", lambda c: stubs.get(c) or real_try(c)
    )
    monkeypatch.setattr(bluebell_module, "open_structure_root", lambda *_: None)
    yield


def _work_uri(country: str) -> str:
    akn = parse_to_akn(_TEXT, country, doctype="act", date="2025", number="7")
    return etree.fromstring(akn.encode()).find(".//a:FRBRWork/a:FRBRthis", _NS).get("value")


def test_a_jurisdiction_mapped_to_another_country_opens_under_that_country() -> None:
    uri = _work_uri("xqr")
    assert uri.startswith("/akn/aa-xqr/act/")
    assert FrbrUri.parse(uri).work_uri() == uri.split("/!")[0]


def test_a_jurisdiction_that_publishes_under_its_own_code_is_unchanged() -> None:
    assert _work_uri("xa").startswith("/akn/xa/act/")


def test_a_config_with_no_frbr_block_keeps_the_code() -> None:
    assert _work_uri("xnf").startswith("/akn/xnf/act/")
