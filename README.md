# CTX — Persistent Context Infrastructure for AI Agents

**English** · [Русский](README.ru.md)

CTX gives a new agent session access to project tasks, decisions and their sources. You host the API and PostgreSQL. Each search result points to lines in a specific Git commit.

Namespaces group corpora, tasks and operational context.

## Why CTX exists

CTX originated from a practical engineering need: maintaining continuity across AI-assisted development sessions.

As projects grow, agents lose context, repeat investigations, rely on outdated assumptions, and struggle to coordinate engineering decisions.

CTX was built before undertaking larger infrastructure projects to provide a persistent, shared and verifiable source of engineering context independent of any specific agent, model or project.

Today, CTX is actively used in its author's own engineering workflows, including the development and maintenance of CTX itself.

## Ask CTX about Linux stable

**When a Linux network block device disconnects, does the driver notify every connection?**

> When disconnecting, Linux sends the NBD_CMD_DISC command across all configured connections.

The driver sets the command type at line 1335, loops over the connections at line 1341 and calls `sock_xmit` at line 1346. Gemini 3.8 Flash answered from five passages that CTX 0.1.2 retrieved from Linux 6.12.113. Release v0.2.0 includes the recording and replay script. [Read the cited lines](https://github.com/gregkh/linux/blob/7fdb7c1824a1f9979d648d7ae28ac446bcee9c6e/drivers/block/nbd.c#L1333-L1346) · [Inspect the recording](examples/linux-stable/record.json) · [Walk through retrieval and generation](examples/linux-stable/README.md)

## Install CTX and verify the Linux citation

The commands below use the published v0.2.0 tag. If you already have a release checkout containing this example, start with the `python3 -m venv` line in its root. You need Python 3.10+, Git, Bash, Docker and access to GitHub, PyPI and Docker Hub. [Release list](https://github.com/glebvmx/ctx/releases)

```sh
git clone --branch v0.2.0 --single-branch https://github.com/glebvmx/ctx.git &&
  cd ctx &&
  python3 -m venv .venv &&
  . .venv/bin/activate &&
  python -m pip install . &&
  bash examples/linux-stable/replay.sh
```

The replay starts a disposable PostgreSQL database, checks the passages against the pinned Linux commit and prints both recorded answers and the verified citation. Only generating a new answer requires a model API key.

## Architecture and operations

```mermaid
flowchart LR
    Agent[Agent or CLI] --> API[CTX API]
    UI[Web Dashboard] --> API
    API --> PG[(PostgreSQL)]
    Git[Pinned Git sources] --> Import[Corpus import]
    Import --> PG
```

| What would you like to do? | Guide |
| --- | --- |
| Run the task workflow on a disposable database | [Task quick start for v0.2.0](https://github.com/glebvmx/ctx/blob/v0.2.0/README.md#task-workflow-quick-start) |
| Recover project state and verify a citation | [Architecture, tasks and retrieval](docs/architecture.md) |
| Inspect stored evidence and its query plan | [PostgreSQL schema, indexes and EXPLAIN](docs/postgresql.md) |
| Configure the API and read-only Web Dashboard | [Data and access](https://github.com/glebvmx/ctx/blob/v0.2.0/README.md#data-and-access) · [GitHub and GitLab sign-in](https://github.com/glebvmx/ctx/blob/v0.2.0/README.md#web-dashboard) |
| Check readiness or restore a deployment | [Infrastructure and operations](docs/operations.md) |
| Trace a release and reproduce its checks | [Release pipeline](docs/ci.md) · [Test methodology](docs/test-methodology.md) · [Test commands](https://github.com/glebvmx/ctx/blob/v0.2.0/README.md#tests) |

## Releases and contributions

[Live demo](https://glebvmx.github.io/ctx/) · [Documentation](https://glebvmx.github.io/ctx/docs/) · [Upgrade to namespaces](docs/operations.md#upgrade-to-namespaces)

Each protected release tag publishes a filtered source snapshot. GitHub Actions tests its public SHA. The quality dashboard links each attempt to its run. [Tagged releases](https://github.com/glebvmx/ctx/releases/latest) · [Release quality](https://glebvmx.github.io/ctx/quality/)

For a reproducible issue or a proposed change, include the affected tag and a synthetic example. Use private reporting for security issues. [Contribution guide](CONTRIBUTING.md) · [Private reporting](SECURITY.md) · [Apache-2.0 license](LICENSE)
