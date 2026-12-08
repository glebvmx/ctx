# CTX — Persistent Context Infrastructure for AI Agents

**English** · [Русский](README.ru.md)

CTX gives a new agent session access to project tasks, decisions and their sources. You host the API and PostgreSQL. Each search result points to lines in a specific Git commit.

## Why CTX exists

CTX originated from a practical engineering need: maintaining continuity across AI-assisted development sessions.

As projects grow, agents lose context, repeat investigations, rely on outdated assumptions, and struggle to coordinate engineering decisions.

CTX was built before undertaking larger infrastructure projects to provide a persistent, shared and verifiable source of engineering context independent of any specific agent, model or project.

Today, CTX is actively used in its author's own engineering workflows, including the development and maintenance of CTX itself.

## Ask CTX about Linux stable

**When a Linux network block device disconnects, does the driver notify every connection?**

> When disconnecting, Linux sends the NBD_CMD_DISC command across all configured connections.

Gemini 3.8 Flash generated this answer from five passages retrieved by CTX from Linux 6.12.113. Follow the citation to see the command assignment and the send loop. [Read the cited lines](https://github.com/gregkh/linux/blob/7fdb7c1824a1f9979d648d7ae28ac446bcee9c6e/drivers/block/nbd.c#L1333-L1346) · [Inspect the recording](examples/linux-stable/record.json) · [Repeat the retrieval locally](examples/linux-stable/README.md)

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

Choose a [tagged release](https://github.com/glebvmx/ctx/releases/latest) for the application. The Linux walkthrough in this branch uses the v0.1.2 engine. Its recording and verification script were added after that tag. The [v0.1.2 quick start](https://glebvmx.github.io/ctx/docs/) exercises the original task workflow.

Each protected release tag publishes a filtered source snapshot. GitHub Actions tests its public SHA. The [quality dashboard](https://glebvmx.github.io/ctx/quality/) links each attempt to its run. [Release pipeline](docs/ci.md) · [Test methodology](docs/test-methodology.md)

Report a reproducible issue or propose a change through the [contribution guide](CONTRIBUTING.md). For a security issue, use [private reporting](SECURITY.md). CTX is distributed under [Apache-2.0](LICENSE).
