# CTX

**Persistent Context Infrastructure for AI Agents**

Self-hosted context, knowledge and project state across agent sessions.

CTX provides AI agents with persistent, structured and retrievable engineering
context across sessions, projects and workflows.

```mermaid
flowchart TD
    A[AI Agents] <--> B[CTX API]
    U[Web Dashboard] <--> B
    B --> C[Namespaces]
    C --> D[Project State]
    C --> E[Engineering Knowledge]
    C --> F[RAG Retrieval]
    F --> E
```

## Engineering Memory in Action

An agent starts a fresh session and asks, “Why is automatic retry blocked?”
CTX returns the saved blocker, the task history and a line-level citation from
the Git snapshot pinned to the workspace. The agent can read the original
fragment and verify its commit SHA and content hash.

See the [latest release](https://github.com/glebvmx/ctx/releases/latest) for the
runnable showcase, quick start and tests.

```sh
version=v0.1.0
git clone --branch "$version" --single-branch https://github.com/glebvmx/ctx.git
cd ctx
```

Use a tag from [Releases](https://github.com/glebvmx/ctx/releases) to check out a different version.
