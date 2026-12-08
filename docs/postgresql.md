# PostgreSQL storage and indexes

[Русский](ru/postgresql.md)

The public quick start uses PostgreSQL 16 and psycopg. It loads synthetic Git
sources and tasks into a disposable database. CTX stores both source evidence
and operational state in PostgreSQL.

| Tables | Purpose |
| --- | --- |
| `corpora`, `workspaces`, `workspace_pointer` | Corpus manifests and status, namespace identities, and current and previous corpus pointers |
| `blobs` | Full source text for each corpus, repository, commit and path |
| `chunks` | Searchable line ranges, optional symbols, parser names and content hashes |
| `workspace_tasks`, `task_events`, `task_milestones` | Task and milestone state, versioned changes and events |
| `operational_context_current`, `operational_context_revision` | Current context and revision history per namespace and environment |

The keys cover identity and exact reads. For example, a chunk's primary key
contains the corpus, repository, commit, path and line range. Task events use a
composite primary key on namespace, task and version.

| Index | Definition | What it supports |
| --- | --- | --- |
| `chunks_fts_gin` | GIN on `body_tsv` | Full-text matching with `@@` |
| `chunks_symbol_idx` | B-tree on `(corpus_id, symbol)` | Exact symbol search |
| `chunks_path_idx` | B-tree on `(corpus_id, path)` | Exact path search |
| `corpora_one_active_per_workspace` | Unique B-tree on `workspace_id` where status is `active` | At most one active corpus per namespace after the schema migration |

`body_tsv` is generated and stored from
`to_tsvector('simple', coalesce(body, ''))`. Search scopes each query to a
concrete corpus. PostgreSQL supplies candidates through full-text probes and
`ts_rank`. CTX scores token coverage at file level, applies path and identity
signals, then orders the returned spans. The public release uses text and exact
selectors. Its lexical score is an ordering signal. Embeddings and pgvector
are outside this retrieval path.

The checked-in definitions and retrieval implementation are the reference.
[Schema and search modes](https://github.com/glebvmx/ctx/blob/v0.1.2/ks/store.py) ·
[FTS and ranking](https://github.com/glebvmx/ctx/blob/v0.1.2/ks/fts.py) ·
[PostgreSQL text-search indexes](https://www.postgresql.org/docs/16/textsearch-indexes.html)

## Inspect a disposable quick-start database

Run these statements in `psql` after the showcase seeds the database and before
stopping it. They inspect the installed indexes and a representative candidate
query from the FTS stage.

```sql
SELECT tablename, indexname, indexdef
FROM pg_indexes
WHERE schemaname = 'public'
  AND tablename IN ('chunks', 'corpora', 'workspace_tasks', 'task_events')
ORDER BY tablename, indexname;

EXPLAIN (ANALYZE, BUFFERS)
SELECT repository, commit_sha, path, start_line, end_line
FROM chunks
WHERE corpus_id = (
    SELECT active_corpus_id FROM workspace_pointer WHERE workspace_id = 'example'
)
  AND body_tsv @@ to_tsquery('simple', 'retry');
```

PostgreSQL can choose a sequential scan for a tiny synthetic corpus. Use
representative corpus sizes and query shapes to measure indexing and retrieval
costs. The sample plan measures one SQL probe. End-to-end retrieval also
includes ranking and HTTP overhead.
[PostgreSQL query plans](https://www.postgresql.org/docs/16/using-explain.html)
