# CI, release and Pages

[Русский](ru/ci.md)

The private GitLab project is the source authority. GitHub carries the
filtered release snapshots, public verification and static website. The
public main branch provides a browsable source tree and updated documentation.
Use the release tag when you need to reproduce a specific build.

## GitLab produces and publishes a snapshot

| Job | Input and verification | Output and permissions |
| --- | --- | --- |
| `public:verify` | A merge request touching the export, or a push of a protected stable release tag. Reads the committed allowlist, rewrites approved synthetic fixtures and creates a public commit in a separate Git object database. Scans the tree, Git objects and both source archive formats. Builds and tests the filtered tree with disposable PostgreSQL. | Public commit SHA for the publisher. This job uses no GitHub write credential. |
| `public:publish` | A protected `vMAJOR.MINOR.PATCH` tag pushed to the source project. Rebuilds the export and compares the public SHA with the verification result. | Pushes one explicit public tag and creates its GitHub Release. The publish credential is a protected project File variable scoped to the release environment. The job is serialized in GitLab. |

A branch push, merge request, arbitrary tag or manually triggered pipeline
does not publish a release. The public tag points to the independent public
commit. The export omits private commits, branches and history.
The root commit identity and date are deterministic for the source input.
A resumed publisher checks the existing tag and completes a matching
Release. A conflicting tag stops the job.

## GitHub verifies and reports on the published SHA

| Job | Trust boundary | Work |
| --- | --- | --- |
| `verify` | Dedicated release-only runner in an isolated VM, with `contents: read`. | Clones the release tag anonymously and verifies its checkout SHA. Builds and installs the wheel, starts disposable PostgreSQL, runs pytest and the HTTP showcase, and performs a PyPI dependency audit. |
| `archive` | GitHub-hosted runner, with `actions: read` and `contents: write`. | Saves the sanitized run report as a versioned Release asset. A retry of the same key checks the existing bytes. |
| `deploy` | GitHub-hosted runner, with Pages and OIDC permissions in the deployment environment. | Rebuilds the static site from published Release assets and Actions metadata. Uploads and deploys the Pages artifact under a serialized deployment group. |

The test job receives no publish PAT, OAuth client secret or host Docker
socket. External pull requests do not use the release runner. Jobs use the
workflow definition from the public release tree.
[Published workflow](https://github.com/glebvmx/ctx/blob/v0.1.2/.github/workflows/release.yml)

The Linux stable example adds a keyless replay check to the release workflow. The recorded completion is public. A fresh database imports two upstream files by commit, then the check verifies retrieval and citation hashes. The v0.1.2 Actions result predates this check. [Linux example](../examples/linux-stable/README.md)

## Verify a public build

1. Open the [release](https://github.com/glebvmx/ctx/releases/tag/v0.1.2) and
   identify the public commit SHA. The release source archives come from
   that tag.
2. Open the [quality dashboard](https://glebvmx.github.io/ctx/quality/) and
   find the record with the same tag and public SHA.
3. Follow the run link and compare the attempt number, test outcomes,
   showcase result and dependency scan with the JSON Release asset named
   for that tag, SHA, run and attempt.
4. Inspect the result status before relying on a count. An incomplete run
   can have no test report. A completed dependency scan reports advisory
   findings independently of the pytest result.

The history preserves the startup failure, the PostgreSQL initialization failure
and the successful recovery for v0.1.2. All three concern the same immutable
public tag. See the incident walkthrough for what changed in the recovery
workflow and how temporary permissions were removed.
[Infrastructure and operations](operations.md) · [Test methodology](test-methodology.md)
