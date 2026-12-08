# CTX architecture

[Русский](ru/architecture.md)

This guide describes the public v0.1.2 implementation. CTX is a Python service
with a FastAPI HTTP API, a CLI, a read-only Web Dashboard and a PostgreSQL
database. An agent can recover a project's tasks and operational context and
retrieve line-level citations from a pinned Git corpus in a new session.

[Infrastructure and operations](operations.md) describes the runtime topology,
release isolation, operational signals and a real delivery incident.

## From source commit to citation

1. An import names each Git repository and exact commit SHA. The corpus ID comes
   from a canonical manifest of sources, build settings and parser versions.
   The importer checks paths and file eligibility, reads UTF-8 Git blobs from
   the specified commit and stores the full text and chunks.
2. Plain text uses non-overlapping 80-line windows. Supported parsers can add
   symbol spans. Each stored span has a repository, commit, path, line range
   and content hash.
3. A new corpus starts as a candidate. The example verifies every chunk against
   its stored blob, marks the gates passed and promotes the candidate with an
   expected active corpus value. The namespace pointer records the active and
   previous corpora. Promotion and rollback update state transactionally.
4. An HTTP client resolves the namespace's active corpus ID and pins that concrete
   `corpus_id` for search. `POST /v1/search` returns ranked citations and chunk
   IDs. `GET /v1/corpora/{corpus_id}/chunks/{chunk_id}` returns the cited text and
   hash for verification. Explicit pins keep the evidence stable if the
   namespace's active pointer changes during a session.

Implementation references for this release.
[Importer](https://github.com/glebvmx/ctx/blob/v0.1.2/ks/import_corpus.py) ·
[HTTP API](https://github.com/glebvmx/ctx/blob/v0.1.2/ks/http_app.py) ·
[OpenAPI specification](https://github.com/glebvmx/ctx/blob/v0.1.2/docs/openapi/v1.yaml)

## State and evidence

Task state and history live beside the corpus. The task board records a version
and an event for each change. Updates check the expected version. A prerequisite
must be done before the board considers a dependent task eligible to claim.
Operational context is stored by namespace and environment with a current
revision, revision history and explicit evidence references. An agent can read
these alongside the corpus to distinguish a stale task description from newer
evidence and a still-open release gate.

The showcase demonstrates this with synthetic data. The release depends on a
failover rehearsal even though the retry delay is already implemented. An
independent documentation task can start immediately. The recorded run uses a
fresh process and verifies sources over HTTP. The client renders a
deterministic summary from the API responses.

<a name="workspaces-and-access"></a>

## Namespaces and access

A namespace groups corpora, tasks and operational context. The HTTP API calls
it a `workspace`, the PostgreSQL schema uses `workspace_id`, and the CLI takes
`--workspace`.

Server-configured bearer principals bind requests to namespace grants. Task
and context routes also check operation scopes, and operational context checks
environment grants. Search and chunk reads check corpus ownership in the
resolved namespace. Dashboard access maps provider IDs to explicit read-only
namespace grants. GitLab and GitHub account IDs are evaluated in separate grant maps.

These checks enforce boundaries at the application layer. A deployment shares
one PostgreSQL service across its namespaces. Administrative import tools use
trusted database access. CTX supplies retrieval and citations for an agent to
use. Model execution, embeddings and semantic ranking are outside this
release's runtime.

[PostgreSQL and indexes](postgresql.md) · [Test methodology](test-methodology.md) ·
[Recorded showcase](https://glebvmx.github.io/ctx/)
