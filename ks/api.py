from __future__ import annotations

from typing import Any

from ks.errors import KsError
from ks.store import Store
from ks.version import payload as version_payload


def handle(store: Store | None, req: dict[str, Any]) -> dict[str, Any]:
    op = req.get("op")
    try:
        if op == "version":
            return version_payload()
        if store is None:
            raise KsError("invalid_request", "store required")
        if op == "resolve_active":
            return store.resolve_active()
        if op == "get_manifest":
            return store.get_corpus(str(req.get("corpus_id") or ""))
        if op == "get":
            return store.get_fragment(
                corpus_id=str(req.get("corpus_id") or ""),
                repository=str(req.get("repository") or ""),
                commit_sha=str(req.get("commit_sha") or ""),
                path=str(req.get("path") or ""),
                start_line=int(req["start_line"]),
                end_line=int(req["end_line"]),
            )
        if op == "search":
            return store.search(
                corpus_id=str(req.get("corpus_id") or ""),
                mode=str(req.get("mode") or ""),
                limit=int(req.get("limit") or 0),
                q=str(req.get("q") or ""),
                symbol=str(req.get("symbol") or ""),
                path=str(req.get("path") or ""),
            )
        if op == "set_gates":
            return store.set_gates(
                str(req.get("corpus_id") or ""),
                passed=bool(req.get("passed")),
            )
        if op == "promote":
            return store.promote(str(req.get("corpus_id") or ""))
        if op == "rollback":
            return store.rollback(str(req.get("corpus_id") or ""))
        raise KsError("invalid_request", f"unknown op {op!r}")
    except (KeyError, TypeError, ValueError) as exc:
        raise KsError("invalid_request", str(exc)) from exc
