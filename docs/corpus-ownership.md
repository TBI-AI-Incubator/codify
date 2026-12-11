# Core corpus ownership

Allocate a corpus with `await create_corpus(session)` from `codify.storage.corpora`
and commit the transaction. Keep its UUID with the installation's configuration.
A standalone operator can also allocate one with

```sql
INSERT INTO corpora DEFAULT VALUES RETURNING id;
```

Standalone loads and document lookups read `CODIFY_CORPUS_ID`. Embedders pass
`corpus_id` to the storage functions after resolving the caller's workspace.

`upload_source` takes bytes and an asynchronous object writer. It derives the
key from the corpus UUID and SHA-256, so repeating a write uses the same object.
A database rollback may leave bytes at that key. A retry can reuse them.
`read_source_bytes` resolves the retained key through a scoped provenance row.
Migrated rows retain their original object keys so existing objects remain readable.

Revision 0034 allocates a single corpus for pre-existing rows. Operators must
establish attribution separately before assigning that corpus to a workspace.
The migration replaces global keys in one transaction and takes table locks.
Drain old writers and rehearse the migration against representative volumes.
Downgrade requires all owned data to fit in one corpus.

## Derived-table inventory

| Tables | Ownership path or outstanding work |
| --- | --- |
| laws, versions, source_documents | Explicit corpus. A version's law, parent, source UUID and retained hash must agree with its corpus. |
| source_spans | Explicit corpus because a digest alone can identify several uploads. Version-to-span links must agree with it. |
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
