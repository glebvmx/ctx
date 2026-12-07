"""NBD eight against a corpus that includes linux-stable nbd.c. RCA stays OPEN.

`ok` is transport success. It is not relevance.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Any

from ks.api import handle
from ks.errors import KsError
from ks.eval_golden import REPO
from ks.store import Store

LINUX_STABLE = "sample-org/linux-stable"
PIN = "872117cdbfa6f5544dea9303a6fcc57262e40204"
NBD_PATH = "drivers/block/nbd.c"
SOURCE_KIND = "source"
SCORED_KINDS = frozenset({"source", "journal", "narrative"})


def _nbd_source_hit(hits: list[dict[str, Any]]) -> bool:
    return any(
        h["repository"] == LINUX_STABLE
        and h["path"] == NBD_PATH
        and h["commit_sha"] == PIN
        for h in hits
    )


def _expect_paths_hit(
    hits: list[dict[str, Any]], expect_repo: str, expect_paths: list[str]
) -> list[str]:
    found: list[str] = []
    for path in expect_paths:
        if any(
            h["path"] == path and (not expect_repo or h["repository"] == expect_repo)
            for h in hits
        ):
            found.append(path)
    return found


def eval_nbd(store: Store, corpus_id: str, questions: list[dict[str, Any]]) -> dict[str, Any]:
    results = []
    unverified = 0
    for q in questions:
        kind = q.get("target_kind") or "unlabeled"
        kwargs = {
            "op": "search",
            "corpus_id": corpus_id,
            "mode": "fts",
            "q": q["query"],
            "limit": int(q.get("top_k") or 8),
        }
        t0 = time.perf_counter()
        try:
            resp = handle(store, kwargs)
            err = None
        except KsError as exc:
            resp = exc.envelope()
            err = exc.code
        ms = (time.perf_counter() - t0) * 1000.0
        hits = resp.get("hits") or []
        cite_ok = True
        for h in hits:
            try:
                got = store.get_fragment(
                    corpus_id=h["corpus_id"],
                    repository=h["repository"],
                    commit_sha=h["commit_sha"],
                    path=h["path"],
                    start_line=h["start_line"],
                    end_line=h["end_line"],
                )
            except KsError:
                cite_ok = False
                unverified += 1
                continue
            if got["citation"] != h["citation"] or got["content_hash"] != h["content_hash"]:
                cite_ok = False
                unverified += 1
        expect_repo = REPO.get(q.get("repo_id") or "", "")
        expect_paths = q.get("expect_paths") or []
        found = _expect_paths_hit(hits, expect_repo, expect_paths)
        nbd_hit = _nbd_source_hit(hits)
        scored = kind in SCORED_KINDS
        if kind == SOURCE_KIND:
            relevance_ok = nbd_hit
        elif scored:
            relevance_ok = bool(expect_paths) and len(found) == len(expect_paths)
        else:
            relevance_ok = None
        results.append(
            {
                "id": q["id"],
                "target_kind": kind,
                "ok": err is None,
                "error": err,
                "latency_ms": round(ms, 3),
                "n_hits": len(hits),
                "citation_ok": cite_ok,
                "relevance_scored": scored,
                "relevance_ok": relevance_ok,
                "expect_paths_hit": found,
                "linux_stable_nbd_in_topk": nbd_hit,
                "paths": [h["path"] for h in hits],
                "repositories": [h["repository"] for h in hits],
                "retrieval_version": resp.get("retrieval_version"),
                "rca_closed": False,
            }
        )
    has_nbd = False
    with store.connect() as conn:
        row = conn.execute(
            """
            SELECT 1 FROM blobs
            WHERE corpus_id=%s AND repository=%s AND commit_sha=%s AND path=%s
            """,
            (corpus_id, LINUX_STABLE, PIN, NBD_PATH),
        ).fetchone()
        has_nbd = row is not None
    scored_rows = [r for r in results if r["relevance_scored"]]
    transport_ok = all(r["ok"] for r in results)
    citation_ok = unverified == 0 and all(r["citation_ok"] for r in results)
    relevance_ok = bool(scored_rows) and all(r["relevance_ok"] for r in scored_rows)
    return {
        "ok": transport_ok,
        "citation_ok": citation_ok,
        "relevance_ok": relevance_ok,
        "rca_closed": False,
        "linux_stable_nbd_present": has_nbd,
        "corpus_id": corpus_id,
        "citation_unverified": unverified != 0,
        "citation_unverified_count": unverified,
        "total": len(questions),
        "scored": len(scored_rows),
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--dsn", default=os.environ.get("KS_PG_DSN", ""))
    p.add_argument("--corpus-id", required=True)
    p.add_argument("--questions", required=True)
    p.add_argument("--report", required=True)
    args = p.parse_args(argv)
    questions = json.loads(Path(args.questions).read_text(encoding="utf-8"))
    if isinstance(questions, dict):
        questions = questions["questions"]
    store = Store(args.dsn)
    store.init()
    out = eval_nbd(store, args.corpus_id, questions)
    Path(args.report).write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: out[k] for k in out if k != "results"}, indent=2))
    # Transport+citation is not a relevance pass. Non-zero if relevance failed.
    if not out["ok"] or out["citation_unverified"] or not out["linux_stable_nbd_present"]:
        return 2
    return 0 if out["relevance_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
