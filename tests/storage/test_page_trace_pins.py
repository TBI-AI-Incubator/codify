"""PostgreSQL guarantees for opaque consumer pins on retained source evidence."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from codify.storage.models import (
    Jurisdiction,
    Law,
    PageRead,
    RepairProposalRow,
    RunRow,
    SourceDocument,
    SourceSpan,
    Version,
)
from codify.storage.page_reads import attach_page_reads_to_version, save_page_reads
from codify.storage.page_trace_pins import register_page_trace_pin
from codify.storage.repair_proposals import persist_approved_repair
from codify.storage.repository import lock_and_count_dependents
from codify.storage.versions import save_version_source_text, update_repaired_akn
from codify.testing import postgres_url

pytestmark = pytest.mark.integration


@pytest.fixture
async def corpus() -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], list[uuid.UUID]]]:
    engine = create_async_engine(postgres_url())
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions.begin() as session:
        tag = uuid.uuid4().hex[:12]
        jurisdiction = Jurisdiction(code=tag, name="Test")
        session.add(jurisdiction)
        await session.flush()
        law = Law(jurisdiction_id=jurisdiction.id, title="Test", doctype="act", frbr_work_uri=tag)
        session.add(law)
        await session.flush()
        sources = []
        for year in (2001, 2002, 2003):
            version = Version(
                law_id=law.id,
                language="eng",
                expression_date=date(year, 1, 1),
                expression_uri=f"{tag}/eng@{year}-01-01",
                akn_xml="<act/>",
            )
            session.add(version)
            sources.append(version.id)
    try:
        yield sessions, sources
    finally:
        async with sessions.begin() as session:
            await session.execute(text("DELETE FROM laws WHERE id=:id"), {"id": law.id})
            await session.execute(
                text("DELETE FROM jurisdictions WHERE id=:id"), {"id": jurisdiction.id}
            )
        await engine.dispose()


async def _pins(session: AsyncSession, version: uuid.UUID) -> set[uuid.UUID]:
    return set(
        await session.scalars(
            text("SELECT id FROM page_trace_pins WHERE source_version_id=:id"), {"id": version}
        )
    )


@pytest.mark.parametrize(
    "table",
    [
        "versions",
        "page_reads",
        "version_source_texts",
        "repair_proposals",
        "page_trace_pins",
        "page_trace_pin_fences",
    ],
)
async def test_truncate_keeps_evidence_and_its_registered_pin(corpus, table):
    sessions, (source, _, _) = corpus
    pin = uuid.uuid4()
    async with sessions.begin() as session:
        await save_version_source_text(session, source, "retained")
        await register_page_trace_pin(session, source_version_id=source, pin_id=pin)
    async with sessions() as session:
        with pytest.raises(DBAPIError) as refused:
            await session.execute(text(f"TRUNCATE {table} CASCADE"))
        assert refused.value.orig.sqlstate == "55000"
        await session.rollback()
        assert await _pins(session, source) == {pin}
        assert (
            await session.scalar(
                text("SELECT text FROM version_source_texts WHERE version_id=:id"), {"id": source}
            )
            == "retained"
        )


async def test_truncate_cannot_skip_a_future_first_pin(corpus):
    sessions, (source, _, _) = corpus
    async with sessions.begin() as session:
        await save_version_source_text(session, source, "first reading")
    async with sessions() as reading, sessions() as clearing:
        await reading.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        # Establish a snapshot before reading this version's evidence.
        assert not await _pins(reading, source)
        with pytest.raises(DBAPIError) as refused:
            await clearing.execute(text("TRUNCATE version_source_texts"))
        assert refused.value.orig.sqlstate == "55000"
        await clearing.rollback()
        assert (
            await reading.scalar(
                text("SELECT text FROM version_source_texts WHERE version_id=:id"), {"id": source}
            )
            == "first reading"
        )
        await register_page_trace_pin(reading, source_version_id=source, pin_id=uuid.uuid4())


async def test_same_pin_fences_one_source_and_rolls_back_with_its_page_replacement(corpus):
    sessions, (source, other, _) = corpus
    async with sessions() as session:
        old_page = PageRead(version_id=source, page_number=1, text="original")
        old_id = old_page.id
        session.add(old_page)
        await session.flush()
        pin, second = uuid.uuid4(), uuid.uuid4()
        for item in (pin, second, pin):
            await register_page_trace_pin(session, source_version_id=source, pin_id=item)
        with pytest.raises(ValueError):
            await register_page_trace_pin(session, source_version_id=other, pin_id=pin)
        with pytest.raises(ValueError):
            await register_page_trace_pin(session, source_version_id=uuid.uuid4(), pin_id=pin)
        await session.commit()
        run = RunRow(kind="ingest")
        session.add(run)
        await session.flush()
        await save_page_reads(
            session, run_id=run.id, reads=[PageRead(page_number=1, text="corrected")]
        )
        assert await _pins(session, source) == {pin, second}
        assert await attach_page_reads_to_version(session, run_id=run.id, version_id=source) == 1
        assert not await _pins(session, source)
        await session.rollback()
        assert await _pins(session, source) == {pin, second}
        assert (await session.get(PageRead, old_id)).text == "original"


@pytest.mark.parametrize("change", ["insert", "delete", "update", "move"])
async def test_substantive_page_changes_revoke_only_affected_sources(corpus, change):
    sessions, (one, two, untouched) = corpus
    async with sessions() as session:
        page = PageRead(version_id=one, page_number=1, text="one")
        session.add(page)
        await session.flush()
        pins = {source: uuid.uuid4() for source in (one, two, untouched)}
        for source, pin in pins.items():
            await register_page_trace_pin(session, source_version_id=source, pin_id=pin)
        if change == "insert":
            session.add(PageRead(version_id=one, page_number=2, text="two"))
        elif change == "delete":
            await session.delete(page)
        elif change == "update":
            page.metrics = {"confidence": 0.8}
        else:
            page.version_id = two
        await session.flush()
        assert not await _pins(session, one)
        assert await _pins(session, two) == (set() if change == "move" else {pins[two]})
        assert await _pins(session, untouched) == {pins[untouched]}


async def test_run_retention_and_grading_preserve_pins_but_a_human_approval_revokes(corpus):
    sessions, (source, _, _) = corpus
    async with sessions() as session:
        run = RunRow(kind="ingest")
        session.add(run)
        await session.flush()
        page = PageRead(version_id=source, run_id=run.id, page_number=1, text="read")
        session.add(page)
        await session.flush()
        pin = uuid.uuid4()
        await register_page_trace_pin(session, source_version_id=source, pin_id=pin)
        await session.delete(run)
        await session.flush()
        await session.execute(
            text("UPDATE versions SET structural_quality_grade='warning' WHERE id=:v"),
            {"v": source},
        )
        assert await _pins(session, source) == {pin}
        proposal = RepairProposalRow(
            version_id=source,
            check_name="text",
            risk_class="high",
            status="approved",
            decided_by="reader",
            decided_at=datetime.now(UTC),
            akn_sha256=hashlib.sha256(b"<act/>").hexdigest(),
        )
        session.add(proposal)
        await session.flush()
        await persist_approved_repair(session, proposal.id, "<act/>", attribution="repair")
        assert proposal.status == "applied" and not await _pins(session, source)
        await register_page_trace_pin(session, source_version_id=source, pin_id=pin)
        await update_repaired_akn(session, source, "<act><body/></act>", attribution="repair")
        assert not await _pins(session, source)


@pytest.mark.parametrize("repeatable_read", [False, True])
async def test_trace_replacement_waits_for_a_first_registration_to_commit(corpus, repeatable_read):
    sessions, (source, _, _) = corpus
    async with sessions.begin() as session:
        page = PageRead(version_id=source, page_number=1, text="earlier")
        session.add(page)
    async with sessions() as registering, sessions() as editing:
        pin = uuid.uuid4()
        await register_page_trace_pin(registering, source_version_id=source, pin_id=pin)
        if repeatable_read:
            await editing.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        assert not await _pins(editing, source)
        editor_pid = await editing.scalar(text("SELECT pg_backend_pid()"))
        edit = asyncio.create_task(
            editing.execute(
                text("UPDATE page_reads SET text='later' WHERE id=:id"), {"id": page.id}
            )
        )
        try:
            async with asyncio.timeout(5):
                while not await registering.scalar(
                    text("SELECT pg_backend_pid()=ANY(pg_blocking_pids(:pid))"), {"pid": editor_pid}
                ):
                    await asyncio.sleep(0.01)
            await registering.commit()
            if repeatable_read:
                with pytest.raises(DBAPIError) as conflict:
                    await asyncio.wait_for(edit, timeout=5)
                assert conflict.value.orig.sqlstate == "40001"
                await editing.rollback()
                await editing.execute(
                    text("UPDATE page_reads SET text='later' WHERE id=:id"), {"id": page.id}
                )
            else:
                await asyncio.wait_for(edit, timeout=5)
            await editing.commit()
        finally:
            await registering.rollback()
            if not edit.done():
                edit.cancel()
            await asyncio.gather(edit, return_exceptions=True)
        assert not await _pins(registering, source)


async def test_replacing_or_removing_historical_approval_revokes_its_version_pin(corpus):
    sessions, (version, _, _) = corpus
    async with sessions() as session:
        pin = uuid.uuid4()
        await register_page_trace_pin(session, source_version_id=version, pin_id=pin)
        decision = RepairProposalRow(
            version_id=version,
            check_name="transcription",
            risk_class="high",
            status="applied",
            decided_by="first reviewer",
            decided_at=datetime.now(UTC),
        )
        session.add(decision)
        await session.flush()
        assert not await _pins(session, version)
        await register_page_trace_pin(session, source_version_id=version, pin_id=pin)
        decision.decision_note = "Updated notes"
        await session.flush()
        assert await _pins(session, version) == {pin}
        decision.decided_by = "second reviewer"
        await session.flush()
        assert not await _pins(session, version)
        await register_page_trace_pin(session, source_version_id=version, pin_id=pin)
        await session.delete(decision)
        await session.flush()
        assert not await _pins(session, version)


async def test_repeatable_read_cannot_register_an_obsolete_trace(corpus):
    sessions, (source, _, _) = corpus
    async with sessions() as reading, sessions.begin() as editing:
        await reading.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        assert not await reading.scalar(
            text("SELECT count(*) FROM page_reads WHERE version_id=:v"), {"v": source}
        )
        editing.add(PageRead(version_id=source, page_number=1, text="late discovery"))
        await editing.commit()
        with pytest.raises(DBAPIError) as conflict:
            await register_page_trace_pin(reading, source_version_id=source, pin_id=uuid.uuid4())
        assert conflict.value.orig.sqlstate == "40001"


async def test_direct_and_inherited_source_spans_are_ineligible(corpus):
    sessions, (root, _, _) = corpus
    async with sessions() as session:
        original = await session.get(Version, root)
        child = Version(
            law_id=original.law_id,
            parent_version_id=root,
            language="eng",
            expression_date=date(2010, 1, 1),
            expression_uri=uuid.uuid4().hex,
            akn_xml="<act/>",
        )
        digest = hashlib.sha256(uuid.uuid4().bytes).hexdigest()
        session.add_all(
            [
                child,
                SourceDocument(
                    sha256=digest, original_filename="issue.pdf", byte_size=1, object_key=digest
                ),
            ]
        )
        await session.flush()
        span = SourceSpan(
            source_sha256=digest,
            generation=1,
            ordinal=1,
            kind="act",
            first_page=1,
            last_page=1,
            start_offset=0,
        )
        session.add(span)
        await session.flush()
        # A result depending on a derived reading pins both the original and child.
        for version in (root, child.id):
            await register_page_trace_pin(session, source_version_id=version, pin_id=uuid.uuid4())
        original.source_span_id = span.id
        await session.flush()
        assert not await _pins(session, root)
        for version in (root, child.id):
            with pytest.raises(ValueError, match="non-span"):
                await register_page_trace_pin(
                    session, source_version_id=version, pin_id=uuid.uuid4()
                )


async def test_retained_source_text_change_revokes_its_pin_but_an_identical_save_does_not(corpus):
    sessions, (version, _, _) = corpus
    async with sessions() as session:
        pin = uuid.uuid4()
        await register_page_trace_pin(session, source_version_id=version, pin_id=pin)
        await save_version_source_text(session, version, "earlier reading")
        assert not await _pins(session, version)
        await register_page_trace_pin(session, source_version_id=version, pin_id=pin)
        await save_version_source_text(session, version, "earlier reading")
        assert await _pins(session, version) == {pin}
        await save_version_source_text(session, version, "corrected reading")
        assert not await _pins(session, version)
        await register_page_trace_pin(session, source_version_id=version, pin_id=pin)
        await session.execute(
            text("DELETE FROM version_source_texts WHERE version_id=:id"), {"id": version}
        )
        assert not await _pins(session, version)


@pytest.mark.parametrize("change", ["transfer", "remove_source_text", "replace_approvers"])
async def test_bulk_evidence_change_and_lineage_registration_lock_the_original_first(
    corpus, change
):
    sessions, (parent_id, _, _) = corpus
    # Put the child first in UUID order: a transfer must still wait on its parent first.
    child_id = uuid.UUID(int=parent_id.int - 1)
    async with sessions.begin() as session:
        parent = await session.get(Version, parent_id)
        child = Version(
            id=child_id,
            law_id=parent.law_id,
            parent_version_id=parent_id,
            language="eng",
            expression_date=date(2010, 1, 1),
            expression_uri=uuid.uuid4().hex,
            akn_xml="<act/>",
        )
        page = PageRead(version_id=parent_id, page_number=1, text="read")
        session.add_all([child, page])
        await session.flush()
        # Put the child first in the two evidence tables as well.
        for owner in (child.id, parent_id):
            await save_version_source_text(session, owner, "text")
            session.add(
                RepairProposalRow(
                    version_id=owner,
                    check_name="text",
                    risk_class="high",
                    status="applied",
                    decided_by="earlier",
                    decided_at=datetime.now(UTC),
                )
            )
            await session.flush()
    async with sessions() as reviewing, sessions() as moving:
        # The reviewer has reached the original, but has yet to inspect the child.
        await register_page_trace_pin(reviewing, source_version_id=parent_id, pin_id=uuid.uuid4())
        mover_pid = await moving.scalar(text("SELECT pg_backend_pid()"))
        if change == "transfer":
            mutation = moving.execute(
                text("UPDATE page_reads SET version_id=:child WHERE id=:page"),
                {"child": child_id, "page": page.id},
            )
        else:
            # Scan the fixture in physical insertion order, child first, to
            # distinguish statement-wide ordering from per-row triggers.
            await moving.execute(text("SET LOCAL enable_indexscan=off"))
            await moving.execute(text("SET LOCAL enable_bitmapscan=off"))
            sql = (
                "DELETE FROM version_source_texts WHERE version_id IN (:parent,:child)"
                if change == "remove_source_text"
                else "UPDATE repair_proposals SET decided_by='updated' "
                "WHERE version_id IN (:parent,:child)"
            )
            mutation = moving.execute(text(sql), {"parent": parent_id, "child": child.id})
        transfer = asyncio.create_task(mutation)
        try:
            async with asyncio.timeout(5):
                while not await reviewing.scalar(
                    text("SELECT pg_backend_pid()=ANY(pg_blocking_pids(:pid))"), {"pid": mover_pid}
                ):
                    await asyncio.sleep(0.01)
            await reviewing.execute(text("SET LOCAL lock_timeout='2s'"))
            await register_page_trace_pin(
                reviewing, source_version_id=child_id, pin_id=uuid.uuid4()
            )
            await reviewing.commit()
            await asyncio.wait_for(transfer, timeout=5)
            await moving.commit()
        finally:
            await reviewing.rollback()
            if not transfer.done():
                transfer.cancel()
            await asyncio.gather(transfer, return_exceptions=True)
        assert not await _pins(reviewing, parent_id)
        assert not await _pins(reviewing, child_id)


@pytest.mark.parametrize("evidence", ["run_pages", "source_text", "human_repair"])
async def test_document_deletion_can_cascade_while_a_source_writer_waits(corpus, evidence):
    sessions, (source, _, _) = corpus
    async with sessions.begin() as session:
        version = await session.get(Version, source)
        run = RunRow(kind="ingest")
        session.add(run)
        await session.flush()
        session.add(PageRead(version_id=source, run_id=run.id, page_number=1, text="retained"))
        proposal = RepairProposalRow(
            version_id=source,
            check_name="text",
            risk_class="high",
            status="approved",
            decided_by="reader",
            decided_at=datetime.now(UTC),
        )
        session.add(proposal)
        await save_version_source_text(session, source, "retained")
    async with sessions() as deleting, sessions() as writing:
        await lock_and_count_dependents(deleting, law_id=version.law_id)
        writer_pid = await writing.scalar(text("SELECT pg_backend_pid()"))
        if evidence == "run_pages":
            mutation = save_page_reads(
                writing, run_id=run.id, reads=[PageRead(page_number=1, text="corrected")]
            )
        elif evidence == "source_text":
            mutation = save_version_source_text(writing, source, "corrected")
        else:
            mutation = persist_approved_repair(writing, proposal.id, "<act/>", attribution="repair")
        applying = asyncio.create_task(mutation)
        try:
            async with asyncio.timeout(5):
                while not await deleting.scalar(
                    text("SELECT pg_backend_pid()=ANY(pg_blocking_pids(:pid))"), {"pid": writer_pid}
                ):
                    await asyncio.sleep(0.01)
            # This is the FK cascade used by supersede_document. The writer
            # must have waited before taking any row the cascade will delete.
            await deleting.execute(text("SET LOCAL lock_timeout='2s'"))
            await deleting.execute(text("DELETE FROM laws WHERE id=:id"), {"id": version.law_id})
            await deleting.commit()
            if evidence == "run_pages":
                assert await asyncio.wait_for(applying, timeout=5) == 1
            elif evidence == "source_text":
                with pytest.raises(IntegrityError) as gone:
                    await asyncio.wait_for(applying, timeout=5)
                assert gone.value.orig.sqlstate == "23503"
            else:
                with pytest.raises(LookupError):
                    await asyncio.wait_for(applying, timeout=5)
        finally:
            await deleting.rollback()
            if not applying.done():
                applying.cancel()
            await asyncio.gather(applying, return_exceptions=True)
            await writing.rollback()
    async with sessions.begin() as session:
        await session.execute(text("DELETE FROM runs WHERE id=:id"), {"id": run.id})


async def test_overlapping_run_save_retries_against_the_newly_attached_owner(corpus):
    sessions, (source, destination, _) = corpus
    async with sessions.begin() as session:
        run = RunRow(kind="ingest")
        session.add(run)
        await session.flush()
        session.add(PageRead(version_id=source, run_id=run.id, page_number=1, text="earlier"))
    async with sessions() as attaching, sessions() as saving:
        assert (
            await attach_page_reads_to_version(attaching, run_id=run.id, version_id=destination)
            == 1
        )

        async def replace():
            return await save_page_reads(
                saving, run_id=run.id, reads=[PageRead(page_number=1, text="later")]
            )

        with pytest.raises(RuntimeError, match="retry the transaction"):
            await replace()
        await saving.rollback()
        await attaching.commit()
        pin = uuid.uuid4()
        await register_page_trace_pin(attaching, source_version_id=destination, pin_id=pin)
        await attaching.commit()
        assert await replace() == 1
        await saving.commit()
        assert not await _pins(attaching, destination)
    async with sessions.begin() as session:
        await session.execute(text("DELETE FROM page_reads WHERE run_id=:id"), {"id": run.id})
        await session.execute(text("DELETE FROM runs WHERE id=:id"), {"id": run.id})
