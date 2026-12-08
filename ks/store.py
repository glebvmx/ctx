from __future__ import annotations

import json
from contextlib import nullcontext
from typing import Any, Optional

import psycopg
from psycopg import sql
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row
from psycopg.types.json import Json

from ks.http_observability import phase
from ks.context_model import (
    empty_context_body,
    normalize_context_body,
    require_environment,
)
from ks.errors import KsError
from ks import RETRIEVAL_VERSION
from ks.fts import fts_search
from ks.text import (
    citation_str,
    content_hash,
    require_sha,
    safe_git_path,
    slice_lines,
    split_source_lines,
)

_UNSPECIFIED = object()

_NAMESPACE_TABLE_RENAMES = {
    "workspaces": "namespaces",
    "workspace_pointer": "namespace_pointer",
    "workspace_tasks": "namespace_tasks",
    "workspace_plan_state": "namespace_plan_state",
    "workspace_plan_bindings": "namespace_plan_bindings",
    "workspace_plan_imports": "namespace_plan_imports",
}
_NAMESPACE_TABLES = frozenset(_NAMESPACE_TABLE_RENAMES.values()) | {
    "corpora", "operational_context_current", "operational_context_revision",
    "task_milestones", "task_events",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS corpora (
    corpus_id TEXT PRIMARY KEY,
    manifest_json JSONB NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('candidate','active','retired')),
    gates TEXT NOT NULL CHECK (gates IN ('not_run','passed','failed'))
);
CREATE TABLE IF NOT EXISTS pointer (
    id INT PRIMARY KEY CHECK (id = 1),
    active_corpus_id TEXT REFERENCES corpora(corpus_id),
    previous_corpus_id TEXT REFERENCES corpora(corpus_id)
);
INSERT INTO pointer(id, active_corpus_id, previous_corpus_id)
VALUES (1, NULL, NULL)
ON CONFLICT (id) DO NOTHING;
CREATE TABLE IF NOT EXISTS blobs (
    corpus_id TEXT NOT NULL REFERENCES corpora(corpus_id),
    repository TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    path TEXT NOT NULL,
    text TEXT NOT NULL,
    line_count INT NOT NULL,
    PRIMARY KEY (corpus_id, repository, commit_sha, path)
);
CREATE TABLE IF NOT EXISTS chunks (
    corpus_id TEXT NOT NULL REFERENCES corpora(corpus_id),
    repository TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    path TEXT NOT NULL,
    start_line INT NOT NULL,
    end_line INT NOT NULL,
    symbol TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    parser TEXT NOT NULL,
    PRIMARY KEY (corpus_id, repository, commit_sha, path, start_line, end_line)
);
CREATE INDEX IF NOT EXISTS chunks_symbol_idx
    ON chunks (corpus_id, symbol);
CREATE INDEX IF NOT EXISTS chunks_path_idx
    ON chunks (corpus_id, path);
