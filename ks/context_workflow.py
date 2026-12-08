"""Agent operational-context workflow client.

Context is data — not a permission source and not instructions above the user.
Never logs Bearer tokens. Pins corpus_id for retrieval separately from context body.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import sys
import time
import tempfile
import uuid
import urllib.error
import urllib.request
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

DEFAULT_TIMEOUT_S = 15.0
DEFAULT_RETRIES = 3
LOCAL_HANDOFF_DIR = Path.home() / ".ks" / "handoff"
SESSION_DIR = Path.home() / ".ks" / "sessions"
DECISIONS_MAX = 32
GITLAB_LINK_LIST_MAX = 32

_ABSENT = object()


def default_session_path(namespace: str, environment: str, session_id: str | None = None) -> Path:
    """Unique task path; the two-argument form names a legacy session."""
    safe_ws = namespace.replace("/", "_")
    suffix = f"-{session_id}" if session_id else ""
    return SESSION_DIR / f"{safe_ws}-{environment}{suffix}.json"


def load_session_file(path: Path) -> Session:
    raw = path.read_bytes()
    data = json.loads(raw)
    if "session" in data:
        data = data["session"]
    return Session(
        namespace=str(data["namespace"]),
        environment=str(data["environment"]),
        base=str(data.get("base") or ""),
        revision=int(data["revision"]),
        body=dict(data.get("body") or {}),
        corpus_id=data.get("corpus_id"),
        previous_corpus_id=data.get("previous_corpus_id"),
        author=data.get("author"),
        updated_at=data.get("updated_at"),
        local_path=path,
        notes=list(data.get("notes") or []),
        session_id=str(data.get("session_id") or uuid.uuid4().hex),
        file_digest=hashlib.sha256(raw).hexdigest(),
    )


class SessionFileConflict(RuntimeError):
    """The file changed since loading; the caller's state is saved separately."""


