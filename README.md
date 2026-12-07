# CTX — Persistent Context Infrastructure for AI Agents

Self-hosted context, knowledge and project state across agent sessions.

CTX provides AI agents with persistent, structured and retrievable engineering
context across sessions, projects and workflows.

[Live demo](https://glebvmx.github.io/ctx/) ·
[Documentation](https://glebvmx.github.io/ctx/docs/) ·
[Source](ks/) ·
[Runnable example](examples/engineering-workflow/) ·
[Release quality](https://glebvmx.github.io/ctx/quality/) ·
[Latest release](https://github.com/glebvmx/ctx/releases/latest)

## Documentation

- [Architecture and retrieval](docs/architecture.md) covers corpus imports, task state, workspaces and citations.
- [Infrastructure and operations](docs/operations.md) shows the runtime and release architecture, runner isolation, readiness and an incident walkthrough.
- [PostgreSQL storage and indexes](docs/postgresql.md) describes the schema, GIN full-text index, exact lookup indexes and an example query plan.
- [CI, release and Pages](docs/ci.md) explains both pipelines, release isolation, artifacts and failure recovery.
- [Test and release methodology](docs/test-methodology.md) explains the test suites, recorded showcase and published CI evidence.

## Engineering Memory in Action

An agent starts a fresh session and asks why automatic retry is blocked. CTX
recovers the project state, shows which release gate remains open, identifies
an independent task and retrieves the supporting record from the pinned
workspace corpus.

```mermaid
flowchart TD
    A[AI Agents] <--> B[CTX API]
    U[Web Dashboard] <--> B
    B --> C[Workspaces]
    C --> D[Project State]
    C --> E[Engineering Knowledge]
    C --> F[Text Retrieval]
    F --> E
```

This branch contains the public v0.1.2 source and examples. To reproduce a versioned build, choose its tag from [Releases](https://github.com/glebvmx/ctx/releases) and
substitute it for `v0.1.2` to try a different version.

```sh
version=v0.1.2
git clone --branch "$version" --single-branch https://github.com/glebvmx/ctx.git
cd ctx
```

Follow the [release quick start](https://github.com/glebvmx/ctx/blob/v0.1.2/README.md#quick-start).
The example uses a disposable PostgreSQL database and synthetic project data.
