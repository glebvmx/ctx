"""Operational context body validation. User text is data — never executed."""

from __future__ import annotations

from typing import Any

from ks.errors import KsError

ENVIRONMENTS = frozenset({"prod", "stage", "dev"})
FACT_KINDS = frozenset({"observed", "reported", "unknown"})

HANDOFF_MAX = 4000
TEXT_MAX = 512
EVIDENCE_MAX = 32
LINKS_MAX = 32
DECISIONS_MAX = 32
URL_MAX = 512


def require_environment(environment: str) -> str:
    if environment not in ENVIRONMENTS:
        raise KsError("invalid_request", "environment")
    return environment


def _fact(value: Any, *, field: str) -> dict[str, Any]:
    if value is None:
        return {"kind": "unknown", "value": None, "evidence_refs": []}
    if not isinstance(value, dict):
        raise KsError("invalid_request", field)
    kind = str(value.get("kind") or "unknown")
    if kind not in FACT_KINDS:
        raise KsError("invalid_request", f"{field}.kind")
    refs = value.get("evidence_refs") or []
    if not isinstance(refs, list) or len(refs) > EVIDENCE_MAX:
        raise KsError("invalid_request", f"{field}.evidence_refs")
    out_refs: list[str] = []
    for ref in refs:
        s = str(ref)
        if len(s) > URL_MAX:
            raise KsError("invalid_request", f"{field}.evidence_refs")
        out_refs.append(s)
    raw = value.get("value")
    if raw is not None and not isinstance(raw, (str, int, float, bool, dict, list)):
        raise KsError("invalid_request", f"{field}.value")
    if isinstance(raw, str) and len(raw) > TEXT_MAX:
        raise KsError("invalid_request", f"{field}.value")
    return {"kind": kind, "value": raw, "evidence_refs": out_refs}


def _text(value: Any, *, field: str, max_len: int = TEXT_MAX) -> str | None:
    if value is None:
        return None
    s = str(value)
    if len(s) > max_len:
        raise KsError("invalid_request", field)
    return s


def _str_list(value: Any, *, field: str, max_n: int = LINKS_MAX) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > max_n:
        raise KsError("invalid_request", field)
    out: list[str] = []
    for item in value:
        s = str(item)
        if len(s) > URL_MAX:
            raise KsError("invalid_request", field)
        out.append(s)
    return out


def normalize_context_body(raw: Any) -> dict[str, Any]:
    """Validate and normalize a context body. Rejects unknown top-level keys."""
    if not isinstance(raw, dict):
        raise KsError("invalid_request", "body")
    allowed = {
        "confirmed_state",
        "deployed_pins",
        "goal",
        "stage",
        "owner",
        "progress",
        "blocker",
        "next_action",
        "gitlab_links",
        "decisions",
        "handoff",
    }
    unknown = set(raw) - allowed
    if unknown:
        raise KsError("invalid_request", f"unknown fields: {sorted(unknown)[:6]}")

    pins = raw.get("deployed_pins") or {}
    if not isinstance(pins, dict) or len(pins) > 32:
        raise KsError("invalid_request", "deployed_pins")
    pin_out: dict[str, Any] = {}
    for k, v in pins.items():
        key = str(k)
        if len(key) > 64:
            raise KsError("invalid_request", "deployed_pins")
        pin_out[key] = _fact(v if isinstance(v, dict) else {"kind": "reported", "value": v}, field=f"deployed_pins.{key}")

    gl = raw.get("gitlab_links") or {}
    if not isinstance(gl, dict):
        raise KsError("invalid_request", "gitlab_links")
    gitlab_links = {
        "issues": _str_list(gl.get("issues"), field="gitlab_links.issues"),
        "mrs": _str_list(gl.get("mrs"), field="gitlab_links.mrs"),
        "pipelines": _str_list(gl.get("pipelines"), field="gitlab_links.pipelines"),
        "backlog_urls": _str_list(gl.get("backlog_urls"), field="gitlab_links.backlog_urls"),
    }

    decisions = raw.get("decisions") or []
    if not isinstance(decisions, list) or len(decisions) > DECISIONS_MAX:
        raise KsError("invalid_request", "decisions")
    dec_out: list[dict[str, Any]] = []
    for i, d in enumerate(decisions):
        if not isinstance(d, dict):
            raise KsError("invalid_request", "decisions")
        dec_out.append(
            {
                "summary": _text(d.get("summary"), field=f"decisions[{i}].summary") or "",
                "evidence_refs": _str_list(
                    d.get("evidence_refs"), field=f"decisions[{i}].evidence_refs"
                ),
            }
        )

    return {
        "confirmed_state": _fact(raw.get("confirmed_state"), field="confirmed_state"),
        "deployed_pins": pin_out,
        "goal": _text(raw.get("goal"), field="goal"),
        "stage": _text(raw.get("stage"), field="stage"),
        "owner": _text(raw.get("owner"), field="owner"),
        "progress": _text(raw.get("progress"), field="progress"),
        "blocker": _text(raw.get("blocker"), field="blocker"),
        "next_action": _text(raw.get("next_action"), field="next_action"),
        "gitlab_links": gitlab_links,
        "decisions": dec_out,
        "handoff": _text(raw.get("handoff"), field="handoff", max_len=HANDOFF_MAX),
    }


def empty_context_body() -> dict[str, Any]:
    return normalize_context_body({})
