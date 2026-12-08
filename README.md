# CTX — Persistent Context Infrastructure for AI Agents

**English** · [Русский](README.ru.md)

CTX gives a new agent session access to project tasks, decisions and their sources. You host the API and PostgreSQL. Each search result points to lines in a specific Git commit.

## Engineering Memory in Action

**Why is the worker release blocked?** The task card says the retry delay is missing. A newer engineering record confirms that the worker already waits 30 seconds. The release is waiting for a failover rehearsal. The operator runbook can be updated today.

[Open the task and inspect the evidence](https://glebvmx.github.io/ctx/#task) · [Run the example locally](https://glebvmx.github.io/ctx/docs/) · [Read the example code](examples/engineering-workflow/run.py)

## Architecture and operations

```mermaid
flowchart LR
    Agent[Agent or CLI] --> API[CTX API]
    UI[Web Dashboard] --> API
    API --> PG[(PostgreSQL)]
    Git[Pinned Git sources] --> Import[Corpus import]
    Import --> PG
```

| Question | Guide |
| --- | --- |
| How does an agent recover state and verify a citation? | [Workspaces, tasks and retrieval](docs/architecture.md) |
| How does PostgreSQL select evidence? | [Schema, indexes and a query you can EXPLAIN](docs/postgresql.md) |
| How do I operate and recover a deployment? | [Readiness, recovery and a release incident](docs/operations.md) |

## Releases and contributions

Choose a [tagged release](https://github.com/glebvmx/ctx/releases/latest) for installation. The public `main` branch shows the v0.1.2 source and current project guides. To reproduce this example, clone that tag and follow the [PostgreSQL quick start](https://glebvmx.github.io/ctx/docs/).

```sh
git clone --branch v0.1.2 --single-branch https://github.com/glebvmx/ctx.git
cd ctx
```

Each protected release tag publishes a filtered source snapshot. GitHub Actions tests its public SHA. The [quality dashboard](https://glebvmx.github.io/ctx/quality/) links each attempt to its run. [Release pipeline](docs/ci.md) · [Test methodology](docs/test-methodology.md)

Report a reproducible issue or propose a change through the [contribution guide](CONTRIBUTING.md). For a security issue, use [private reporting](SECURITY.md). CTX is distributed under [Apache-2.0](LICENSE).
