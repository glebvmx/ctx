# Infrastructure and operations

[Русский](ru/operations.md)

CTX has two independently operated surfaces. A self-hosted installation runs a
Python API and PostgreSQL. The public showcase is a static replay on GitHub
Pages. The showcase reads its published evidence at build time and serves
HTML without a production API or database connection.

## Runtime topology

```mermaid
flowchart TD
    Agent[Agent or CLI] --> TLS[HTTPS reverse proxy]
    Browser[Browser] --> TLS
    TLS --> App[CTX HTTP API and optional Dashboard]
    App --> Workers[Bounded database work queue]
    Workers --> PG[(PostgreSQL writer)]
    Import[Trusted import and migration tools] --> PG
    App -. request events .-> Journal[Local systemd journal]
```

Run the API behind an HTTPS proxy. It binds to loopback by default and requires
a PostgreSQL DSN and an HTTP principal file. The optional Dashboard uses OAuth
and server-side namespace grants. Keep database credentials, principal
configuration and OAuth secrets on the operator side of the deployment.

PostgreSQL is the durable state. It holds imported Git text, search indexes,
manifests, active and previous corpus pointers, tasks, events and operational
context revisions. The application process can be replaced if it reconnects to
the same initialized database and receives the intended configuration. Schema
initialization and migrations run as trusted operator actions.

For backup and recovery, the data to protect is PostgreSQL plus the separately
managed configuration needed to reconnect and restore grants. A restore drill
can use an isolated database to check the schema, namespace corpus pointers, a known
citation and the corresponding task and context revisions before exposing
traffic. The public repository supplies an isolated quick start and test
fixtures. A deployment's backup schedule, recovery objectives and availability
targets are operator decisions.
[PostgreSQL storage and indexes](postgresql.md)

## Upgrade to namespaces

Before upgrading from an earlier release, verify a PostgreSQL backup and stop API, corpus jobs and other clients that write to the database. Keep a copy of the old application and access configuration for rollback. With the new package installed and `KS_PG_DSN` set to the intended database, run:

```sh
python -m ks.migrate_ops --tasks
```

The migration preserves IDs, pointers, task history and revisions. For a database with previous Git plan imports, add `--plan-sources plans.json`. Build the JSON array from the original Git revisions. Each entry contains the `source` object from `workspace_plan_imports` (or `namespace_plan_imports` if the schema was already renamed) and a `plan` object parsed from the YAML at that source's `project`, `commit_sha` and `path`. Keep the bundle private. A missing source for an unmigrated receipt or a digest mismatch rolls back the database migration. Existing receipts keep their recorded hashes and revisions.

Run the same command with the bundle when upgrading a v0.2.0 database if namespaces have previously been renamed. To replay a receipt after a namespace rename, use the current namespace in the request and the original Git source and commit. An ambiguous replay returns a conflict before changing the database.

Back up each client's saved session directory and run this command before starting the new client.

```sh
python -m ks.migrate_ops --session-dir ~/.ks/sessions
```

This converts the stored selector and preserves session IDs, revisions, notes and context. After an error, check the state before retrying. If a database failure requires restoring the backup, restore the matching application and configuration before reopening writes.

Update principal JSON from `workspaces` to `namespaces`, the CLI flag to `--namespace`, and any `KS_WORKSPACE` selector to `KS_NAMESPACE`. HTTP uses `/v1/namespaces/`, the `namespace` request field and the `X-KS-Namespace` header. Plan and manifest files use the `namespace` key. Update proxy routes and clients before reopening traffic. Verify the same active corpus and citation, reading tasks and context, and HTTP 403 when requesting another namespace's corpus. [API specification](openapi/v1.yaml)

## Signals and failure handling

| Signal | What it means |
| --- | --- |
| `GET /healthz` | The HTTP process answers. It returns the application liveness status and request ID. |
| `GET /readyz` | A bounded worker can reach PostgreSQL and the connection reports it is on a writer. Database failures and worker pressure surface as HTTP 503 on this probe. |
| Request ID | Correlates HTTP responses with optional request events. |
| Search phase times | With `KS_HTTP_OBSERVABILITY=1`, the service can emit best-effort journal events with worker wait, phase timings and outcomes. Search event fields summarize the request without logging the raw query. |
| Golden scenario | A synthetic request exercises task state, a pinned FTS search, citation verification and the namespace boundary. |

For a runtime drill, compare liveness with readiness, then verify writer
selection and database connectivity. If readiness is healthy but search is
slow, compare worker wait with search phase timings. Reproduce the query plan
on a representative corpus before attributing the delay to a missing index.
Use error and latency distributions from your installation before setting an
SLO. The test wall time and tiny demo query plan are functional evidence.

[Health endpoints and HTTP configuration](https://github.com/glebvmx/ctx/blob/v0.1.2/ks/http_app.py) ·
[Request events](https://github.com/glebvmx/ctx/blob/v0.1.2/ks/http_observability.py)

## Public delivery topology

```mermaid
flowchart LR
    Source[Protected tag in private source repository] --> Export[Allowlisted and scanned export]
    Export --> Public[Independent public Git commit and tag]
    Public --> Verify[GitHub Actions in an isolated runner VM]
    Verify --> Evidence[Sanitized versioned Release assets]
    Public --> Evidence
    Evidence --> Pages[GitHub-hosted Pages deployment]
    Pages --> Visitor[Anonymous showcase, quality and docs]
```

The source pipeline constructs a separate Git object database and exports the
allowlisted tree from a specific source commit. The publisher compares the
public SHA with the verified export before pushing the explicit tag. A retry
can complete the Release for an existing tag with the same public SHA. A tag
pointing elsewhere stops the publisher.

The GitHub test job checks out the public tag anonymously and runs against a
disposable PostgreSQL instance in an isolated VM. The VM runs the release
workflow under a dedicated account with restricted egress. The test job has no
release credential, host Docker socket or private source checkout. External PR
workflows are outside this runner's release trigger. Separate GitHub-hosted
jobs persist sanitized reports and deploy Pages, with write permissions scoped
to their respective steps in delivery.

GitHub Release assets are durable evidence keyed by tag, public SHA, run ID and
attempt. This lets Pages rebuild from published reports after transient CI
artifacts expire. QA results and the website can be recovered independently of
the source release.
[CI, release and Pages](ci.md) · [Test and release methodology](test-methodology.md) · [Quality history](https://glebvmx.github.io/ctx/quality/)

## Incident walkthrough for v0.1.2

The source release and anonymous quick start passed while GitHub Actions
failed before assigning jobs during a provider incident. The startup failure
was preserved in the public history. A separate recovery workflow checked out
the original public SHA. Its first test attempt exposed a second issue.
Redirecting `initdb` output into its target directory created a file before
PostgreSQL checked that the directory was empty. Moving the log to runner
scratch space let the same release pass on the isolated runner.

The passing recovery retained the earlier attempts, published the exact run
report and deployed Pages. The public tag kept the same SHA. The temporary
recovery permissions and branch were removed after deployment.
[Startup failure](https://github.com/glebvmx/ctx/actions/runs/47900792274) ·
[Database initialization failure](https://github.com/glebvmx/ctx/actions/runs/47910443155) ·
[Successful recovery](https://github.com/glebvmx/ctx/actions/runs/47910859358)
