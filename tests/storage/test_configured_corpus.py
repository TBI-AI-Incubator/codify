import logging
from uuid import uuid4

from codify.storage.corpora import DEFAULT_CORPUS_ID, _default_corpus, configured_corpus


def test_standalone_default_and_explicit_override(monkeypatch, caplog):
    _default_corpus.cache_clear()
    monkeypatch.delenv("CODIFY_CORPUS_ID", raising=False)
    with caplog.at_level(logging.INFO):
        assert configured_corpus() == DEFAULT_CORPUS_ID
    assert str(DEFAULT_CORPUS_ID) in caplog.text
    selected = uuid4()
    monkeypatch.setenv("CODIFY_CORPUS_ID", str(selected))
    assert configured_corpus() == selected
