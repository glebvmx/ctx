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

The driver sets the command type at line 1335, loops over the connections at line 1341 and calls `sock_xmit` at line 1346. Gemini 3.8 Flash answered from five passages that CTX 0.1.2 retrieved from Linux 6.12.113. Release v0.1.3 includes the recording and replay script. [Read the cited lines](https://github.com/gregkh/linux/blob/7fdb7c1824a1f9979d648d7ae28ac446bcee9c6e/drivers/block/nbd.c#L1333-L1346) · [Inspect the recording](examples/linux-stable/record.json) · [Walk through retrieval and generation](examples/linux-stable/README.md)

## Install CTX and verify the Linux citation

The commands below use the v0.2.1 tag. If you already have a release checkout containing this example, start with the `python3 -m venv` line in its root. You need Python 3.10+, Git, Bash, Docker and access to GitHub, PyPI and Docker Hub. [Release list](https://github.com/glebvmx/ctx/releases)

```sh
git clone --branch v0.2.1 --single-branch https://github.com/glebvmx/ctx.git &&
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

[Architecture](docs/architecture.md) · [Infrastructure and operations](docs/operations.md) · [PostgreSQL and indexes](docs/postgresql.md) · [CI and releases](docs/ci.md) · [Test methodology](docs/test-methodology.md)

## Task workflow quick start

From the `ctx` directory in the same shell with `.venv` active, run the commands below. This scenario needs the HTTP server dependencies and an empty local PostgreSQL 16 database. It binds the database and API to loopback.

```sh
python -m pip install '.[server]'
docker run --rm -d --name ctx-demo-db \
  -e POSTGRES_PASSWORD=ctx-demo -e POSTGRES_DB=ctx_demo \
  -p 127.0.0.1:55432:5432 postgres:16-alpine
export KS_PG_DSN=postgresql://postgres:ctx-demo@127.0.0.1:55432/ctx_demo
python examples/engineering-workflow/run.py
```

The new session reads `Enable automatic retries [blocked]` and checks `retry-policy.txt:1-3`. The worker already enforces the 30-second retry delay. Release acceptance is waiting on a separate failover rehearsal. `Next task: Update the operator runbook` identifies independent work. `Other namespace: HTTP 403` confirms a token scoped to one namespace cannot read the other namespace's corpus. [Scenario code](examples/engineering-workflow/run.py)

Keep the database running to inspect its SQL plan. When finished, run `docker stop ctx-demo-db` and `unset KS_PG_DSN`. Create a fresh database for another run. [Inspect the query plan](docs/postgresql.md)

## Data and access

[Upgrade from the workspace schema](docs/operations.md#upgrade-to-namespaces)

PostgreSQL holds imported source text, its full-text index, active corpus
pointers, context revisions, and task state. Source clients pin a corpus and get
back repository names, Git SHAs and line ranges. Retrieval uses PostgreSQL
full-text, path and symbol search where supported by the source type. It needs
no model, embedding service, or API key from a third party.

HTTP bearer principals bind requests to namespaces configured on the server. Context and
task operations also check operation scopes, and context operations check
environment grants. These are application-level boundaries in one service and
database. Run administrative import tools with trusted database access. The demo
generates its bearer credentials locally and deletes them on exit.

Run `python -m ks.http_app` with `KS_PG_DSN` and
`KS_HTTP_PRINCIPALS_FILE` after provisioning the schema. The example shows both
steps. For remote HTTP access, put the service behind a TLS reverse proxy and
manage the principal file and database credentials outside the checkout.

## Web Dashboard

The optional read-only Dashboard at `/dashboard` accepts GitLab or GitHub OAuth. Serve CTX
behind HTTPS and set `KS_DASHBOARD_CONFIG_FILE` to an operator-managed JSON file.
For GitHub, register an OAuth App with callback
`https://YOUR-CTX-HOST/dashboard/auth/github/callback`. Supply
`CTX_GITHUB_CLIENT_ID` and `CTX_GITHUB_CLIENT_SECRET` to the backend.
If your deployment supplies a protected configuration file, set
`github_credentials` in that file with `client_id` and `client_secret` instead.
For a restricted network, this object can also include `proxy` with the URL
and port of a trusted HTTP or HTTPS proxy for the GitHub token and identity requests.

```json
{
  "origin": "https://ctx.example.org",
  "session_key": "<32 random bytes in hex>",
  "github_access": {"12345678": ["example"]}
}
```

Generate the session key with `openssl rand -hex 32`. Use a single Dashboard
process for one-use OAuth state. GitHub grants are keyed by numeric account ID.
For GitLab, supply the HTTPS `issuer`, OAuth `client_id` and `client_secret`,
and GitLab user ID grants in `access`. Its callback remains
`/dashboard/auth/callback`. The quick start needs neither provider.

## Tests

The tests start their own disposable PostgreSQL container when no DSN is set.

```sh
unset KS_PG_DSN
python -m pip install '.[server,test]'
CTX_INSTALLED_BIN="$(command -v ctx)" python -m pytest -q
```

The database fixtures create and drop test data. Check the pytest summary for skipped tests. The release quality dashboard ties the results to a tag, SHA and Actions run attempt. [Test methodology](docs/test-methodology.md) · [Release quality](https://glebvmx.github.io/ctx/quality/)

For a reproducible issue or a proposed change, include the affected tag and a synthetic example. Use private reporting for security issues. [Contribution guide](CONTRIBUTING.md) · [Private reporting](SECURITY.md) · [Apache-2.0 license](LICENSE)
