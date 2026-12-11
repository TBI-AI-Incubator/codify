# Core corpus ownership

Migration 0035 creates the default corpus `00000000-0000-4000-8000-000000000001`.
Standalone serve, MCP and CLI use the storage default. Storage callers that omit
`corpus_id` address only the default corpus. Passing a UUID explicitly confines the
operation to that corpus.

Corpus creation is internal pending corpus-aware cross-reference resolution.
Keep deployments on a single corpus until the outstanding derived readers and
writers are scoped.

## Platform adoption surface

Pass the workspace's validated corpus UUID as the keyword argument `corpus_id`
when migrating these existing callers away from the compatibility default.

| Operation | Functions |
| --- | --- |
| Store, replace and amend | `save_document`, `save_document_reporting`, `supersede_document`, `lock_and_count_dependents`, `amend_provision` |
| Read works and expressions | `get_document`, `get_law_with_jurisdiction`, `get_law_by_frbr`, `get_version`, `get_version_document`, `get_version_akn_length`, `version_as_at`, `version_id_as_at`, `version_state_as_at` |
| Upload provenance | `upsert_source_document`, `existing_ingest_for_source`, `source_document_for_version`, `versions_with_available_source` |
| Evidence and embeddings | `write_span_generation`, `live_spans`, `dossier_inputs_for_version`, `warm_comparator_cache` |

In this single-corpus phase, inserts into laws, versions, source documents and
source spans may omit the corpus ID. Each column defaults to the fixed UUID.
Drop these column defaults when creating a second corpus becomes supported.
Direct SQL and ORM callers must use the source UUID for primary-key reads and
include the corpus in conflict targets.

`upsert_source_document` records the caller's object key. Existing rows retain their
original keys and suffixes. A caller managing its own object store is responsible for
keeping its objects separate across corpora. For a new source, Core derives the object key from the
corpus UUID, SHA-256 and filename extension. Re-uploading the same bytes writes to
the retained key, which also restores a missing legacy object. A database rollback
may leave bytes at that key.
`read_source_bytes` resolves the retained key through a scoped provenance row.

## Cutover and rollback

Drain all writers before starting revision 0035 and keep them drained through
the application upgrade. The old source upsert uses `ON CONFLICT (sha256)`, which
loses its global unique target. Version inserts that supply a source hash must
also supply its UUID to satisfy `versions_source_complete`. Column defaults
alone cannot make old writers compatible with the new schema.

Revision 0035 assigns existing rows to the default corpus using a constant
column default. It backfills source UUIDs and version provenance in committed
keyset batches, builds indexes concurrently, and validates foreign keys separately.
Rerun an interrupted upgrade to resume. Operators must establish attribution
before assigning migrated content to a workspace.

For application rollback, drain writers again and downgrade Core to
`0034_page_trace_pins` before restarting the old application. Downgrade takes
exclusive locks and requires all owned data to fit in one corpus.

## Lock waits and migration rehearsal

The migration sets a **5-second lock timeout per lock acquisition**. Readers
can queue behind an exclusive request during that wait. Locks already acquired
can remain held while the transaction waits on another table or completes its
work. Neither the timeout nor a single rehearsal bounds total reader delay.

On disposable PostgreSQL 18 with tmpfs storage, revision 0035 upgraded
200,000 synthetic laws, 200,000 sources and 600,000 versions in 48.8 seconds.
The longest observed interval from a reader-blocking DDL request through its
commit acknowledgement was 15.7 ms. All 600,000 versions retained their source
links after upgrade and downgrade. The checksum of all law IDs and their
`updated_at` values also matched at all three revisions.

Before and after the upgrade, `EXPLAIN (ANALYZE, BUFFERS)` showed a 50-law
keyset page ordered by work URI using a B-tree index scan. A version lookup by
expression URI joined its source by SHA-256 using a nested loop and two index
scans. On the old schema these plans used the two global URI unique indexes
and the source primary key. On the new schema they used `laws_frbr_work_uri_idx`,
`versions_expression_uri_idx` and `source_documents_sha256_idx`.

## Derived-table inventory

| Tables | Ownership path or outstanding work |
| --- | --- |
| laws, versions, source_documents | Explicit corpus. A version's law, parent, source UUID and retained hash must agree with its corpus. |
| source_spans | Explicit corpus because a digest alone can identify several uploads. Version-to-span links must agree with it. |
| page_trace_pins, page_trace_pin_fences | Inherit from the source version. Scope pin registration and evidence access through that version before exposing multiple corpora. |
| version_source_texts, version_unit_embeddings, annex_rows, goods_code_references, lifecycle_events, official_sources, official_anchors | Inherit from the version. Scope retrieval through that version. |
| sections, provisions | Version owns the tree. Enforce agreement with parent section or containing section before exposing edits. |
| provision_embeddings | Provision owns the vector. Validate the duplicated version and jurisdiction, and scope retrieval before ranking. |
| cross_references, lens_run_directives, translation_runs | Multiple endpoints require same-corpus constraints. |
| amendment_effects, law_links, official_ids, registry_works | Namespace URI lookups and publisher keys. Scope target resolution to the owning version or an explicit corpus where the law link is absent. |
| page_reads, source_span_pages, adjudications, repair_proposals, structural_findings | Bind all participating versions, runs, laws, spans and page reads to one corpus. |
| page_read_disputes, finding_notes, scheme_matches | Inherit through page read, finding or lens run respectively. Validate catalogue references separately. |
| lens_runs, findings, examinations, feedback | Bind run inputs and require agreement with every linked version, provision and finding. The host must also bind feedback authors to the workspace. |
| runs, events, acquisitions | Require explicit corpus ownership for job inputs, polymorphic entities and acquired content. Check parent and replay identities. |
| run_artifacts | Inherit from the run and namespace retained objects. |
| history_works, publisher_texts, dated_expressions | Namespace work and publisher identities even where links are absent. Enforce agreement among work, registry record, expression, version and source. |
| provision_intervals, provision_links, history_withdrawals | Inherit through the history work. Resolve any cross-work targets within that corpus. |
| search_terms | Namespace the aggregate and its maintenance queries before exposing vocabulary. |
| jurisdictions, anticorruption_factors, anticorruption_phenomena, anticorruption_schemes | Configuration or catalogue data. Corpus-owned results using catalogue keys retain their own scope. |

This slice covers upload provenance and individual document reads. Lists, search,
derived content, jobs and workspace authorisation require further changes before
a deployment can offer private workspaces.
