# CTX — Persistent Context Infrastructure for AI Agents

**English** · [Русский](README.ru.md)

CTX gives a new agent session access to project tasks, decisions and their sources. You host the API and PostgreSQL. Each search result points to lines in a specific Git commit.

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

[Architecture](docs/architecture.md) · [Infrastructure and operations](docs/operations.md) · [PostgreSQL and indexes](docs/postgresql.md) · [CI and releases](docs/ci.md) · [Test methodology](docs/test-methodology.md)

## Task workflow quick start

Choose a tag from the [release list](https://github.com/glebvmx/ctx/releases) and replace `RELEASE_TAG` below.

```sh
git clone --branch RELEASE_TAG --single-branch https://github.com/glebvmx/ctx.git
cd ctx
```

You need Python 3.10+, Git, and PostgreSQL
16. The commands below use Docker to start a disposable local database and bind
the API to loopback. Installing the package fetches dependencies from PyPI.

```sh
docker run --rm -d --name ctx-demo-db \
  -e POSTGRES_PASSWORD=ctx-demo -e POSTGRES_DB=ctx_demo \
  -p 127.0.0.1:55432:5432 postgres:16-alpine
python3 -m venv .venv
. .venv/bin/activate
python -m pip install '.[server]'
export KS_PG_DSN=postgresql://postgres:ctx-demo@127.0.0.1:55432/ctx_demo
python examples/engineering-workflow/run.py
```

The demo seeds a blocked task and a retry policy, then queries CTX through the
same HTTP endpoints a new agent session would use. Look for the task marked
`[blocked]`, the citation to `retry-policy.txt:1-3`, and
`Other workspace: HTTP 403`.

Remove the demo database with `docker stop ctx-demo-db`. Use a fresh disposable
database for each run.

## Data and access

PostgreSQL holds imported source text, its full-text index, active corpus
pointers, context revisions, and task state. Source clients pin a corpus and get
back repository names, Git SHAs and line ranges. Retrieval uses PostgreSQL
full-text, path and symbol search where supported by the source type. It needs
no model, embedding service, or API key from a third party.

HTTP bearer principals bind requests to server-configured workspaces. Context and
task operations also check operation scopes, and context operations check
environment grants. These are application-level boundaries in one service and
database. Run administrative import tools with trusted database access. The demo
generates its bearer credentials locally and deletes them on exit.

Run `python -m ks.http_app` with `KS_PG_DSN` and
`KS_HTTP_PRINCIPALS_FILE` after provisioning the schema. The example shows both
steps. For remote HTTP access, put the service behind a TLS reverse proxy and
manage the principal file and database credentials outside the checkout.

## Web Dashboard

The optional read-only Dashboard accepts GitLab or GitHub OAuth. Serve CTX
behind HTTPS and set `KS_DASHBOARD_CONFIG_FILE` to an operator-managed JSON file.
For GitHub, register an OAuth App with callback
`https://YOUR-CTX-HOST/dashboard/auth/github/callback`. Supply
`CTX_GITHUB_CLIENT_ID` and `CTX_GITHUB_CLIENT_SECRET` to the backend.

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

The database fixtures create and drop test data. See [CONTRIBUTING](CONTRIBUTING.md)
for the contribution workflow.