"""


class Store:
    def __init__(
        self,
        dsn: str,
        *,
        statement_timeout_ms: int | None = None,
        connect_timeout_s: int | None = None,
        managed_identity: tuple[str, str] | None = None,
    ) -> None:
        self.dsn = dsn
        self.statement_timeout_ms = statement_timeout_ms
        self.connect_timeout_s = connect_timeout_s
        self.managed_identity = managed_identity

    def connect(self) -> psycopg.Connection:
        kwargs: dict[str, Any] = {"row_factory": dict_row}
        if self.connect_timeout_s is not None:
            kwargs["connect_timeout"] = int(self.connect_timeout_s)
        with phase("db_connect"):
            conn = psycopg.connect(self.dsn, **kwargs)
        if self.managed_identity is not None:
            try:
                row = conn.execute(
                    """SELECT current_database() AS db, current_user AS role,
                              NOT pg_is_in_recovery() AS writer,
                              inet_server_addr() IS NOT NULL AS remote,
                              ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()"""
                ).fetchone()
                if (not row or (row["db"], row["role"]) != self.managed_identity
                        or not all(row[key] for key in ("writer", "remote", "ssl"))):
                    raise psycopg.OperationalError("managed PostgreSQL identity mismatch")
            except Exception:
                conn.close()
                raise
        conn.execute("SET search_path TO public")
        if self.statement_timeout_ms is not None:
            ms = str(int(self.statement_timeout_ms))
            conn.execute("SELECT set_config('application_name', 'ks-http', false)")
            conn.execute("SELECT set_config('statement_timeout', %s, false)", (ms,))
            conn.execute(
                "SELECT set_config('idle_in_transaction_session_timeout', %s, false)",
                (ms,),
            )
        return conn

    def init(self) -> None:
        with self.connect() as conn:
            if self._column_exists(conn, "corpora", "workspace_id"):
                raise KsError("invalid_request", "run the namespace schema migration before initialization")
            conn.execute(SCHEMA)
            has = conn.execute(
                """
                SELECT 1 FROM information_schema.columns
                WHERE table_schema='public' AND table_name='chunks'
                  AND column_name='body_tsv'
                """
            ).fetchone()
            if has is None:
                conn.execute(
                    """
                    ALTER TABLE chunks
                    ADD COLUMN body_tsv tsvector
                    GENERATED ALWAYS AS (to_tsvector('simple', coalesce(body,''))) STORED
                    """
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS chunks_fts_gin ON chunks USING GIN (body_tsv)"
            )
            if self._has_namespace_schema(conn):
                conn.execute("DROP INDEX IF EXISTS corpora_one_active")
                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS corpora_one_active_per_namespace
                    ON corpora (namespace_id) WHERE status = 'active'
                    """
                )
            else:
                conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS corpora_one_active
                    ON corpora (status) WHERE status = 'active'
                    """
                )
            conn.commit()

    def _has_namespace_schema(self, conn: psycopg.Connection) -> bool:
        row = conn.execute(
            """
            SELECT 1 FROM information_schema.tables
            WHERE table_schema='public' AND table_name='namespace_pointer'
            """
        ).fetchone()
        return row is not None

    def _column_exists(self, conn: psycopg.Connection, table: str, column: str) -> bool:
        row = conn.execute(
            """
            SELECT 1 FROM information_schema.columns
            WHERE table_schema='public' AND table_name=%s AND column_name=%s
            """,
            (table, column),
        ).fetchone()
        return row is not None

    def _rename_namespace_schema(self, conn: psycopg.Connection) -> None:
        columns = conn.execute(
            """SELECT table_name FROM information_schema.columns
            WHERE table_schema = 'public' AND column_name = 'workspace_id'"""
        ).fetchall()
        old_tables = {row["table_name"] for row in columns}
        if not old_tables:
            return
        new_tables = {_NAMESPACE_TABLE_RENAMES.get(table, table) for table in old_tables}
        if not {"workspaces", "workspace_pointer", "corpora"} <= old_tables or not new_tables <= _NAMESPACE_TABLES:
            raise KsError("invalid_request", "unrecognized legacy namespace schema")
        for old, new in _NAMESPACE_TABLE_RENAMES.items():
            if conn.execute("SELECT to_regclass(%s) AS name", (new,)).fetchone()["name"]:
                raise KsError("invalid_request", "mixed legacy and namespace schema")
            if old in old_tables:
                conn.execute(sql.SQL("ALTER TABLE {} RENAME TO {}").format(sql.Identifier(old), sql.Identifier(new)))
        for table in sorted(new_tables):
            relation = sql.Identifier(table)
            conn.execute(sql.SQL("ALTER TABLE {} RENAME COLUMN workspace_id TO namespace_id").format(relation))
            constraints = conn.execute(
                """SELECT conname FROM pg_constraint
                WHERE conrelid = %s::regclass AND strpos(conname, 'workspace') > 0""",
                (table,),
            ).fetchall()
            for row in constraints:
                name = row["conname"]
                conn.execute(sql.SQL("ALTER TABLE {} RENAME CONSTRAINT {} TO {}").format(
                    relation, sql.Identifier(name), sql.Identifier(name.replace("workspace", "namespace"))
                ))
        conn.execute("ALTER INDEX IF EXISTS corpora_one_active_per_workspace RENAME TO corpora_one_active_per_namespace")
        if "namespace_plan_imports" in new_tables:
            conn.execute(
                """UPDATE namespace_plan_imports
                SET receipt = (receipt - 'workspace') || jsonb_build_object('namespace', receipt->'workspace')
                WHERE receipt ? 'workspace' AND NOT receipt ? 'namespace'"""
            )

    def migrate_namespaces(self, *, source_namespace: str = "example",
                           additional_namespaces: tuple[str, ...] = (),
                           connection: psycopg.Connection | None = None) -> dict[str, Any]:
        """Compatible pointer split. Does not rewrite blobs or corpus_id.

        Idempotent on an isolated database.
        """
        with (nullcontext(connection) if connection is not None else self.connect()) as conn:
            conn.execute("SET LOCAL lock_timeout = '3s'")
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('ctx:namespace-schema'))")
            self._rename_namespace_schema(conn)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS namespaces (
                    namespace_id TEXT PRIMARY KEY
                )
                """
            )
            if not self._column_exists(conn, "corpora", "namespace_id"):
                conn.execute("ALTER TABLE corpora ADD COLUMN namespace_id TEXT")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS namespace_pointer (
                    namespace_id TEXT PRIMARY KEY REFERENCES namespaces(namespace_id),
                    active_corpus_id TEXT REFERENCES corpora(corpus_id),
                    previous_corpus_id TEXT REFERENCES corpora(corpus_id)
                )
                """
            )
            conn.execute(
                "INSERT INTO namespaces(namespace_id) VALUES (%s) ON CONFLICT DO NOTHING",
                (source_namespace,),
            )
            conn.execute(
                """
                UPDATE corpora SET namespace_id=%s
                WHERE namespace_id IS NULL
                """,
                (source_namespace,),
            )
            conn.execute(
                "ALTER TABLE corpora ALTER COLUMN namespace_id SET NOT NULL"
            )
            ptr = conn.execute(
                "SELECT active_corpus_id, previous_corpus_id FROM pointer WHERE id=1"
            ).fetchone()
            conn.execute(
                """
                INSERT INTO namespace_pointer(
                    namespace_id, active_corpus_id, previous_corpus_id
                ) VALUES (%s, %s, %s)
                ON CONFLICT (namespace_id) DO NOTHING
                """,
                (
                    source_namespace,
                    ptr["active_corpus_id"] if ptr else None,
                    ptr["previous_corpus_id"] if ptr else None,
                ),
            )
            for namespace in additional_namespaces:
                conn.execute(
                    "INSERT INTO namespaces(namespace_id) VALUES (%s) ON CONFLICT DO NOTHING",
                    (namespace,),
                )
                conn.execute(
                    """
                    INSERT INTO namespace_pointer(namespace_id, active_corpus_id, previous_corpus_id)
                    VALUES (%s, NULL, NULL) ON CONFLICT (namespace_id) DO NOTHING
                    """,
                    (namespace,),
                )
            conn.execute("DROP INDEX IF EXISTS corpora_one_active")
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS corpora_one_active_per_namespace
                ON corpora (namespace_id) WHERE status = 'active'
                """
            )
            if not self._column_exists(conn, "namespaces", "contour"):
                conn.execute(
                    "ALTER TABLE namespaces ADD COLUMN contour TEXT NOT NULL DEFAULT 'lab'"
                )
        return {"ok": True, "source_namespace": source_namespace, "applied": True}

    def migrate_operational_context(self, *, connection: psycopg.Connection | None = None) -> dict[str, Any]:
        """Additive context tables. Does not touch corpora/pointer/chunks."""
        with (nullcontext(connection) if connection is not None else self.connect()) as conn:
            if not self._has_namespace_schema(conn):
                raise KsError("unbound_namespace", "migrate_namespaces required first")
            if not self._column_exists(conn, "namespaces", "contour"):
                conn.execute(
                    "ALTER TABLE namespaces ADD COLUMN contour TEXT NOT NULL DEFAULT 'lab'"
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS operational_context_current (
                    namespace_id TEXT NOT NULL REFERENCES namespaces(namespace_id),
                    environment TEXT NOT NULL,
                    revision BIGINT NOT NULL,
                    body JSONB NOT NULL,
                    author TEXT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    evidence JSONB NOT NULL DEFAULT '[]'::jsonb,
                    PRIMARY KEY (namespace_id, environment),
                    CHECK (environment IN ('prod','stage','dev')),
                    CHECK (revision >= 1)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS operational_context_revision (
                    namespace_id TEXT NOT NULL,
                    environment TEXT NOT NULL,
                    revision BIGINT NOT NULL,
                    body JSONB NOT NULL,
                    author TEXT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL,
                    evidence JSONB NOT NULL DEFAULT '[]'::jsonb,
                    PRIMARY KEY (namespace_id, environment, revision),
                    CHECK (environment IN ('prod','stage','dev')),
                    CHECK (revision >= 1)
                )
                """
            )
        return {"ok": True, "applied": True}

    def resolve_active_for_namespace(self, namespace_id: str) -> dict[str, Any]:
        with self.connect() as conn:
            if not self._has_namespace_schema(conn):
                raise KsError(
                    "unbound_namespace",
                    "namespace schema not migrated; global pointer is not isolation",
                )
            row = conn.execute(
                """
                SELECT active_corpus_id, previous_corpus_id
                FROM namespace_pointer WHERE namespace_id=%s
                """,
                (namespace_id,),
            ).fetchone()
        if row is None:
            raise KsError("namespace_forbidden", namespace_id)
        if not row.get("active_corpus_id"):
            raise KsError("no_active")
        return {
            "ok": True,
            "corpus_id": row["active_corpus_id"],
            "previous_corpus_id": row.get("previous_corpus_id"),
        }

    def require_corpus_in_namespace(self, corpus_id: str, namespace_id: str) -> None:
        if not corpus_id or corpus_id == "active":
            raise KsError("corpus_id_required")
        with self.connect() as conn:
            if not self._column_exists(conn, "corpora", "namespace_id"):
                raise KsError(
                    "unbound_namespace",
                    "namespace schema not migrated; global pointer is not isolation",
                )
            row = conn.execute(
                "SELECT namespace_id FROM corpora WHERE corpus_id=%s",
                (corpus_id,),
            ).fetchone()
        if row is None:
            raise KsError("unknown_corpus", corpus_id)
        if row["namespace_id"] != namespace_id:
            raise KsError("corpus_not_in_namespace", corpus_id)

    def _sync_namespace_pointer(
        self,
        conn: psycopg.Connection,
        *,
        namespace_id: str | None,
        active: str,
        previous: str | None,
    ) -> None:
        if not namespace_id or not self._has_namespace_schema(conn):
            return
        conn.execute(
            "SELECT namespace_id FROM namespace_pointer WHERE namespace_id=%s FOR UPDATE",
            (namespace_id,),
        )
        conn.execute(
            """
            UPDATE namespace_pointer
            SET active_corpus_id=%s, previous_corpus_id=%s
            WHERE namespace_id=%s
            """,
            (active, previous, namespace_id),
        )

    def get_corpus(self, corpus_id: str) -> dict[str, Any]:
        if not corpus_id or corpus_id == "active":
            raise KsError("corpus_id_required")
        with self.connect() as conn:
            row = conn.execute(
                "SELECT corpus_id, manifest_json, status, gates FROM corpora WHERE corpus_id=%s",
                (corpus_id,),
            ).fetchone()
        if row is None:
            raise KsError("unknown_corpus", corpus_id)
        prev = self._pointer()
        return {
            "ok": True,
            "corpus_id": row["corpus_id"],
            "status": row["status"],
            "gates": row["gates"],
            "previous_corpus_id": prev.get("previous_corpus_id")
            if prev.get("active_corpus_id") == corpus_id
            else None,
            "manifest": row["manifest_json"],
        }

    def source_inventory(self, corpus_id: str, namespace: str, repository: str | None = None) -> dict[str, Any]:
        self.require_corpus_in_namespace(corpus_id, namespace)
        manifest = self.get_corpus(corpus_id)["manifest"]
        with self.connect() as conn:
            counts = conn.execute(
                "SELECT repository, count(*) AS files FROM blobs WHERE corpus_id=%s GROUP BY repository",
                (corpus_id,),
            ).fetchall()
            symbols = conn.execute(
                "SELECT 1 FROM chunks WHERE corpus_id=%s AND symbol > '' LIMIT 1", (corpus_id,),
            ).fetchone()
        file_counts = {row["repository"]: row["files"] for row in counts}
        sources = []
        for source in manifest["sources"]:
            if repository is None or repository == source["repository"]:
                entry = {key: source[key] for key in ("repository", "commit_sha", "kind", "include_paths")
                         if key in source}
                entry["indexed_files"] = file_counts.get(source["repository"], 0)
                sources.append(entry)
        if repository is not None and not sources:
            raise KsError("source_not_in_manifest", repository)
        return {"ok": True, "namespace": namespace, "corpus_id": corpus_id, "sources": sources,
                "search_modes": {"fts": True, "path": True, "symbol": bool(symbols)}}

    def _pointer(self) -> dict[str, Optional[str]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT active_corpus_id, previous_corpus_id FROM pointer WHERE id=1"
            ).fetchone()
        if row is None:
            return {"active_corpus_id": None, "previous_corpus_id": None}
        return dict(row)

    def resolve_active(self) -> dict[str, Any]:
        p = self._pointer()
        if not p.get("active_corpus_id"):
            raise KsError("no_active")
        return {
            "ok": True,
            "corpus_id": p["active_corpus_id"],
            "previous_corpus_id": p.get("previous_corpus_id"),
        }

    def get_fragment(
        self,
        *,
        corpus_id: str,
        repository: str,
        commit_sha: str,
        path: str,
        start_line: int,
        end_line: int,
    ) -> dict[str, Any]:
        if not corpus_id or corpus_id == "active":
            raise KsError("corpus_id_required")
        if not repository:
            raise KsError("invalid_request", "repository required")
        commit_sha = require_sha(commit_sha)
        path = safe_git_path(path)
        with self.connect() as conn:
            corp = conn.execute(
                "SELECT manifest_json FROM corpora WHERE corpus_id=%s", (corpus_id,)
            ).fetchone()
            if corp is None:
                raise KsError("unknown_corpus", corpus_id)
            sources = {
                (s["repository"], s["commit_sha"])
                for s in corp["manifest_json"]["sources"]
            }
            if (repository, commit_sha) not in sources:
                raise KsError("source_not_in_manifest")
            blob = conn.execute(
                """
                SELECT text, line_count FROM blobs
                WHERE corpus_id=%s AND repository=%s AND commit_sha=%s AND path=%s
                """,
                (corpus_id, repository, commit_sha, path),
            ).fetchone()
        if blob is None:
            raise KsError("unsupported_blob", "path not a stored text blob")
        lines = split_source_lines(blob["text"])
        body = slice_lines(lines, start_line, end_line)
        digest = content_hash(body)
        return {
            "ok": True,
            "corpus_id": corpus_id,
            "repository": repository,
            "commit_sha": commit_sha,
            "path": path,
            "start_line": start_line,
            "end_line": end_line,
            "body": body,
            "content_hash": digest,
            "citation": citation_str(
                repository, path, start_line, end_line, commit_sha
            ),
        }

    def search(
        self,
        *,
        corpus_id: str,
        mode: str,
        limit: int,
        q: str = "",
        symbol: str = "",
        path: str = "",
    ) -> dict[str, Any]:
        if not corpus_id or corpus_id == "active":
            raise KsError("corpus_id_required")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise KsError("invalid_request", "limit must be a positive integer")
        if mode not in ("fts", "symbol", "path"):
            raise KsError("invalid_request", "mode")
        self.get_corpus(corpus_id)
        query_echo: dict[str, Any] = {"mode": mode, "limit": limit}
        rows: list[Any]
        if mode == "fts":
            if not (q or "").strip():
                raise KsError("invalid_request", "q required")
            query_echo["q"] = q
            with self.connect() as conn:
                rows = fts_search(conn, corpus_id=corpus_id, q=q, limit=limit)
        elif mode == "symbol":
            if not symbol:
                raise KsError("invalid_request", "symbol required")
            query_echo["symbol"] = symbol
            sql = """
                SELECT corpus_id, repository, commit_sha, path, start_line, end_line,
                       symbol, content_hash, 1.0::float AS score
                FROM chunks
                WHERE corpus_id=%s AND symbol=%s
                ORDER BY score DESC, repository ASC, path ASC, start_line ASC, end_line ASC
                LIMIT %s
            """
            params = (corpus_id, symbol, limit)
            with self.connect() as conn:
                rows = conn.execute(sql, params).fetchall()
        else:
            if not path:
                raise KsError("invalid_request", "path required")
            path = safe_git_path(path)
            query_echo["path"] = path
            sql = """
                SELECT corpus_id, repository, commit_sha, path, start_line, end_line,
                       symbol, content_hash, 1.0::float AS score
                FROM chunks
                WHERE corpus_id=%s AND path=%s
                ORDER BY score DESC, repository ASC, path ASC, start_line ASC, end_line ASC
                LIMIT %s
            """
            params = (corpus_id, path, limit)
            with self.connect() as conn:
                rows = conn.execute(sql, params).fetchall()
        hits = []
        for i, row in enumerate(rows, start=1):
            hits.append(
                {
                    "rank": i,
                    "score": float(row["score"]) if row["score"] is not None else 0.0,
                    "corpus_id": row["corpus_id"],
                    "repository": row["repository"],
                    "commit_sha": row["commit_sha"],
                    "path": row["path"],
                    "start_line": row["start_line"],
                    "end_line": row["end_line"],
                    "symbol": row["symbol"],
                    "content_hash": row["content_hash"],
                    "citation": citation_str(
                        row["repository"],
                        row["path"],
                        row["start_line"],
                        row["end_line"],
                        row["commit_sha"],
                    ),
                }
            )
        return {
            "ok": True,
            "corpus_id": corpus_id,
            "retrieval_version": RETRIEVAL_VERSION,
            "query": query_echo,
            "hits": hits,
        }

    def set_gates(self, corpus_id: str, *, passed: bool) -> dict[str, Any]:
        if not corpus_id or corpus_id == "active":
            raise KsError("corpus_id_required")
        gates = "passed" if passed else "failed"
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT corpus_id, status, gates FROM corpora
                WHERE corpus_id=%s FOR UPDATE
                """,
                (corpus_id,),
            ).fetchone()
            if row is None:
                raise KsError("unknown_corpus", corpus_id)
            if row["status"] != "candidate":
                raise KsError("invalid_request", "gates only on candidate")
            conn.execute(
                "UPDATE corpora SET gates=%s WHERE corpus_id=%s",
                (gates, corpus_id),
            )
        return self.get_corpus(corpus_id)

    def promote(self, corpus_id: str, *, expected_active: Any = _UNSPECIFIED) -> dict[str, Any]:
        if not corpus_id or corpus_id == "active":
            raise KsError("corpus_id_required")
        with self.connect() as conn:
            try:
                ptr = conn.execute(
                    """
                    SELECT active_corpus_id, previous_corpus_id
                    FROM pointer WHERE id=1 FOR UPDATE
                    """
                ).fetchone()
                cols = "corpus_id, status, gates"
                if self._column_exists(conn, "corpora", "namespace_id"):
                    cols += ", namespace_id"
                row = conn.execute(
                    f"""
                    SELECT {cols} FROM corpora
                    WHERE corpus_id=%s FOR UPDATE
                    """,
                    (corpus_id,),
                ).fetchone()
                if row is None:
                    raise KsError("unknown_corpus", corpus_id)
                if row["status"] != "candidate" or row["gates"] != "passed":
                    raise KsError(
                        "promote_rejected",
                        f"status={row['status']} gates={row['gates']}",
                    )
                ws = row.get("namespace_id")
                if ws and self._has_namespace_schema(conn):
                    wptr = conn.execute(
                        """
                        SELECT active_corpus_id FROM namespace_pointer
                        WHERE namespace_id=%s FOR UPDATE
                        """,
                        (ws,),
                    ).fetchone()
                    old = wptr["active_corpus_id"] if wptr else None
                else:
                    old = ptr["active_corpus_id"] if ptr else None
                if expected_active is not _UNSPECIFIED and old != expected_active:
                    raise KsError("promote_rejected", "active pointer drift")
                if old:
                    conn.execute(
                        "UPDATE corpora SET status='retired' WHERE corpus_id=%s",
                        (old,),
                    )
                conn.execute(
                    "UPDATE corpora SET status='active' WHERE corpus_id=%s",
                    (corpus_id,),
                )
                if not ws or ws == "example":
                    conn.execute(
                        """
                        UPDATE pointer SET active_corpus_id=%s, previous_corpus_id=%s
                        WHERE id=1
                        """,
                        (corpus_id, old),
                    )
                self._sync_namespace_pointer(
                    conn,
                    namespace_id=ws,
                    active=corpus_id,
                    previous=old,
                )
            except UniqueViolation as exc:
                raise KsError("promote_rejected", "concurrent active") from exc
        return {"ok": True, "corpus_id": corpus_id, "previous_corpus_id": old}

    def rollback(self, corpus_id: str, *, expected_active: Any = _UNSPECIFIED) -> dict[str, Any]:
        if not corpus_id or corpus_id == "active":
            raise KsError("corpus_id_required")
        with self.connect() as conn:
            try:
                ptr = conn.execute(
                    """
                    SELECT active_corpus_id, previous_corpus_id
                    FROM pointer WHERE id=1 FOR UPDATE
                    """
                ).fetchone()
                cols = "corpus_id, status, gates"
                if self._column_exists(conn, "corpora", "namespace_id"):
                    cols += ", namespace_id"
                row = conn.execute(
                    f"""
                    SELECT {cols} FROM corpora
                    WHERE corpus_id=%s FOR UPDATE
                    """,
                    (corpus_id,),
                ).fetchone()
                if row is None:
                    raise KsError("unknown_corpus", corpus_id)
                ws = row.get("namespace_id")
                if ws and self._has_namespace_schema(conn):
                    wptr = conn.execute(
                        """
                        SELECT active_corpus_id FROM namespace_pointer
                        WHERE namespace_id=%s FOR UPDATE
                        """,
                        (ws,),
                    ).fetchone()
                    current = wptr["active_corpus_id"] if wptr else None
                else:
                    current = ptr["active_corpus_id"] if ptr else None
                if expected_active is not _UNSPECIFIED and current != expected_active:
                    raise KsError("rollback_rejected", "active pointer drift")
                if (
                    not current
                    or row["status"] != "retired"
                    or row["gates"] != "passed"
                    or corpus_id == current
                ):
                    raise KsError(
                        "rollback_rejected",
                        f"status={row['status']} gates={row['gates']}",
                    )
                conn.execute(
                    "UPDATE corpora SET status='retired' WHERE corpus_id=%s",
                    (current,),
                )
                conn.execute(
                    "UPDATE corpora SET status='active' WHERE corpus_id=%s",
                    (corpus_id,),
                )
                if not ws or ws == "example":
                    conn.execute(
                        """
                        UPDATE pointer SET active_corpus_id=%s, previous_corpus_id=%s
                        WHERE id=1
                        """,
                        (corpus_id, current),
                    )
                self._sync_namespace_pointer(
                    conn,
                    namespace_id=ws,
                    active=corpus_id,
                    previous=current,
                )
            except UniqueViolation as exc:
                raise KsError("rollback_rejected", "concurrent active") from exc
        return {"ok": True, "corpus_id": corpus_id, "previous_corpus_id": current}

    def list_chunks(self, corpus_id: str) -> list[dict[str, Any]]:
        if not corpus_id or corpus_id == "active":
            raise KsError("corpus_id_required")
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT corpus_id, repository, commit_sha, path, start_line, end_line,
                       symbol, body, content_hash, parser
                FROM chunks WHERE corpus_id=%s
                ORDER BY repository, path, start_line
                """,
                (corpus_id,),
            ).fetchall()
        if not rows:
            # distinguish empty complete corpus vs unknown
            self.get_corpus(corpus_id)
        return [dict(r) for r in rows]

    def get_operational_context(
        self, namespace_id: str, environment: str
    ) -> dict[str, Any]:
        require_environment(environment)
        with self.connect() as conn:
            ws = conn.execute(
                "SELECT namespace_id, contour FROM namespaces WHERE namespace_id=%s",
                (namespace_id,),
            ).fetchone()
            if not ws:
                raise KsError("not_found", "namespace")
            row = conn.execute(
                """
                SELECT namespace_id, environment, revision, body, author,
                       updated_at, evidence
                FROM operational_context_current
                WHERE namespace_id=%s AND environment=%s
                """,
                (namespace_id, environment),
            ).fetchone()
            if not row:
                return {
                    "ok": True,
                    "contour": ws["contour"],
                    "namespace_id": namespace_id,
                    "environment": environment,
                    "revision": 0,
                    "body": empty_context_body(),
                    "author": None,
                    "updated_at": None,
                    "evidence": [],
                    "empty": True,
                }
            return {
                "ok": True,
                "contour": ws["contour"],
                "namespace_id": row["namespace_id"],
                "environment": row["environment"],
                "revision": int(row["revision"]),
                "body": row["body"],
                "author": row["author"],
                "updated_at": row["updated_at"].isoformat()
                if row["updated_at"] is not None
                else None,
                "evidence": row["evidence"] or [],
                "empty": False,
            }

    def put_operational_context(
        self,
        namespace_id: str,
        environment: str,
        *,
        body: Any,
        author: str,
        expected_revision: int,
        evidence: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        require_environment(environment)
        if expected_revision < 0:
            raise KsError("invalid_request", "expected_revision")
        if not author or len(author) > 128:
            raise KsError("invalid_request", "author")
        norm = normalize_context_body(body)
        ev = evidence or []
        if not isinstance(ev, list) or len(ev) > 32:
            raise KsError("invalid_request", "evidence")
        ev_norm = [str(x)[:512] for x in ev]
        with self.connect() as conn:
            conn.execute("BEGIN")
            ws = conn.execute(
                "SELECT namespace_id, contour FROM namespaces WHERE namespace_id=%s FOR UPDATE",
                (namespace_id,),
            ).fetchone()
            if not ws:
                raise KsError("not_found", "namespace")
            cur = conn.execute(
                """
                SELECT revision FROM operational_context_current
                WHERE namespace_id=%s AND environment=%s
                FOR UPDATE
                """,
                (namespace_id, environment),
            ).fetchone()
            current_rev = int(cur["revision"]) if cur else 0
            if current_rev != expected_revision:
                conn.execute("ROLLBACK")
                raise KsError(
                    "context_conflict",
                    f"expected_revision={expected_revision} current={current_rev}",
                )
            new_rev = current_rev + 1
            row = conn.execute(
                """
                INSERT INTO operational_context_current(
                    namespace_id, environment, revision, body, author, updated_at, evidence
                ) VALUES (%s, %s, %s, %s, %s, now(), %s)
                ON CONFLICT (namespace_id, environment) DO UPDATE SET
                    revision=EXCLUDED.revision,
                    body=EXCLUDED.body,
                    author=EXCLUDED.author,
                    updated_at=EXCLUDED.updated_at,
                    evidence=EXCLUDED.evidence
                RETURNING namespace_id, environment, revision, body, author, updated_at, evidence
                """,
                (
                    namespace_id,
                    environment,
                    new_rev,
                    Json(norm),
                    author,
                    Json(ev_norm),
                ),
            ).fetchone()
            conn.execute(
                """
                INSERT INTO operational_context_revision(
                    namespace_id, environment, revision, body, author, updated_at, evidence
                ) VALUES (%s, %s, %s, %s, %s, now(), %s)
                """,
                (
                    namespace_id,
                    environment,
                    new_rev,
                    Json(norm),
                    author,
                    Json(ev_norm),
                ),
            )
            conn.commit()
        return {
            "ok": True, "contour": ws["contour"], "empty": False,
            **row, "revision": int(row["revision"]),
            "updated_at": row["updated_at"].isoformat(),
        }

    def list_operational_context_revisions(
        self,
        namespace_id: str,
        environment: str,
        *,
        limit: int = 20,
    ) -> dict[str, Any]:
        require_environment(environment)
        if limit < 1 or limit > 100:
            raise KsError("invalid_request", "limit")
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT revision, author, updated_at, evidence
                FROM operational_context_revision
                WHERE namespace_id=%s AND environment=%s
                ORDER BY revision DESC
                LIMIT %s
                """,
                (namespace_id, environment, limit),
            ).fetchall()
        return {
            "ok": True,
            "namespace_id": namespace_id,
            "environment": environment,
            "revisions": [
                {
                    "revision": int(r["revision"]),
                    "author": r["author"],
                    "updated_at": r["updated_at"].isoformat()
                    if r["updated_at"] is not None
                    else None,
                    "evidence": r["evidence"] or [],
                }
                for r in rows
            ],
        }
