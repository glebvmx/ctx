from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from psycopg.types.json import Json

from ks import CHUNKER_VERSION, INDEXER_VERSION, PARSER_VERSION, WINDOW
from ks.chunk import line_windows
from ks.errors import KsError
from ks.gitblobs import list_blob_paths, read_blob_bytes
from ks.paths import (
    CONTENT_SCANNED_KINDS,
    IAC_KINDS,
    IAC_SKIP_DIR_NAMES,
    IAC_SKIP_PREFIXES,
    MAX_FILE_BYTES,
    SKIP_BASENAMES,
    SKIP_PREFIXES,
    SOURCE_KINDS,
    is_indexable,
)
from ks.secret_scan import secret_kind
from ks.store import Store
from ks.text import content_hash, decode_utf8_text, require_sha, slice_lines, split_source_lines


@dataclass(frozen=True)
class Source:
    repository: str
    commit_sha: str
    root: str
    kind: str
    # If non-empty: only index paths equal to an entry or under entry + "/".
    include_paths: tuple[str, ...] = ()


def _canonical_manifest(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def assign_corpus_id(manifest_wo_id: dict[str, Any]) -> str:
    digest = hashlib.sha256(_canonical_manifest(manifest_wo_id).encode("utf-8")).hexdigest()
    return "ks-c-" + digest[:32]


def _path_allowed(path: str, include_paths: tuple[str, ...]) -> bool:
    if not include_paths:
        return True
    for prefix in include_paths:
        if path == prefix or path.startswith(prefix.rstrip("/") + "/"):
            return True
    return False


def source_identity(sources: list[Source], notes: str = "") -> dict[str, Any]:
    if not sources:
        raise KsError("invalid_request", "empty sources")
    repos = [s.repository for s in sources]
    if len(repos) != len(set(repos)):
        raise KsError("invalid_request", "duplicate repository")
    kinds = {s.kind for s in sources}
    if not kinds <= SOURCE_KINDS:
        raise KsError("invalid_request", f"unsupported source kind in {sorted(kinds)}")
    skip_prefixes = list(SKIP_PREFIXES)
    build_config: dict[str, Any] = {
        "newline": "splitlines-no-keepends",
        "window": WINDOW,
        "skip_prefixes": skip_prefixes,
        "skip_basenames": list(SKIP_BASENAMES),
        "notes": notes,
        "max_file_bytes": MAX_FILE_BYTES,
    }
    if kinds & IAC_KINDS:
        skip_prefixes = list(SKIP_PREFIXES) + list(IAC_SKIP_PREFIXES)
        build_config["skip_prefixes"] = skip_prefixes
        build_config["skip_dir_names"] = sorted(IAC_SKIP_DIR_NAMES)
    if kinds & CONTENT_SCANNED_KINDS:
        build_config["secret_scan"] = "ansible_vault_semicolon_and_private_keys"
    # Include path allowlists in identity so filtered corpora get distinct ids.
    allowlists = {
        s.repository: sorted(s.include_paths) for s in sources if s.include_paths
    }
    if allowlists:
        build_config["include_paths"] = allowlists
    src_meta = [
        {
            "repository": s.repository,
            "commit_sha": require_sha(s.commit_sha),
            "kind": s.kind,
            **(
                {"include_paths": sorted(s.include_paths)}
                if s.include_paths
                else {}
            ),
        }
        for s in sources
    ]
    src_meta = sorted(src_meta, key=lambda x: x["repository"])
    return {
        "identity_version": 2,
        "indexer_version": INDEXER_VERSION,
        "parser_version": PARSER_VERSION,
        "chunker_version": CHUNKER_VERSION,
        "build_config": build_config,
        "sources": src_meta,
    }


def import_sources(
    dsn: str,
    sources: list[Source],
    *,
    notes: str = "",
    namespace_id: str | None = None,
    initialized_store: Store | None = None,
) -> dict[str, Any]:
    identity = source_identity(sources, notes)
    corpus_id = assign_corpus_id(identity)
    manifest = dict(identity)
    manifest["corpus_id"] = corpus_id

    store = initialized_store if initialized_store is not None else Store(dsn)
    if initialized_store is None:
        store.init()
    elif store.dsn != dsn:
        raise KsError("invalid_request", "import store DSN mismatch")
    with store.connect() as conn:
        if store._column_exists(conn, "namespace_plan_state", "source"):
            plan = conn.execute(
                "SELECT source FROM namespace_plan_state WHERE namespace_id=%s",
                (namespace_id or "example",),
            ).fetchone()
            if plan and plan["source"].get("project") in {s.repository for s in sources}:
                raise KsError("invalid_request", "own project code belongs in Git")
        existing = conn.execute(
            "SELECT corpus_id, to_jsonb(corpora)->>'namespace_id' AS namespace_id FROM corpora WHERE corpus_id=%s", (corpus_id,)
        ).fetchone()
        if existing:
            if (existing["namespace_id"] or "example") != (namespace_id or "example"):
                raise KsError("namespace_forbidden", "corpus identity belongs to another namespace")
            conn.commit()
            return {
                "ok": True,
                "corpus_id": corpus_id,
                "reused": True,
                "manifest": manifest,
            }

        try:
            conn.execute("BEGIN")
            if store._column_exists(conn, "corpora", "namespace_id"):
                ws = namespace_id or "example"
                if store._has_namespace_schema(conn):
                    conn.execute(
                        "INSERT INTO namespaces(namespace_id) VALUES (%s) ON CONFLICT DO NOTHING",
                        (ws,),
                    )
                    conn.execute(
                        """
                        INSERT INTO namespace_pointer(
                            namespace_id, active_corpus_id, previous_corpus_id
                        ) VALUES (%s, NULL, NULL)
                        ON CONFLICT DO NOTHING
                        """,
                        (ws,),
                    )
                conn.execute(
                    """
                    INSERT INTO corpora(
                        corpus_id, manifest_json, status, gates, namespace_id
                    )
                    VALUES (%s, %s, 'candidate', 'not_run', %s)
                    """,
                    (corpus_id, Json(manifest), ws),
                )
            else:
                if namespace_id and namespace_id != "example":
                    raise KsError("invalid_request", "namespace schema migration required")
                conn.execute(
                    """
                    INSERT INTO corpora(corpus_id, manifest_json, status, gates)
                    VALUES (%s, %s, 'candidate', 'not_run')
                    """,
                    (corpus_id, Json(manifest)),
                )
            blob_n = 0
            chunk_n = 0
            skipped = 0
            for src in sources:
                sha = require_sha(src.commit_sha)
                root = Path(src.root)
                for path in list_blob_paths(root, sha):
                    if not _path_allowed(path, src.include_paths):
                        continue
                    if not is_indexable(
                        path, kind=src.kind, explicitly_included=path in src.include_paths
                    ):
                        continue
                    raw = read_blob_bytes(root, sha, path)
                    if len(raw) > MAX_FILE_BYTES or (
                        src.kind in CONTENT_SCANNED_KINDS and secret_kind(raw)
                    ):
                        skipped += 1
                        continue
                    try:
                        text = decode_utf8_text(raw)
                    except KsError:
                        skipped += 1
                        continue
                    lines = split_source_lines(text)
                    conn.execute(
                        """
                        INSERT INTO blobs(
                            corpus_id, repository, commit_sha, path, text, line_count
                        ) VALUES (%s,%s,%s,%s,%s,%s)
                        """,
                        (corpus_id, src.repository, sha, path, text, len(lines)),
                    )
                    blob_n += 1
                    for start, end, body, digest in line_windows(text):
                        conn.execute(
                            """
                            INSERT INTO chunks(
                                corpus_id, repository, commit_sha, path,
                                start_line, end_line, symbol, body, content_hash, parser
                            ) VALUES (%s,%s,%s,%s,%s,%s,'',%s,%s,'line_window')
                            """,
                            (
                                corpus_id,
                                src.repository,
                                sha,
                                path,
                                start,
                                end,
                                body,
                                digest,
                            ),
                        )
                        chunk_n += 1
            if blob_n == 0:
                raise KsError("invalid_request", "no indexable blobs")
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return {
        "ok": True,
        "corpus_id": corpus_id,
        "reused": False,
        "manifest": manifest,
        "blobs": blob_n,
        "chunks": chunk_n,
        "skipped_unsupported": skipped,
    }


def verify_all_chunks(store: Store, corpus_id: str) -> dict[str, Any]:
    """Compare each chunk to the blob slice. Walks by path so a large corpus
    does not load every chunk body into RAM at once."""
    info = store.get_corpus(corpus_id)
    ok_n = 0
    n = 0
    bad: list[dict[str, Any]] = []
    with store.connect() as conn:
        paths = conn.execute(
            """
            SELECT DISTINCT repository, commit_sha, path
            FROM chunks WHERE corpus_id=%s
            ORDER BY repository, path
            """,
            (corpus_id,),
        ).fetchall()
        for p in paths:
            blob = conn.execute(
                """
                SELECT text FROM blobs
                WHERE corpus_id=%s AND repository=%s AND commit_sha=%s AND path=%s
                """,
                (corpus_id, p["repository"], p["commit_sha"], p["path"]),
            ).fetchone()
            if blob is None:
                bad.append({"path": p["path"], "error": "missing_blob"})
                continue
            lines = split_source_lines(blob["text"])
            chs = conn.execute(
                """
                SELECT start_line, end_line, body, content_hash
                FROM chunks
                WHERE corpus_id=%s AND repository=%s AND commit_sha=%s AND path=%s
                ORDER BY start_line
                """,
                (corpus_id, p["repository"], p["commit_sha"], p["path"]),
            ).fetchall()
            for ch in chs:
                n += 1
                try:
                    body = slice_lines(lines, ch["start_line"], ch["end_line"])
                except KsError as exc:
                    bad.append({"path": p["path"], "error": exc.code})
                    continue
                if body != ch["body"] or content_hash(body) != ch["content_hash"]:
                    bad.append({"path": p["path"], "error": "mismatch"})
                    continue
                ok_n += 1
    return {
        "ok": not bad,
        "corpus_id": corpus_id,
        "status": info["status"],
        "chunks": n,
        "citation_ok": ok_n,
        "bad": bad[:50],
        "bad_n": len(bad),
    }
