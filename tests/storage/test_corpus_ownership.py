"""Two corpora ingest the same native document over one pooled connection."""

import hashlib
from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from codify.akn.io import parse_akn
from codify.storage.corpora import _create_corpus
from codify.storage.documents import get_version_document
from codify.storage.laws import get_law_by_frbr, get_law_with_jurisdiction
from codify.storage.models import SourceSpan
from codify.storage.repair import dossier_inputs_for_version
from codify.storage.repository import get_document, save_document
from codify.storage.sources import (
    existing_ingest_for_source,
    get_source,
    read_source_bytes,
    source_document_for_version,
    upload_source,
    upsert_source_document,
    versions_with_available_source,
)
from codify.storage.versions import (
    get_version,
    get_version_akn_length,
    get_version_by_expression,
    version_as_at,
)
from codify.testing import postgres_url

pytestmark = pytest.mark.integration


async def test_independent_uploads_and_relationships():
    from codify.pipeline.enrich.bluebell import parse_to_akn

    payload = parse_to_akn(
        "BODY\n  SECTION 1\n    A bell rings.",
        country="xa",
        doctype="act",
        number=uuid4().hex,
        date="2026-01-01",
    ).encode()
    doc = parse_akn(payload.decode())
    uri = doc.frbr_work_uri
    digest = hashlib.sha256(payload).hexdigest()
    objects = {}

    async def put(key, value):
        objects[key] = value

    async def get(key):
        return objects[key]

    async def ingest(session, corpus, filename):
        source = await upload_source(
            session, payload, corpus_id=corpus, put=put, original_filename=filename
        )
        version = await save_document(
            session,
            doc,
            corpus_id=corpus,
            jurisdiction_code="xa",
            law_title="Bell Act",
            source_sha256=digest,
            akn_xml=payload.decode(),
        )
        return source, version

    engine = create_async_engine(postgres_url(), pool_size=1, max_overflow=0)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions.begin() as session:
        a, b = await _create_corpus(session), await _create_corpus(session)
    try:
        async with sessions() as session:
            discarded, _ = await ingest(session, a, "discarded.xml")
            await session.rollback()
        async with sessions.begin() as session:
            assert await get_source(session, discarded, corpus_id=a) is None
            sa, va = await ingest(session, a, "first.xml")
            assert await ingest(session, a, "first.xml") == (sa, va)
            law = (await get_law_by_frbr(session, uri, corpus_id=a))[0].id
            pid = await session.scalar(text("select pg_backend_pid()"))
        async with sessions.begin() as session:
            assert await session.scalar(text("select pg_backend_pid()")) == pid
            assert await get_law_with_jurisdiction(session, law, corpus_id=b) is None
            assert await get_law_by_frbr(session, uri, corpus_id=b) is None
            assert await get_version(session, va, corpus_id=b) is None
            assert await get_version_akn_length(session, va, corpus_id=b) is None
            assert await get_document(session, law, va, corpus_id=b) is None
            assert await get_version_document(session, va, corpus_id=b) is None
            assert await get_document(session, law, va, corpus_id=a) is not None
            assert await get_version_document(session, va, corpus_id=a) is not None
            assert (
                await get_version_by_expression(session, doc.frbr_expression_uri, corpus_id=b)
                is None
            )
            assert await read_source_bytes(session, sa, corpus_id=b, get=get) is None
            assert await existing_ingest_for_source(session, digest, corpus_id=b) is None
            assert await source_document_for_version(session, va, corpus_id=b) is None
            assert await versions_with_available_source(session, [va], corpus_id=b) == set()
            for strict in (True, False):
                assert (
                    await version_as_at(session, law, date.max, corpus_id=b, strict=strict) is None
                )
                assert (
                    await version_as_at(session, law, date.max, corpus_id=a, strict=strict)
                ).id == va
            assert await dossier_inputs_for_version(session, va, corpus_id=b) is None
            assert (await dossier_inputs_for_version(session, va, corpus_id=a)).version_id == str(
                va
            )
            with pytest.raises(LookupError, match="No source with SHA-256"):
                async with session.begin_nested():
                    await save_document(
                        session,
                        doc,
                        corpus_id=b,
                        jurisdiction_code="xa",
                        law_title="Bell",
                        source_sha256=digest,
                    )
            span = SourceSpan(
                corpus_id=a,
                source_sha256=digest,
                generation=1,
                ordinal=0,
                kind="act",
                first_page=1,
                last_page=1,
                start_offset=0,
            )
            session.add(span)
            await session.flush()
            with pytest.raises(IntegrityError) as missing_source:
                async with session.begin_nested():
                    session.add(
                        SourceSpan(
                            corpus_id=b,
                            source_sha256=digest,
                            generation=1,
                            ordinal=0,
                            kind="act",
                            first_page=1,
                            last_page=1,
                            start_offset=0,
                        )
                    )
                    await session.flush()
            assert missing_source.value.orig.sqlstate == "23503"
            with pytest.raises(IntegrityError, match="Corpus ownership is immutable"):
                async with session.begin_nested():
                    await session.execute(
                        text("UPDATE source_documents SET corpus_id = :b WHERE id = :s"),
                        {"b": b, "s": sa},
                    )
            sb, vb = await ingest(session, b, "second.xml")
            assert sb != sa and vb != va
            own_law = (await get_law_by_frbr(session, uri, corpus_id=b))[0].id
            assert own_law != law
            for target_law, parent, source, source_span, source_hash, state in [
                (law, None, None, None, None, "23503"),
                (own_law, va, None, None, None, "23503"),
                (own_law, None, sa, None, digest, "23503"),
                (own_law, None, None, span.id, None, "23503"),
                (own_law, None, sb, None, "0" * 64, "23503"),
                (own_law, None, None, None, digest, "23514"),
            ]:
                with pytest.raises(IntegrityError) as error:
                    async with session.begin_nested():
                        await session.execute(
                            text("""
                            INSERT INTO versions (corpus_id, law_id, parent_version_id,
                                source_span_id, source_id,
                                source_sha256, expression_uri, expression_date, language, akn_xml)
                            VALUES (:b, :law, :parent, :span, :source, :hash, :uri,
                                    current_date, 'fra', '')
                        """),
                            {
                                "b": b,
                                "span": source_span,
                                "law": target_law,
                                "parent": parent,
                                "source": source,
                                "hash": source_hash,
                                "uri": f"{uri}/fra",
                            },
                        )
                        await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
                assert error.value.orig.sqlstate == state
        async with sessions.begin() as session:
            for corpus, source, version, filename in [
                (a, sa, va, "first.xml"),
                (b, sb, vb, "second.xml"),
            ]:
                assert (
                    await get_version(session, version, corpus_id=corpus)
                ).akn_xml.encode() == payload
                row = await source_document_for_version(session, version, corpus_id=corpus)
                assert (row.id, row.original_filename) == (source, filename)
                assert (
                    await read_source_bytes(session, source, corpus_id=corpus, get=get) == payload
                )
                assert (await existing_ingest_for_source(session, digest, corpus_id=corpus))[
                    "version_id"
                ] == str(version)
                assert await versions_with_available_source(
                    session, [va, vb], corpus_id=corpus
                ) == {version}
            assert set(objects) == {f"corpora/{c}/sources/{digest}.xml" for c in (a, b)}
            for table, columns in [
                ("laws", "jurisdiction_id, title, doctype, frbr_work_uri"),
                ("versions", "law_id, language, expression_date, expression_uri, akn_xml"),
                ("source_documents", "sha256, original_filename, byte_size, object_key"),
            ]:
                for owner, code in [("corpus_id", "23505"), ("NULL", "23502")]:
                    with pytest.raises(IntegrityError) as error:
                        async with session.begin_nested():
                            await session.execute(
                                text(
                                    f"INSERT INTO {table} (corpus_id, {columns}) "
                                    f"SELECT {owner}, {columns} FROM {table} WHERE corpus_id = :a"
                                ),
                                {"a": a},
                            )
                    assert error.value.orig.sqlstate == code
            await session.execute(text("DELETE FROM source_documents WHERE id = :id"), {"id": sb})
            assert await source_document_for_version(session, vb, corpus_id=b) is None
            assert await get_version(session, vb, corpus_id=b) is not None
    finally:
        async with sessions.begin() as session:
            for table in ("laws", "source_documents"):
                await session.execute(
                    text(f"DELETE FROM {table} WHERE corpus_id IN (:a, :b)"), {"a": a, "b": b}
                )
            await session.execute(
                text("DELETE FROM corpora WHERE id IN (:a, :b)"), {"a": a, "b": b}
            )
        await engine.dispose()


