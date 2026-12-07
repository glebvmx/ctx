from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Any

from ks.api import handle
from ks.errors import KsError
from ks.store import Store

REPO = {
    "libvirt": "sample-org/libvirt",
    "proxmox-qemu-server": "sample-org/proxmox-qemu-server",
    "linux-stable": "sample-org/linux-stable",
    "qemu": "sample-org/qemu",
}


def _overlap(hit: dict[str, Any], start: int, end: int) -> bool:
    return not (hit["end_line"] < start or hit["start_line"] > end)


def _units_hit(q: dict[str, Any], hits: list[dict[str, Any]]) -> set[str]:
    repo = REPO[q["repo_id"]]
    found: set[str] = set()
    ranges = q.get("expect_line_ranges") or []
    paths = q.get("expect_paths") or []
    for path in paths:
        if ranges:
            for a, b in ranges:
                key = f"{repo}:{path}:{a}-{b}"
                for h in hits:
                    if h["repository"] == repo and h["path"] == path and _overlap(h, a, b):
                        found.add(key)
                        break
        else:
            key = f"{repo}:{path}"
            if any(h["repository"] == repo and h["path"] == path for h in hits):
                found.add(key)
    return found


def _labeled(q: dict[str, Any]) -> list[str]:
    repo = REPO[q["repo_id"]]
    paths = q.get("expect_paths") or []
    ranges = q.get("expect_line_ranges") or []
    if ranges:
        return [f"{repo}:{p}:{a}-{b}" for p in paths for a, b in ranges]
    return [f"{repo}:{p}" for p in paths]


def eval_set(store: Store, corpus_id: str, questions: list[dict[str, Any]]) -> dict[str, Any]:
    results = []
    unverified = 0
    recs: list[float] = []
    hits_pos: list[float] = []
    rrs: list[float] = []
    lat: list[float] = []
    for q in questions:
        mode = "fts"
        kwargs: dict[str, Any] = {
            "op": "search",
            "corpus_id": corpus_id,
            "mode": mode,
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
        lat.append(ms)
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
        negative = bool(q.get("negative"))
        forbid = q.get("forbid_paths") or []
        forbidden_hit = any(h["path"] in forbid for h in hits)
        labeled = _labeled(q) if not negative else []
        found = _units_hit(q, hits) if not negative else set()
        recall = (len(found) / len(labeled)) if labeled else None
        hit = 1.0 if found else 0.0
        rr = 0.0
        expect_paths = q.get("expect_paths") or []
        if not negative:
            for i, h in enumerate(hits, start=1):
                if h["path"] in expect_paths and h["repository"] == REPO[q["repo_id"]]:
                    rr = 1.0 / i
                    break
        transport_ok = err is None
        if negative:
            if forbid:
                relevance_ok = not forbidden_hit
            else:
                relevance_ok = len(hits) == 0
            rrs.append(0.0)
        else:
            if recall is not None:
                recs.append(recall)
            hits_pos.append(hit)
            rrs.append(rr)
            relevance_ok = hit == 1.0
        results.append(
            {
                "id": q["id"],
                "kind": q.get("kind"),
                "negative": negative,
                "ok": transport_ok,
                "relevance_ok": relevance_ok,
                "mode": mode,
                "error": err,
                "latency_ms": round(ms, 3),
                "n_hits": len(hits),
                "recall_at_k": recall,
                "hit": None if negative else hit,
                "rr": rr,
                "found_units": sorted(found),
                "labeled_units": labeled,
                "misses": sorted(set(labeled) - found),
                "citation_ok": cite_ok,
                "paths": [h["path"] for h in hits],
                "retrieval_version": resp.get("retrieval_version"),
                "query": resp.get("query"),
            }
        )
    positives = [q for q in questions if not q.get("negative")]
    transport_ok = all(r["ok"] for r in results)
    relevance_ok = all(r["relevance_ok"] for r in results)
    return {
        "ok": transport_ok,
        "citation_ok": unverified == 0,
        "relevance_ok": relevance_ok,
        "corpus_id": corpus_id,
        "total": len(questions),
        "positives": len(positives),
        "citation_unverified": unverified != 0,
        "citation_unverified_count": unverified,
        "recall_at_k": (sum(recs) / len(recs)) if recs else None,
        "hit_rate": (sum(hits_pos) / len(hits_pos)) if hits_pos else None,
        "mrr": (sum(rrs) / len(rrs)) if rrs else None,
        "latency_ms_min": min(lat) if lat else None,
        "latency_ms_avg": (sum(lat) / len(lat)) if lat else None,
        "latency_ms_max": max(lat) if lat else None,
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--dsn", default=os.environ.get("KS_PG_DSN", ""))
    p.add_argument("--corpus-id", required=True)
    p.add_argument("--golden", required=True)
    p.add_argument(
        "--set", dest="which", required=True, choices=["tuning", "holdout", "questions"]
    )
    p.add_argument("--report", required=True)
    args = p.parse_args(argv)
    golden = json.loads(Path(args.golden).read_text(encoding="utf-8"))
    store = Store(args.dsn)
    store.init()
    out = eval_set(store, args.corpus_id, golden[args.which])
    out["set"] = args.which
    out["golden"] = args.golden
    Path(args.report).write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: out[k] for k in out if k != "results"}, indent=2))
    if not out["ok"] or out["citation_unverified"]:
        return 2
    return 0 if out["relevance_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
