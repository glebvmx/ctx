"""HTTP request bounds. Stdio search/get stay unlimited except existing store checks.

Lengths are for a read-only JSON API on a 4 vCPU guest, not a public crawler.
"""

from __future__ import annotations

# corpus_id is ks-c- + 32 hex (37). 64 leaves room without accepting blobs.
CORPUS_ID_MAX = 64
# workspace_id values are short tokens (example, sample).
WORKSPACE_MAX = 64
# RCA / holdout questions are a sentence. 512 tokens is already abusive for FTS.
Q_MAX = 512
# Repo-relative git paths in this catalog are well under this.
PATH_MAX = 512
# C / Perl / Python symbols.
SYMBOL_MAX = 128
# urlsafe json locator for repository+sha+path+range.
CHUNK_ID_MAX = 1024
# Bearer secret; longer is not a token we issue.
TOKEN_MAX = 256
# Bound ordinary requests, including context notes with evidence references.
BODY_MAX_BYTES = 128 * 1024
# Git plan sync submits the complete workspace plan in a single revision.
PLAN_BODY_MAX_BYTES = 4 * 1024 * 1024
# get over HTTP is a citation window, not a whole blob. 5 × line-windows-80.
GET_MAX_LINES = 400
SEARCH_LIMIT_MAX = 32
SEARCH_TIMEOUT_S = 15.0
# PG aborts first so wait_for is a backstop, not the only cancel.
STATEMENT_TIMEOUT_MS = 12_000
CONNECT_TIMEOUT_S = 3
READY_TIMEOUT_S = 2.0
# Guest is 4 vCPU. Queue is extra accepted work, not an unbounded backlog.
HTTP_WORKERS = 4
HTTP_QUEUE = 4
