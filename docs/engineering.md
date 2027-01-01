# CTX engineering guide

[Overview](../README.md) · [Architecture](architecture.md) · [PostgreSQL](postgresql.md) · [Operations](operations.md) · [Release CI](ci.md) · [Test methodology](test-methodology.md)

## From a Git revision to a cited answer

```mermaid
flowchart TD
    Git[Repository and exact commit] --> Import[Import and validate chunks]
    Import --> DB[(PostgreSQL)]
    Agent[New agent session] --> API[HTTP API]
    Web[Web Dashboard] --> API
    API --> DB
```

The importer reads files at the selected commit. For plain text it stores 80-line windows with the repository, revision, path, line range and content hash. A validated corpus can become active in a namespace.

The client sends the active `corpus_id` to `POST /v1/search` and retrieves the text and hash via `GET /v1/corpora/{corpus_id}/chunks/{chunk_id}`. Keeping the corpus ID lets you check citations after another corpus becomes active. Tasks, events and context revisions are separate records. Updates require the expected task version.

In the [v0.1.2 task example](../examples/engineering-workflow/run.py), a task, a later note and a release dependency supply three facts. A separate process checks their sources over [HTTP](openapi/v1.yaml) and fills a template. Lexical search needs no embeddings, pgvector or LLM.

The [Linux stable example](../examples/linux-stable/README.md) retrieves driver and header excerpts with PostgreSQL full-text search. Gemini receives only the question and public excerpts with line numbers. The recording stores the response, model and hashes. CI checks retrieval and citation without calling the model.

## Choosing an index

| Object | Purpose |
| --- | --- |
| `chunks_fts_gin` | GIN on stored `body_tsv` for the `@@` predicate |
| `chunks_path_idx`, `chunks_symbol_idx` | B-tree lookup by exact path or symbol within a corpus |
| `corpora_one_active_per_namespace` | Partial unique index allowing one active corpus per namespace |
| `namespace_pointer` | Active and previous corpus identifiers |

Use the [v0.2.0 task quick start](https://github.com/glebvmx/ctx/blob/v0.2.0/README.md#task-workflow-quick-start). After seeding the database and before stopping it, open `psql` on that database to inspect one retrieval step.

```sql
EXPLAIN (ANALYZE, BUFFERS)
SELECT path, start_line, end_line
FROM chunks
WHERE corpus_id = (
    SELECT active_corpus_id FROM namespace_pointer WHERE namespace_id = 'example'
)
AND body_tsv @@ to_tsquery('simple', 'retry');
```

For the small v0.1.2 corpus, PostgreSQL 16 used a B-tree lookup by corpus followed by a full-text filter. The plan can vary with data size and distribution. [Schema](../ks/store.py) · [Ranking](../ks/fts.py)

## Operations and access

The Python API behind the HTTPS proxy limits the PostgreSQL request queue. `GET /healthz` checks process availability. `GET /readyz` checks access to a writable database. Distinguish a full queue from a database outage using the [health checks](../ks/http_app.py).

Back up PostgreSQL and the access configuration. Verify active corpora, a known citation, task history and access from two namespaces on a separate restored database. Operators set the backup interval and recovery objectives. See [Operations](operations.md).

The API enforces namespace permissions and requires scopes for task and context operations. The read-only dashboard has separate user permissions. For GitHub sign-in, register an OAuth App with callback `https://YOUR-CTX-HOST/dashboard/auth/github/callback`. Configure `CTX_GITHUB_CLIENT_ID` and `CTX_GITHUB_CLIENT_SECRET` on the backend. In the file selected by `KS_DASHBOARD_CONFIG_FILE`, set an HTTPS `origin`, a hex `session_key` from 32 random bytes and a `github_access` namespace list for each numeric GitHub ID. Use a single dashboard process for single-use OAuth state. The public Pages demo allows anonymous access.

## Release checks

1. After upstream review, a protected `vMAJOR.MINOR.PATCH` tag triggers a filtered source snapshot in GitLab. The pipeline checks the tree, archives and tests. The public tag points to a separate commit.
2. On GitHub the isolated `verify` job clones the tag anonymously, verifies the revision, builds a wheel and runs PostgreSQL tests and an HTTP scenario. Dependency checks report separately.
3. The `archive` job attaches sanitized JSON to the release. Reports identify the tag, public commit, run and attempt. The `deploy` job publishes static pages linking metrics to runs.

The first v0.1.2 attempt stopped before jobs were assigned. Recovery exposed a second failure. The shell had placed a log inside the empty directory required by `initdb`. After moving the log, 119 tests passed at the original public commit with 74.47% line coverage. The HTTP scenario passed and the dependency audit reported 14 entries. [Run](https://github.com/glebvmx/ctx/actions/runs/47910859358) · [History](https://glebvmx.github.io/ctx/quality/) · [Release JSON](https://github.com/glebvmx/ctx/releases/tag/v0.1.2)

## Reproducing the tests

Activate a virtual environment in the tag checkout and start Docker. With no DSN the fixtures start a dedicated PostgreSQL instance. Check the skipped count in the pytest summary.

```sh
unset KS_PG_DSN
python -m pip install '.[server,test]'
CTX_INSTALLED_BIN="$(command -v ctx)" python -m pytest -q
```

These tests cover search scope, source IDs and content, task versions, API access and OAuth with a test provider. Synthetic test duration does not measure production search latency. See [Test methodology](test-methodology.md).
