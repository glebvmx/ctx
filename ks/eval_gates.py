"""Promote decision from eval reports. Citation is not relevance."""

from __future__ import annotations

from typing import Any


def nbd_relevance_ok(report: dict[str, Any]) -> bool:
    scored = [
        r
        for r in report.get("results") or []
        if r.get("relevance_scored")
    ]
    return bool(scored) and all(r.get("relevance_ok") for r in scored)


def promote_ready(
    *,
    citation: dict[str, Any],
    holdout: dict[str, Any],
    nbd: dict[str, Any],
    distributed: dict[str, Any],
    qemu: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cite = bool(citation.get("ok")) and citation.get("citation_ok") == citation.get(
        "chunks"
    )
    holdout_rel = bool(holdout.get("relevance_ok")) and not holdout.get(
        "citation_unverified"
    )
    nbd_rel = nbd_relevance_ok(nbd) and not nbd.get("citation_unverified")
    dist_ok = bool(distributed.get("ok"))
    qemu_rel = True
    if qemu is not None:
        qemu_rel = bool(qemu.get("relevance_ok")) and not qemu.get("citation_unverified")
    ready = bool(cite and holdout_rel and nbd_rel and dist_ok and qemu_rel)
    return {
        "citation_ok": cite,
        "holdout_relevance_ok": holdout_rel,
        "nbd_relevance_ok": nbd_rel,
        "distributed_terms_ok": dist_ok,
        "qemu_hypervisor_relevance_ok": qemu_rel if qemu is not None else None,
        "promote_ready": ready,
        "rca_closed": False,
        "production_agents": "not retargeted",
        "workspace": "example",
    }