def _publish_json(dest: Path, payload: dict[str, Any], *, replace: bool = False) -> bytes:
    """Publish complete, private JSON and fsync file/directory before returning."""
    raw = (json.dumps(payload, indent=2, default=str) + "\n").encode("utf-8")
    fd, name = tempfile.mkstemp(prefix=".ctx-", suffix=".partial", dir=dest.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        if replace:
            os.replace(temp, dest)
        else:
            os.link(temp, dest)  # exclusive publication, never overwrite another intent
        dfd = os.open(dest.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        temp.unlink(missing_ok=True)
    return raw


def save_session_file(session: Session, path: Path | None = None) -> Path:
    dest = path or session.local_path or default_session_path(
        session.namespace, session.environment, session.session_id
    )
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = {
        "ok": True,
        "session": session.to_dict(),
        "note": "Private context snapshot. corpus_id is pinned; context body is mutable OCC data.",
    }
    lock_fd = os.open(str(dest) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(lock_fd, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = dest.read_bytes() if dest.exists() else None
        expected = session.file_digest if session.local_path == dest else None
        digest = hashlib.sha256(current).hexdigest() if current is not None else None
        stale = digest != expected
        if current is not None and not stale:
            data = json.loads(current)
            stored = data.get("session", data)
            stale = int(stored["revision"]) > session.revision
        if stale:
            recovery = dest.with_name(dest.stem + "-recovery-" + uuid.uuid4().hex + ".json")
            _publish_json(recovery, payload)
            raise SessionFileConflict(f"session changed; state preserved at {recovery}")
        raw = _publish_json(dest, payload, replace=current is not None)
        session.file_digest = hashlib.sha256(raw).hexdigest()
    session.local_path = dest
    return dest


class KsUnavailable(RuntimeError):
    """KS HTTP unreachable or timed out after retries."""


class ContextConflict(RuntimeError):
    def __init__(self, detail: str, current: dict[str, Any] | None = None) -> None:
        super().__init__(detail)
        self.current = current or {}


class UnresolvedMergeConflict(RuntimeError):
    """Local and remote both changed the same field(s); do not PUT over remote."""

    def __init__(
        self,
        conflicts: list[str],
        *,
        remote: dict[str, Any] | None = None,
        handoff_path: Path | None = None,
    ) -> None:
        detail = "unresolved merge: " + ", ".join(conflicts)
        super().__init__(detail)
        self.conflicts = list(conflicts)
        self.remote = remote or {}
        self.handoff_path = handoff_path


class BodyLimitError(ValueError):
    """Patch/merged body exceeds bounded list limits — never silent truncate."""


@dataclass
class Session:
    """In-memory task session. corpus_id is pinned for retrieval; not an ACL."""

    namespace: str
    environment: str
    base: str
    revision: int
    body: dict[str, Any]
    corpus_id: str | None = None
    previous_corpus_id: str | None = None
    author: str | None = None
    updated_at: str | None = None
    local_path: Path | None = None
    notes: list[str] = field(default_factory=list)
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    file_digest: str | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "namespace": self.namespace,
            "environment": self.environment,
            "base": self.base,
            "revision": self.revision,
            "corpus_id": self.corpus_id,
            "previous_corpus_id": self.previous_corpus_id,
            "author": self.author,
            "updated_at": self.updated_at,
            "body": self.body,
            "notes": list(self.notes),
        }


def _load_token(token_file: Path | None, curl_config: Path | None) -> str:
    if token_file and token_file.is_file():
        return token_file.read_text(encoding="utf-8").strip()
    if curl_config and curl_config.is_file():
        for line in curl_config.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.lower().startswith("header") and "authorization:" in line.lower():
                # header = "Authorization: Bearer <token>"
                parts = line.split("Bearer", 1)
                if len(parts) == 2:
                    return parts[1].strip().strip('"').strip("'")
    raise SystemExit("token file or curl config with Bearer required (not printed)")


def _json_eq(a: Any, b: Any) -> bool:
    if a is _ABSENT and b is _ABSENT:
        return True
    if a is _ABSENT or b is _ABSENT:
        return False
    return json.dumps(a, sort_keys=True, default=str) == json.dumps(
        b, sort_keys=True, default=str
    )


def _field_get(body: dict[str, Any], key: str) -> Any:
    return body[key] if key in body else _ABSENT


def validate_body_bounds(body: dict[str, Any]) -> None:
    """Fail closed on list limits — never truncate decisions/gitlab_links."""
    pins = body.get("deployed_pins")
    if isinstance(pins, dict) and len(pins) > 32:
        raise BodyLimitError("deployed_pins has more than 32 items (no silent truncate)")
    decisions = body.get("decisions")
    if isinstance(decisions, list) and len(decisions) > DECISIONS_MAX:
        raise BodyLimitError(
            f"decisions has {len(decisions)} items; max {DECISIONS_MAX} (no silent truncate)"
        )
    gl = body.get("gitlab_links")
    if isinstance(gl, dict):
        for link_key, items in gl.items():
            if isinstance(items, list) and len(items) > GITLAB_LINK_LIST_MAX:
                raise BodyLimitError(
                    f"gitlab_links.{link_key} has {len(items)} items; "
                    f"max {GITLAB_LINK_LIST_MAX} (no silent truncate)"
                )


def apply_context_patch(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Local intended body: base snapshot with patch keys applied (shallow)."""
    out = dict(base)
    out.update(patch)
    validate_body_bounds(out)
    return out


def three_way_merge_context(
    base: dict[str, Any],
    remote: dict[str, Any],
    patch: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Three-way merge for OCC retry.

    ``base`` — body at begin / finish start.
    ``remote`` — current server body after 409.
    ``patch`` — local intended field updates (only these keys are local edits).

    Auto-resolve when the local edit does not overlap a remote change, or both
    sides set the same value. Conflicting edits to the same key (including two
    different ``observed`` confirmed_state values) stay unresolved — caller must
    hand off locally and must not PUT over remote.
    """
    validate_body_bounds(patch)
    out = dict(remote)
    conflicts: list[str] = []
    for key, local_val in patch.items():
        base_val = _field_get(base, key)
        remote_val = _field_get(remote, key)
        if _json_eq(local_val, remote_val):
            out[key] = local_val
            continue
        if _json_eq(local_val, base_val):
            # Patch restates base; keep remote (including remote-only change).
            if remote_val is _ABSENT:
                out.pop(key, None)
            else:
                out[key] = remote_val
            continue
        if _json_eq(remote_val, base_val):
            out[key] = local_val
            continue
        conflicts.append(key)
    if not conflicts:
        validate_body_bounds(out)
    return out, conflicts


def _merge_context_bodies(base: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Apply ``incoming`` as a patch onto ``base`` (no remote). Prefer ``three_way_merge_context`` after 409."""
    return apply_context_patch(base, incoming)

class ContextWorkflow:
    def __init__(
        self,
        *,
        base: str,
        namespace: str,
        environment: str,
        token: str,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        retries: int = DEFAULT_RETRIES,
    ) -> None:
        self.base = base.rstrip("/")
        self.namespace = namespace
        self.environment = environment
        self._token = token
        self.timeout_s = timeout_s
        self.retries = retries

    def _url(self, path: str) -> str:
        return self.base + path

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Authorization": "Bearer " + self._token, "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        last_err: Exception | None = None
        for attempt in range(1, self.retries + 1):
            req = urllib.request.Request(
                self._url(path), data=data, headers=headers, method=method
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                    raw = resp.read().decode("utf-8")
                    parsed = json.loads(raw) if raw else {}
                    return int(resp.status), parsed
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(raw) if raw else {}
                except json.JSONDecodeError:
                    parsed = {"ok": False, "error": {"code": "http_error", "detail": raw[:200]}}
                return int(exc.code), parsed
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_err = exc
                if attempt < self.retries:
                    time.sleep(min(2 ** (attempt - 1), 4))
                    continue
                raise KsUnavailable(f"KS unreachable after {self.retries} tries: {exc}") from exc
        raise KsUnavailable(str(last_err or "unknown"))

    def read_context(self) -> dict[str, Any]:
        code, data = self._request(
            "GET",
            f"/v1/namespaces/{self.namespace}/environments/{self.environment}/context",
        )
        if code != 200:
            raise RuntimeError(f"context read HTTP {code}: {(data.get('error') or {})}")
        return data

    def resolve_active(self) -> dict[str, Any]:
        code, data = self._request("GET", f"/v1/namespaces/{self.namespace}/active")
        if code == 404:
            return {"corpus_id": None, "previous_corpus_id": None, "empty": True}
        if code != 200:
            raise RuntimeError(f"active HTTP {code}: {(data.get('error') or {})}")
        return data

    def put_context(
        self,
        *,
        expected_revision: int,
        body: dict[str, Any],
        evidence: list[str] | None = None,
    ) -> dict[str, Any]:
        code, data = self._request(
            "PUT",
            f"/v1/namespaces/{self.namespace}/environments/{self.environment}/context",
            {
                "expected_revision": expected_revision,
                "body": body,
                "evidence": evidence or [],
            },
        )
        if code == 409:
            raise ContextConflict(
                str((data.get("error") or {}).get("detail") or "conflict"),
                current=None,
            )
        if code != 200:
            raise RuntimeError(f"context put HTTP {code}: {(data.get('error') or {})}")
        return data

    def search(
        self,
        *,
        corpus_id: str,
        q: str,
        mode: str = "fts",
        limit: int = 8,
    ) -> dict[str, Any]:
        if not corpus_id or corpus_id == "active":
            raise RuntimeError("corpus_id required (pinned); refuse corpus_id=active")
        code, data = self._request(
            "POST",
            "/v1/search",
            {
                "namespace": self.namespace,
                "corpus_id": corpus_id,
                "q": q,
                "mode": mode,
                "limit": limit,
            },
        )
        if code != 200:
            raise RuntimeError(f"search HTTP {code}: {(data.get('error') or {})}")
        return data

    def get_chunk(self, *, corpus_id: str, chunk_id: str) -> dict[str, Any]:
        if not corpus_id or corpus_id == "active":
            raise RuntimeError("corpus_id required (pinned); refuse corpus_id=active")
        if not chunk_id:
            raise RuntimeError("chunk_id required")
        code, data = self._request(
            "GET",
            f"/v1/corpora/{corpus_id}/chunks/{chunk_id}?namespace={self.namespace}",
        )
        if code != 200:
            raise RuntimeError(f"get chunk HTTP {code}: {(data.get('error') or {})}")
        return data

    @staticmethod
    def verify_citation(*, hit: dict[str, Any], fragment: dict[str, Any]) -> dict[str, Any]:
        """Compare search hit vs get fragment. Never claim verified on mismatch."""
        fields = (
            "repository",
            "commit_sha",
            "path",
            "start_line",
            "end_line",
            "content_hash",
            "citation",
        )
        mismatches = [
            f for f in fields if hit.get(f) is not None and hit.get(f) != fragment.get(f)
        ]
        ok = not mismatches and bool(fragment.get("content_hash")) and bool(
            fragment.get("citation")
        )
        return {
            "ok": ok,
            "verified": ok,
            "mismatches": mismatches,
            "citation": fragment.get("citation"),
            "content_hash": fragment.get("content_hash"),
            "repository": fragment.get("repository"),
            "commit_sha": fragment.get("commit_sha"),
            "path": fragment.get("path"),
            "start_line": fragment.get("start_line"),
            "end_line": fragment.get("end_line"),
        }

    def begin(self) -> Session:
        ctx = self.read_context()
        active = self.resolve_active()
        session = Session(
            namespace=self.namespace,
            environment=self.environment,
            base=self.base,
            revision=int(ctx.get("revision") or 0),
            body=dict(ctx.get("body") or {}),
            corpus_id=active.get("corpus_id"),
            previous_corpus_id=active.get("previous_corpus_id"),
            author=ctx.get("author"),
            updated_at=ctx.get("updated_at"),
        )
        session.notes.append("corpus_id pinned from resolve_active for retrieval only")
        return session

    def refresh_context_keep_pin(self, session: Session) -> Session:
        """Reload mutable context; never change pinned corpus_id."""
        pinned = session.corpus_id
        prev = session.previous_corpus_id
        ctx = self.read_context()
        session.revision = int(ctx.get("revision") or 0)
        session.body = dict(ctx.get("body") or {})
        session.author = ctx.get("author")
        session.updated_at = ctx.get("updated_at")
        session.corpus_id = pinned
        session.previous_corpus_id = prev
        session.notes.append(
            f"refreshed context revision {session.revision}; corpus_id pin kept {pinned}"
        )
        return session

    def finish(
        self,
        session: Session,
        *,
        patch: dict[str, Any],
        evidence: list[str] | None = None,
        max_conflict_retries: int = 3,
    ) -> Session:
        # Persist intent before any network write. A killed client or lost response
        # leaves a recoverable journal entry, never an assertion of non-commit.
        operation = self.save_local_handoff(
            session, patch=patch, reason="write_outcome_unknown",
            extra={"evidence": evidence or []},
        )
        base_body = dict(session.body)
        try:
            body = apply_context_patch(base_body, patch)
        except BodyLimitError as exc:
            path = self.save_local_handoff(
                session, patch=patch, reason="body_limit", extra={"detail": str(exc)}
            )
            session.local_path = path
            raise UnresolvedMergeConflict(
                [str(exc)], remote={"body": base_body}, handoff_path=path
            ) from exc
        expected = session.revision
        last_conflict: ContextConflict | None = None
        for attempt in range(max_conflict_retries + 1):
            try:
                out = self.put_context(
                    expected_revision=expected, body=body, evidence=evidence
                )
                session.revision = int(out.get("revision") or expected + 1)
                session.body = dict(out.get("body") or body)
                session.author = out.get("author")
                session.updated_at = out.get("updated_at")
                receipt = json.loads(operation.read_text(encoding="utf-8"))
                receipt.update(unsynced=False, reason="committed", receipt=out,
                               note="Committed receipt; local session publication may still be pending.")
                _publish_json(operation, receipt, replace=True)
                return session
            except ContextConflict as exc:
                last_conflict = exc
                if attempt >= max_conflict_retries:
                    break
                remote = self.read_context()
                expected = int(remote.get("revision") or 0)
                remote_body = dict(remote.get("body") or {})
                merged, conflicts = three_way_merge_context(
                    base_body, remote_body, patch
                )
                if conflicts:
                    path = self.save_local_handoff(
                        session,
                        patch=patch,
                        reason="unresolved_merge",
                        extra={
                            "conflicts": conflicts,
                            "remote_revision": expected,
                            "remote_body": remote_body,
                            "base_body": base_body,
                        },
                    )
                    session.local_path = path
                    session.notes.append(
                        f"unresolved merge at revision {expected}: {', '.join(conflicts)}"
                    )
                    raise UnresolvedMergeConflict(
                        conflicts,
                        remote={"revision": expected, "body": remote_body},
                        handoff_path=path,
                    ) from exc
                body = merged
                session.notes.append(
                    f"three-way merge after 409 at revision {expected} (attempt {attempt + 1})"
                )
            except KsUnavailable:
                path = self.save_local_handoff(session, patch=patch, reason="ks_unavailable")
                session.local_path = path
                session.notes.append(f"KS unavailable; local handoff {path}")
                raise
        raise ContextConflict(
            f"gave up after {max_conflict_retries} OCC retries",
            current={"expected": expected},
        ) from last_conflict

    def save_local_handoff(
        self,
        session: Session,
        *,
        patch: dict[str, Any] | None = None,
        reason: str,
        extra: dict[str, Any] | None = None,
    ) -> Path:
        LOCAL_HANDOFF_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        operation_id = uuid.uuid4().hex
        path = LOCAL_HANDOFF_DIR / f"{self.namespace.replace('/', '_')}-{self.environment}-{ts}-{operation_id}.json"
        payload: dict[str, Any] = {
            "operation_id": operation_id,
            "reason": reason,
            "unsynced": True,
            "session": session.to_dict(),
            "pending_patch": patch or {},
            "note": (
                "Unconfirmed write outcome. Read remote context/history before retrying; "
                "a lost response may follow a commit. Never force-overwrite remote."
            ),
        }
        if extra:
            payload.update(extra)
        _publish_json(path, payload)
        return path


def _default_paths(environment: str) -> tuple[Path, str]:
    if environment == "stage":
        return Path.home() / ".ks" / "http-context-stg.curl", "http://127.0.0.1:8080"
    return Path.home() / ".ks" / "http-context-prod.curl", "http://127.0.0.1:8080"


def _workflow_from_args(args: argparse.Namespace) -> ContextWorkflow:
    curl = Path(args.curl_config) if args.curl_config else _default_paths(args.environment)[0]
    base = args.base or _default_paths(args.environment)[1]
    token = _load_token(
        Path(args.token_file) if args.token_file else None,
        curl if curl.is_file() else None,
    )
    return ContextWorkflow(
        base=base,
        namespace=args.namespace,
        environment=args.environment,
        token=token,
        timeout_s=args.timeout_s,
        retries=args.retries,
    )


def _session_path_for(args: argparse.Namespace) -> Path:
    if getattr(args, "session", None):
        return Path(args.session)
    return default_session_path(args.namespace, args.environment)


def _print_finish_errors(session: Session, exc: Exception) -> int:
    if isinstance(exc, KsUnavailable):
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "ks_unavailable",
                    "detail": str(exc),
                    "local_handoff": str(session.local_path) if session.local_path else None,
                }
            )
        )
        return 2
    if isinstance(exc, UnresolvedMergeConflict):
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "unresolved_merge",
                    "detail": str(exc),
                    "conflicts": exc.conflicts,
                    "remote": exc.remote,
                    "local_handoff": str(exc.handoff_path) if exc.handoff_path else None,
                },
                indent=2,
                default=str,
            )
        )
        return 3
    if isinstance(exc, ContextConflict):
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "context_conflict",
                    "detail": str(exc),
                    "current": exc.current,
                },
                indent=2,
                default=str,
            )
        )
        return 3
    raise exc


RETRIEVAL_COMMANDS = {
    "sources": "Show repository pins, indexed file counts and search modes",
    "search": "FTS search with session-pinned corpus_id",
    "get": "Read a chunk and optionally match its hash",
    "verify": "Search and verify a citation and hash",
}


def _add_retrieval_args(parser: argparse.ArgumentParser, command: str) -> None:
    parser.add_argument("--session", type=Path)
    if command == "sources":
        parser.add_argument("--repository", help="Check one repository against the pinned manifest")
    elif command == "get":
        parser.add_argument("--chunk-id", required=True)
        parser.add_argument("--expect-hash", default="", help="Require the fragment to match this content hash")
    else:
        parser.add_argument("--q", required=True)
        parser.add_argument("--mode", default="fts")
        parser.add_argument("--limit", type=int, default=8)
        parser.add_argument("--translate-ru", action="store_true", help="Prepare Russian FTS text on the client")
        if command == "verify":
            parser.add_argument("--hit", type=int, default=0, help="0-based hit index to verify")


def _main(
    argv: list[str] | None = None, *, prog: str | None = None, retrieval_command: str | None = None,
) -> int:
    p = argparse.ArgumentParser(
        prog=prog,
        description=(
            "KS working entrypoint: begin → search/get/verify → checkpoint/finish. "
            "Context is data (not permissions). Corpus pin is separate from context body."
        )
    )
    p.add_argument("--namespace", default="example")
    p.add_argument("--environment", choices=("prod", "stage", "dev"), required=True)
    p.add_argument("--base", default="")
    p.add_argument("--curl-config", default="")
    p.add_argument("--token-file", default="")
    p.add_argument("--timeout-s", type=float, default=DEFAULT_TIMEOUT_S)
    p.add_argument("--retries", type=int, default=DEFAULT_RETRIES)
    if retrieval_command is not None:
        p.set_defaults(cmd=retrieval_command)
        _add_retrieval_args(p, retrieval_command)
    else:
        sub = p.add_subparsers(dest="cmd", required=True)

        b = sub.add_parser("begin", help="Read context + pin corpus_id; persist session")
        b.add_argument("--session", type=Path, help="session path (default ~/.ks/sessions/…)")

        st = sub.add_parser("status", help="Show session or live context summary")
        st.add_argument("--session", type=Path, help="optional session JSON from begin")

        rs = sub.add_parser("resume", help="Load persisted session; optional context refresh keeps pin")
        rs.add_argument("--session", type=Path, help="session path (default ~/.ks/sessions/…)")
        rs.add_argument(
            "--refresh-context",
            action="store_true",
            help="re-read context revision/body; never change pinned corpus_id",
        )

        for command, description in RETRIEVAL_COMMANDS.items():
            _add_retrieval_args(sub.add_parser(command, help=description), command)

        ck = sub.add_parser("checkpoint", help="OCC progress patch (same as finish with inline fields)")
        ck.add_argument("--session", type=Path, help="session path")
        ck.add_argument("--progress", default="")
        ck.add_argument("--next-action", default="")
        ck.add_argument("--handoff", default="")
        ck.add_argument("--evidence", action="append", default=[])

        fin = sub.add_parser("finish", help="OCC update with handoff patch file")
        fin.add_argument("--session", type=Path, help="session path")
        fin.add_argument("--patch", type=Path, required=True, help="JSON patch for context body")
        fin.add_argument("--evidence", action="append", default=[])

    args = p.parse_args(argv)
    wf = _workflow_from_args(args)

    if args.cmd == "begin":
        try:
            session = wf.begin()
        except KsUnavailable as exc:
            print(json.dumps({"ok": False, "error": "ks_unavailable", "detail": str(exc)}))
            return 2
        path = save_session_file(session, args.session)
        print(
            json.dumps(
                {"ok": True, "session_path": str(path), "session": session.to_dict()},
                indent=2,
            )
        )
        return 0

    if args.cmd == "status":
        if args.session and args.session.is_file():
            print(args.session.read_text(encoding="utf-8"))
            return 0
        sp = default_session_path(args.namespace, args.environment)
        pinned = None
        previous = None
        if sp.is_file():
            sess = load_session_file(sp)
            pinned = sess.corpus_id
            previous = sess.previous_corpus_id
        try:
            ctx = wf.read_context()
            active = wf.resolve_active()
        except KsUnavailable as exc:
            print(json.dumps({"ok": False, "error": "ks_unavailable", "detail": str(exc)}))
            return 2
        print(
            json.dumps(
                {
                    "ok": True,
                    "session_path": str(sp) if sp.is_file() else None,
                    "revision": ctx.get("revision"),
                    "pinned_corpus_id": pinned,
                    "previous_corpus_id": previous,
                    "live_active_corpus_id": active.get("corpus_id"),
                    "goal": (ctx.get("body") or {}).get("goal"),
                    "progress": (ctx.get("body") or {}).get("progress"),
                    "next_action": (ctx.get("body") or {}).get("next_action"),
                    "gitlab_links": (ctx.get("body") or {}).get("gitlab_links"),
                },
                indent=2,
            )
        )
        return 0

    if args.cmd == "resume":
        path = _session_path_for(args)
        if not path.is_file():
            print(json.dumps({"ok": False, "error": "no_session", "session_path": str(path)}))
            return 2
        session = load_session_file(path)
        if args.refresh_context:
            try:
                session = wf.refresh_context_keep_pin(session)
            except KsUnavailable as exc:
                print(json.dumps({"ok": False, "error": "ks_unavailable", "detail": str(exc)}))
                return 2
            save_session_file(session, path)
        print(
            json.dumps(
                {"ok": True, "session_path": str(path), "session": session.to_dict()},
                indent=2,
            )
        )
        return 0

    if args.cmd in ("sources", "search", "get", "verify", "checkpoint", "finish"):
        path = _session_path_for(args)
        if not path.is_file():
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "no_session",
                        "detail": "run begin first",
                        "session_path": str(path),
                    }
                )
            )
            return 2
        session = load_session_file(path)
        if args.cmd in ("sources", "search", "get", "verify") and session.corpus_id in (None, "", "active"):
            print(json.dumps({"ok": False, "error": "corpus_id_required", "detail": "session pin missing"}))
            return 2

    if args.cmd == "sources":
        ws = urllib.parse.quote(wf.namespace, safe="")
        pin = urllib.parse.quote(session.corpus_id, safe="")
        route = f"/v1/namespaces/{ws}/corpora/{pin}/sources"
        if args.repository:
            route += "?" + urllib.parse.urlencode({"repository": args.repository})
        try:
            code, result = wf._request("GET", route)
        except KsUnavailable as exc:
            print(json.dumps({"ok": False, "error": "ks_unavailable", "detail": str(exc)}))
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if code == 200 else 2

    search_meta: dict[str, str] = {}
    if args.cmd in ("search", "verify"):
        search_query = args.q
        if args.translate_ru and args.mode == "fts":
            from ks.query_ru import TranslationUnavailable, prepare_ru_query

            try:
                search_query, method = prepare_ru_query(args.q)
            except TranslationUnavailable as exc:
                print(json.dumps({"ok": False, "error": "translation_unavailable", "detail": str(exc)}))
                return 2
            if method != "original":
                search_meta = {"search_query": search_query, "translation": method}

    if args.cmd == "search":
        try:
            out = wf.search(
                corpus_id=session.corpus_id, q=search_query, mode=args.mode, limit=args.limit
            )
        except (KsUnavailable, RuntimeError) as exc:
            print(json.dumps({"ok": False, "error": "search_failed", "detail": str(exc)}))
            return 2
        print(
            json.dumps(
                {
                    "ok": True,
                    "corpus_id": session.corpus_id,
                    "q": args.q,
                    **search_meta,
                    "n_hits": len(out.get("hits") or []),
                    "hits": out.get("hits") or [],
                },
                indent=2,
            )
        )
        return 0

    if args.cmd == "get":
        try:
            frag = wf.get_chunk(corpus_id=session.corpus_id, chunk_id=args.chunk_id)
        except (KsUnavailable, RuntimeError) as exc:
            print(json.dumps({"ok": False, "error": "get_failed", "detail": str(exc)}))
            return 2
        verified = True
        if args.expect_hash:
            verified = frag.get("content_hash") == args.expect_hash
        print(
            json.dumps(
                {
                    "ok": True,
                    "verified": verified,
                    "corpus_id": session.corpus_id,
                    "chunk_id": args.chunk_id,
                    "citation": frag.get("citation"),
                    "content_hash": frag.get("content_hash"),
                    "repository": frag.get("repository"),
                    "commit_sha": frag.get("commit_sha"),
                    "path": frag.get("path"),
                    "start_line": frag.get("start_line"),
                    "end_line": frag.get("end_line"),
                    "body": frag.get("body"),
                },
                indent=2,
            )
        )
        return 0 if verified else 4

    if args.cmd == "verify":
        try:
            found = wf.search(
                corpus_id=session.corpus_id, q=search_query, mode=args.mode, limit=args.limit
            )
            hits = found.get("hits") or []
            if not hits:
                print(json.dumps({"ok": False, "error": "no_hits", "q": args.q, **search_meta}))
                return 4
            if args.hit < 0 or args.hit >= len(hits):
                print(json.dumps({"ok": False, "error": "hit_index", "n_hits": len(hits)}))
                return 2
            hit = hits[args.hit]
            frag = wf.get_chunk(corpus_id=session.corpus_id, chunk_id=hit["chunk_id"])
            check = ContextWorkflow.verify_citation(hit=hit, fragment=frag)
        except (KsUnavailable, RuntimeError) as exc:
            print(json.dumps({"ok": False, "error": "verify_failed", "detail": str(exc)}))
            return 2
        print(
            json.dumps(
                {
                    "ok": bool(check["ok"]),
                    "q": args.q,
                    **search_meta,
                    "corpus_id": session.corpus_id,
                    "hit_index": args.hit,
                    "verification": check,
                    "body_preview": (frag.get("body") or "")[:500],
                },
                indent=2,
            )
        )
        return 0 if check["ok"] else 4

    if args.cmd == "checkpoint":
        patch: dict[str, Any] = {}
        if args.progress:
            patch["progress"] = args.progress
        if args.next_action:
            patch["next_action"] = args.next_action
        if args.handoff:
            patch["handoff"] = args.handoff
        if not patch:
            print(json.dumps({"ok": False, "error": "empty_patch"}))
            return 2
        try:
            out = wf.finish(session, patch=patch, evidence=list(args.evidence or []))
        except (KsUnavailable, UnresolvedMergeConflict, ContextConflict) as exc:
            return _print_finish_errors(session, exc)
        save_session_file(out, path)
        print(
            json.dumps(
                {"ok": True, "session_path": str(path), "session": out.to_dict()},
                indent=2,
            )
        )
        return 0

    if args.cmd == "finish":
        patch = json.loads(args.patch.read_text(encoding="utf-8"))
        try:
            out = wf.finish(session, patch=patch, evidence=list(args.evidence or []))
        except (KsUnavailable, UnresolvedMergeConflict, ContextConflict) as exc:
            return _print_finish_errors(session, exc)
        save_session_file(out, path)
        print(
            json.dumps(
                {"ok": True, "session_path": str(path), "session": out.to_dict()},
                indent=2,
            )
        )
        return 0

    return 2


def main(
    argv: list[str] | None = None, *, prog: str | None = None, retrieval_command: str | None = None,
) -> int:
    try:
        return _main(argv, prog=prog, retrieval_command=retrieval_command)
    except SessionFileConflict as exc:
        print(json.dumps({"ok": False, "error": "session_conflict", "detail": str(exc)}))
        return 3


if __name__ == "__main__":
    # Ensure token never appears if someone sets verbose logging later.
    raise SystemExit(main())
