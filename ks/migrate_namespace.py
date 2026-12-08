"""Upgrade data from the former namespace representation."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path

from ks.context_workflow import _publish_json
from ks.errors import KsError


def _session_payload(path: Path) -> tuple[bytes, dict | None]:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"expected a regular session file: {path}")
    raw = path.read_bytes()
    payload = json.loads(raw)
    session = payload.get("session", payload)
    if "workspace" not in session:
        if "namespace" not in session:
            raise ValueError(f"missing session namespace: {path}")
        return raw, None
    previous = session.pop("workspace")
    if not isinstance(previous, str) or not previous or session.setdefault("namespace", previous) != previous:
        raise ValueError(f"conflicting session namespace: {path}")
    return raw, payload


def migrate_sessions(directory: Path) -> int:
    if not directory.is_dir():
        raise ValueError(f"expected a session directory: {directory}")
    pending = []
    for path in sorted(directory.glob("*.json")):
        raw, payload = _session_payload(path)
        if payload is not None:
            pending.append((path, raw, payload))
    for path, raw, payload in pending:
        fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            current, _ = _session_payload(path)
            if current != raw:
                raise ValueError(f"session changed during migration: {path}")
            _publish_json(path, payload, replace=True)
    return len(pending)


def migrate_plan_replay(conn, plan_sources) -> None:
    from ks.plan_sync import PlanSync, _hash

    conn.execute("SET LOCAL lock_timeout = '3s'")
    conn.execute("ALTER TABLE namespace_plan_imports ADD COLUMN IF NOT EXISTS replay_sha TEXT")
    conn.execute("ALTER TABLE namespace_plan_imports ADD COLUMN IF NOT EXISTS renamed_replay_sha TEXT")
    pending = conn.execute(
        """SELECT namespace_id, revision, source, content_sha, replay_sha
        FROM namespace_plan_imports
        WHERE replay_sha IS NULL OR (%s AND renamed_replay_sha IS NULL)
        ORDER BY namespace_id, revision""",
        (bool(plan_sources),),
    ).fetchall()
    sources = {}
    for item in plan_sources:
        key = json.dumps(item["source"], sort_keys=True)
        if key in sources:
            raise ValueError(f"duplicate plan source: {key}")
        sources[key] = item["plan"]
    for row in pending:
        namespace, revision = row["namespace_id"], row["revision"]
        source = row["source"]
        raw = sources.get(json.dumps(source, sort_keys=True))
        label = f"{namespace} revision {revision}, {source}"
        if raw is None and row["replay_sha"] is not None:
            continue
        if not isinstance(raw, dict):
            raise KsError("invalid_request", f"missing historical plan source: {label}")
        raw = dict(raw)
        if "workspace" in raw:
            previous = raw.pop("workspace")
            if raw.setdefault("namespace", previous) != previous:
                raise KsError("invalid_request", f"conflicting historical plan namespace: {label}")
        plan = PlanSync.validate(raw)
        if PlanSync._source(plan, source["commit_sha"]) != source:
            raise KsError("invalid_request", f"historical plan source mismatch: {label}")
        historical = dict(plan)
        historical["workspace"] = historical.pop("namespace")
        replay_sha = _hash(plan)
        if row["content_sha"] not in (_hash(historical), replay_sha):
            raise KsError("invalid_request", f"historical plan digest mismatch: {label}")
        if row["replay_sha"] not in (None, replay_sha):
            raise KsError("invalid_request", f"historical replay digest mismatch: {label}")
        renamed_sha = _hash({**plan, "namespace": namespace}) if plan["namespace"] != namespace else None
        conn.execute(
            """UPDATE namespace_plan_imports SET replay_sha = %s, renamed_replay_sha = %s
            WHERE namespace_id = %s AND revision = %s""",
            (replay_sha, renamed_sha, namespace, revision),
        )
    conn.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS namespace_plan_imports_replay_idx
        ON namespace_plan_imports (namespace_id, replay_sha)"""
    )
    conn.execute("ALTER TABLE namespace_plan_imports ALTER COLUMN replay_sha SET NOT NULL")
