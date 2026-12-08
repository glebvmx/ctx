"""Safe HTTP error envelope. Never put exception types or tracebacks in the body."""

from __future__ import annotations

import uuid
from typing import Any, Optional

from fastapi.responses import JSONResponse
from starlette.requests import Request

from ks.errors import KsError

STATUS = {
    "unauthenticated": 401,
    "unbound_namespace": 401,
    "namespace_forbidden": 403,
    "namespace_mismatch": 403,
    "corpus_not_in_namespace": 403,
    "scope_forbidden": 403,
    "environment_forbidden": 403,
    "context_conflict": 409,
    "task_conflict": 409,
    "plan_conflict": 409,
    "plan_managed": 409,
    "task_owner_forbidden": 403,
    "unknown_corpus": 404,
    "unknown_chunk": 404,
    "no_active": 404,
    "not_found": 404,
    "corpus_id_required": 400,
    "invalid_request": 400,
    "invalid_range": 400,
    "unsupported_blob": 400,
    "source_not_in_manifest": 400,
    "payload_too_large": 413,
    "timeout": 504,
    "busy": 503,
    "not_ready": 503,
    "internal": 500,
}


def request_id_of(request: Request) -> str:
    rid = getattr(request.state, "request_id", "") or ""
    if rid:
        return rid
    rid = request.headers.get("x-request-id") or str(uuid.uuid4())
    request.state.request_id = rid
    return rid


def envelope(
    request: Request,
    code: str,
    detail: str = "",
    *,
    status: Optional[int] = None,
) -> JSONResponse:
    rid = request_id_of(request)
    request.state.diagnostic_error = code if code in STATUS else "internal"
    if code == "timeout":
        request.state.diagnostic_reason = "statement_timeout" if detail == "statement_timeout" else "http_timeout"
    elif code == "invalid_request" and detail == "q has no searchable tokens":
        request.state.diagnostic_reason = "no_searchable_tokens"
    err: dict[str, Any] = {"code": code}
    if detail:
        err["detail"] = detail
    return JSONResponse(
        status_code=status if status is not None else STATUS.get(code, 500),
        content={"ok": False, "error": err, "request_id": rid},
        headers={"X-Request-Id": rid},
    )


def from_ks(request: Request, exc: KsError) -> JSONResponse:
    return envelope(request, exc.code, exc.detail)


def validation_detail(errors: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for err in errors[:6]:
        loc_bits = [str(x) for x in err.get("loc", ()) if x not in ("body", "query", "path")]
        loc = ".".join(loc_bits) or "request"
        typ = str(err.get("type") or "")
        if "too_long" in typ:
            parts.append(f"{loc} too long")
        elif typ == "missing":
            parts.append(f"{loc} missing")
        elif "type" in typ or "int" in typ or "enum" in typ:
            parts.append(f"{loc} invalid")
        else:
            parts.append(loc)
    text = ", ".join(parts) or "invalid request"
    return text[:200]
