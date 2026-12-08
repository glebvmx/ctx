# Test and release methodology

[Русский](ru/test-methodology.md)

## What the public checks measure

The release workflow anonymously clones the published tag, compares its SHA
with the expected public commit and builds a wheel. The test runner starts
disposable PostgreSQL, installs the wheel and runs pytest and the HTTP
showcase. The release workflow keeps raw logs, JUnit output and credentials
out of the public metrics. The quality page reads sanitized reports keyed by
tag, commit SHA, Actions run and attempt.

| Check | Evidence |
| --- | --- |
| Retrieval | Full-text and exact search, valid line ranges, stable corpus pins, source identity and content hashes |
| Namespace access | Access with the assigned principal, rejection of corpus reads across namespaces and scoped task and context operations |
| Task and context state | Expected versions, dependencies, lifecycle transitions, revision history and evidence links |
| Dashboard and OAuth | Read-only task views, scoped access, GitLab compatibility and GitHub callbacks via a mocked provider |
| Engineering showcase | A fresh client finds the expected source in the selected namespace, reconstructs the blocker and finds the independent task. A second namespace sees its own policy and gets HTTP 403 when it requests the other corpus |
| Dependencies | pip-audit queries PyPI's advisory data for installed third-party packages and reports findings or an unavailable scan |

The scenario asserts source identity, content hash, grant behavior and task
state. Its replay comes from an actual run over the HTTP API. This is a
functional fixture with synthetic data. It provides no production throughput,
latency or model-answer quality measurement.

## Linux stable model replay

The Linux example indexes two files from the Linux 6.12.113 commit and ranks passages with the CTX PostgreSQL search engine. Gemini received the retrieved text and line numbers through OpenRouter. Verification repeats the query, compares the ordered passage hashes with Git, checks the cited range for the command and send loop, and checks the fingerprint of the reviewed recording. The public release runner needs GitHub access and a disposable PostgreSQL database. Generation is an explicit operator action outside CI. [Walkthrough](../examples/linux-stable/README.md)

## Reproduce the checks

Clone the release tag and use the disposable setup in the
[release README](https://github.com/glebvmx/ctx/blob/v0.1.2/README.md). Run
`python examples/engineering-workflow/run.py` for the showcase. For the suite,
install `.[server,test]` in a fresh virtual environment and run
`CTX_INSTALLED_BIN="$(command -v ctx)" python -m pytest -q` after activating that
environment. The pytest fixtures create and drop database data. Use their
disposable PostgreSQL container or a separate empty test database.

## Read the evidence

The [quality dashboard](https://glebvmx.github.io/ctx/quality/) distinguishes the
latest release, latest attempt and last success. It displays tests by outcome,
line coverage, suite counts, scenario result and dependency findings. A job
that stops before producing a report appears as incomplete. Use the linked
Actions run and Release asset to check the exact SHA and attempt. A failed
attempt remains visible after a passing recovery.

The verified v0.1.2 run passed 119 tests with 74.47% line coverage and completed
the HTTP showcase. The dependency scan reported 14 advisory entries. Earlier
attempts for that same release stopped during workflow startup and database
initialization.
[Verified Actions run](https://github.com/glebvmx/ctx/actions/runs/47910859358) ·
[Release and machine-readable assets](https://github.com/glebvmx/ctx/releases/tag/v0.1.2)