async def test_reupload_restores_retained_key_and_failed_upload_rolls_back():
    engine = create_async_engine(postgres_url())
    payload = b"A reed bends."
    retained = "archive/reed.txt"
    objects = {}

    async def put(key, value):
        objects[key] = value

    async def get(key):
        return objects[key]

    async def fail(key, value):
        raise OSError("object store unavailable")

    try:
        async with async_sessionmaker(engine)() as session:
            corpus = await _create_corpus(session)
            source = await upsert_source_document(
                session,
                corpus_id=corpus,
                sha256=hashlib.sha256(payload).hexdigest(),
                original_filename="reed.txt",
                byte_size=len(payload),
                object_key=retained,
            )
            with pytest.raises(OSError, match="object store unavailable"):
                await upload_source(
                    session, b"other", corpus_id=corpus, original_filename="other.txt", put=fail
                )
            assert (
                await session.scalar(
                    text("SELECT count(*) FROM source_documents WHERE corpus_id = :corpus"),
                    {"corpus": corpus},
                )
                == 1
            )
            assert (
                await upload_source(
                    session, payload, corpus_id=corpus, original_filename="renamed.dat", put=put
                )
                == source
            )
            assert await read_source_bytes(session, source, corpus_id=corpus, get=get) == payload
            assert objects == {retained: payload}
    finally:
        await engine.dispose()
