"""Read-only HTTP /v1 over the existing store. Not live until activation.

Bind 127.0.0.1 only. Reverse proxy + TLS is operator nginx (certbot dns_cloudflare).
SSH stdio remains for deploy/admin. This module does not promote, import, or open LAN ports.
"""

from __future__ import annotations

import os
import re
import uuid
from contextlib import asynccontextmanager
from time import perf_counter
from typing import Any, Optional

from fastapi import FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from psycopg import OperationalError
from psycopg.errors import QueryCanceled
from starlette.exceptions import HTTPException as StarletteHTTPException

from ks.chunk_id import decode_chunk_id, encode_chunk_id
from ks.errors import KsError
from ks.http_auth import (
    SCOPE_CONTEXT_READ,
    SCOPE_CONTEXT_WRITE,
    PrincipalStore,
    allow_environment,
    allow_namespace,
    bind_requested_namespace,
    require_scope,
)
from ks.http_errors import envelope, from_ks, request_id_of, validation_detail
from ks.http_limits import (
    BODY_MAX_BYTES,
    PLAN_BODY_MAX_BYTES,
    CHUNK_ID_MAX,
    CONNECT_TIMEOUT_S,
    CORPUS_ID_MAX,
    GET_MAX_LINES,
    HTTP_QUEUE,
    HTTP_WORKERS,
    PATH_MAX,
    Q_MAX,
    READY_TIMEOUT_S,
    SEARCH_LIMIT_MAX,
    SEARCH_TIMEOUT_S,
    STATEMENT_TIMEOUT_MS,
    SYMBOL_MAX,
    NAMESPACE_MAX,
)
from ks.http_observability import (
    METHODS,
    SearchObservation,
    elapsed_ms,
    emit,
    enabled,
    phase,
    verified_pin,
)
from ks.http_workers import BoundedExecutor
from ks.store import Store
from ks.version import payload as version_payload

BIND_LOCAL = frozenset({"127.0.0.1", "::1", "localhost"})


class SearchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    corpus_id: str = Field(min_length=1, max_length=CORPUS_ID_MAX)
    q: str = Field(default="", max_length=Q_MAX)
    mode: str = Field(default="fts", max_length=16)
    limit: int = Field(default=8, ge=1, le=SEARCH_LIMIT_MAX)
    symbol: str = Field(default="", max_length=SYMBOL_MAX)
    path: str = Field(default="", max_length=PATH_MAX)
    namespace: Optional[str] = Field(default=None, max_length=NAMESPACE_MAX)


class ContextPutBody(BaseModel):
    expected_revision: int = Field(ge=0)
    body: dict[str, Any] = Field(default_factory=dict)
    evidence: list[str] = Field(default_factory=list, max_length=32)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    return int(raw)


def _map_db(exc: BaseException) -> None:
    """Map DB failures to stable HTTP inventory status codes.

    Regression fix vs older baseline that re-raised connect errors into the
    generic ``internal`` 500 handler: unreachable/connect failures are
    ``not_ready`` 503; cancelled statements are ``timeout`` 504. Not a silent
    etalon change — matches ``error_status_map`` / OpenAPI (503 not_ready, 504
    SQL cancelled).
    """
    if isinstance(exc, QueryCanceled):
        raise KsError("timeout", "statement_timeout") from exc
    if isinstance(exc, (OperationalError, OSError, TimeoutError)):
        raise KsError("not_ready") from exc
    raise exc


@asynccontextmanager
async def _lifespan(app: FastAPI):
    try:
        yield
    finally:
        pool = getattr(app.state, "pool", None)
        if pool is not None:
            pool.shutdown()


def create_app(
    dsn: str,
    principals: PrincipalStore,
    *,
    workers: int | None = None,
    queued: int | None = None,
    search_timeout_s: float | None = None,
    statement_timeout_ms: int | None = None,
    connect_timeout_s: int | None = None,
    dashboard=None,
) -> FastAPI:
    observe = enabled()
    worker_n = workers if workers is not None else _env_int("KS_HTTP_WORKERS", HTTP_WORKERS)
    queue_n = queued if queued is not None else _env_int("KS_HTTP_QUEUE", HTTP_QUEUE)
    timeout_s = (
        search_timeout_s
        if search_timeout_s is not None
        else float(os.environ.get("KS_HTTP_TIMEOUT_S") or SEARCH_TIMEOUT_S)
    )
    stmt_ms = (
        statement_timeout_ms
        if statement_timeout_ms is not None
        else _env_int("KS_HTTP_STATEMENT_TIMEOUT_MS", STATEMENT_TIMEOUT_MS)
    )
    conn_s = (
        connect_timeout_s
        if connect_timeout_s is not None
        else _env_int("KS_HTTP_CONNECT_TIMEOUT_S", CONNECT_TIMEOUT_S)
    )
    store = Store(
        dsn,
        statement_timeout_ms=stmt_ms,
        connect_timeout_s=conn_s,
    )
    pool = BoundedExecutor(worker_n, queue_n)
    app = FastAPI(
        title="ks HTTP API",
        version="v1",
        description="Engineering context and pinned source retrieval.",
        lifespan=_lifespan,
    )
    app.state.store = store
    app.state.principals = principals
    app.state.pool = pool
    app.state.search_timeout_s = timeout_s

    async def dispatch(request: Request, call_next):  # type: ignore[no-untyped-def]
        if "x-ks-workspace" in request.headers or "workspace" in request.query_params:
            return envelope(request, "invalid_request", "use namespace")
        cl = request.headers.get("content-length")
        if cl:
            try:
                n = int(cl)
            except ValueError:
                return envelope(request, "invalid_request", "content-length")
            plan_import = request.method == "POST" and re.fullmatch(
                r"/v1/namespaces/[^/]+/plan/(?:preview|apply)", request.url.path
            )
            if n > (PLAN_BODY_MAX_BYTES if plan_import else BODY_MAX_BYTES):
                return envelope(request, "payload_too_large", "body")
        try:
            response = await call_next(request)
        except KsError as exc:
            response = from_ks(request, exc)
        except Exception:  # noqa: BLE001
            response = envelope(request, "internal")
        return response

    @app.middleware("http")
    async def request_id_mw(request: Request, call_next):  # type: ignore[no-untyped-def]
        rid = request.headers.get("x-request-id") or str(uuid.uuid4())
        request.state.request_id = rid
        started = perf_counter() if observe else 0.0
        response = await dispatch(request, call_next)
        response.headers["X-Request-Id"] = rid
        if observe:
            route = getattr(request.scope.get("route"), "path", None)
            emit(rid, "http", method=request.method if request.method in METHODS else "OTHER",
                 route=route, status=response.status_code, duration_ms=elapsed_ms(started),
                 error=getattr(request.state, "diagnostic_error", None),
                 reason=getattr(request.state, "diagnostic_reason", None),
                 **getattr(request.state, "diagnostic_search", {}))
        return response

    @app.exception_handler(KsError)
    async def ks_error(request: Request, exc: KsError) -> JSONResponse:
        return from_ks(request, exc)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError) -> JSONResponse:
        return envelope(request, "invalid_request", validation_detail(exc.errors()))

    @app.exception_handler(StarletteHTTPException)
    async def http_exc(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        if exc.status_code == 503:
            return envelope(request, "not_ready")
        if exc.status_code == 404:
            return envelope(request, "not_found")
        return envelope(request, "invalid_request", status=exc.status_code)

    @app.exception_handler(Exception)
    async def unexpected(request: Request, _exc: Exception) -> JSONResponse:
        return envelope(request, "internal")

    def _principal(authorization: Optional[str]):
        return principals.authenticate(authorization)

    async def _work(fn, observation: SearchObservation | None = None):  # type: ignore[no-untyped-def]
        def run() -> Any:
            try:
                return fn()
            except Exception as exc:  # noqa: BLE001
                _map_db(exc)

        if observation is not None:
            return await pool.submit(lambda: observation.run(run), timeout=timeout_s)
        return await pool.submit(run, timeout=timeout_s)

    @app.get("/healthz")
    async def healthz(request: Request) -> dict[str, Any]:
        return {
            "ok": True,
            "status": "live",
            "commit": version_payload().get("commit"),
            "request_id": request_id_of(request),
        }

    @app.get("/readyz")
    async def readyz(request: Request) -> dict[str, Any]:
        """Intended contract: DB ping failure → 503 ``not_ready`` (inventory + STATUS)."""

        def ping() -> None:
            try:
                with store.connect() as conn:
                    if not conn.execute("SELECT NOT pg_is_in_recovery() AS writer").fetchone()["writer"]:
                        raise KsError("not_ready")
            except Exception as exc:  # noqa: BLE001
                _map_db(exc)

        try:
            await pool.submit(ping, timeout=READY_TIMEOUT_S)
        except KsError as exc:
            # Pool timeout/busy and mapped DB errors all surface as not_ready for readiness.
            raise KsError("not_ready") from exc
        except Exception as exc:  # noqa: BLE001 — belt if anything bypasses _map_db
            raise KsError("not_ready") from exc
        return {"ok": True, "status": "ready", "request_id": request_id_of(request)}

    @app.get("/v1/namespaces/{namespace}/active")
    async def namespace_active(
        request: Request,
        namespace: str,
        authorization: Optional[str] = Header(default=None),
        x_ks_namespace: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        if len(namespace) > NAMESPACE_MAX:
            raise KsError("invalid_request", "namespace")
        princ = _principal(authorization)
        env = {"KS_NAMESPACE": x_ks_namespace} if x_ks_namespace else None
        bound = allow_namespace(
            princ, path_namespace=namespace, json_namespace=None, client_environ=env
        )

        def run() -> dict[str, Any]:
            return store.resolve_active_for_namespace(bound)

        out = await _work(run)
        out["namespace"] = bound
        out["request_id"] = request_id_of(request)
        return out

    @app.get("/v1/namespaces/{namespace}/corpora/{corpus_id}/sources")
    async def corpus_sources(
        request: Request, namespace: str, corpus_id: str,
        repository: Optional[str] = Query(default=None, min_length=1, max_length=PATH_MAX),
        authorization: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        bound = allow_namespace(_principal(authorization), path_namespace=namespace)
        if len(corpus_id) > CORPUS_ID_MAX:
            raise KsError("invalid_request", "corpus_id")
        out = await _work(lambda: store.source_inventory(corpus_id, bound, repository))
        out["request_id"] = request_id_of(request)
        return out

    @app.post("/v1/search")
    async def search(
        request: Request,
        body: SearchBody,
        authorization: Optional[str] = Header(default=None),
        x_ks_namespace: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        princ = _principal(authorization)
        if not body.corpus_id or body.corpus_id == "active":
            raise KsError("corpus_id_required")
        env = {"KS_NAMESPACE": x_ks_namespace} if x_ks_namespace else None
        bound = bind_requested_namespace(
            princ,
            requested=body.namespace,
            json_namespace=body.namespace,
            client_environ=env,
        )

        def run() -> dict[str, Any]:
            with phase("corpus_check"):
                store.require_corpus_in_namespace(body.corpus_id, bound)
            verified_pin(body.corpus_id)
            result = store.search(
                corpus_id=body.corpus_id,
                mode=body.mode,
                limit=body.limit,
                q=body.q,
                symbol=body.symbol,
                path=body.path,
            )
            for hit in result["hits"]:
                hit["chunk_id"] = encode_chunk_id(
                    repository=hit["repository"],
                    commit_sha=hit["commit_sha"],
                    path=hit["path"],
                    start_line=hit["start_line"],
                    end_line=hit["end_line"],
                )
            result["namespace"] = bound
            return result

        observation = None
        if observe:
            observation = SearchObservation(request_id_of(request), body.mode, body.q)
            request.state.diagnostic_search = observation.fields.copy()
        out = await _work(run, observation)
        out["request_id"] = request_id_of(request)
        return out

    @app.get("/v1/corpora/{corpus_id}/chunks/{chunk_id}")
    async def get_chunk(
        request: Request,
        corpus_id: str,
        chunk_id: str,
        namespace: Optional[str] = Query(default=None, max_length=NAMESPACE_MAX),
        authorization: Optional[str] = Header(default=None),
        x_ks_namespace: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        if not corpus_id or corpus_id == "active" or len(corpus_id) > CORPUS_ID_MAX:
            raise KsError("corpus_id_required" if corpus_id == "active" else "invalid_request")
        if not chunk_id or len(chunk_id) > CHUNK_ID_MAX:
            raise KsError("invalid_request", "chunk_id")
        princ = _principal(authorization)
        loc = decode_chunk_id(chunk_id)
        span = loc["end_line"] - loc["start_line"] + 1
        if span > GET_MAX_LINES:
            raise KsError("invalid_range", f"range exceeds {GET_MAX_LINES} lines")
        env = {"KS_NAMESPACE": x_ks_namespace} if x_ks_namespace else None
        bound = bind_requested_namespace(
            princ,
            requested=namespace,
            json_namespace=None,
            client_environ=env,
        )

        def run() -> dict[str, Any]:
            store.require_corpus_in_namespace(corpus_id, bound)
            try:
                out = store.get_fragment(
                    corpus_id=corpus_id,
                    repository=loc["repository"],
                    commit_sha=loc["commit_sha"],
                    path=loc["path"],
                    start_line=loc["start_line"],
                    end_line=loc["end_line"],
                )
            except KsError as exc:
                if exc.code in ("unsupported_blob", "source_not_in_manifest", "invalid_range"):
                    raise KsError("unknown_chunk", chunk_id) from exc
                raise
            out["chunk_id"] = chunk_id
            out["namespace"] = bound
            return out

        out = await _work(run)
        out["request_id"] = request_id_of(request)
        return out

    @app.get("/v1/namespaces/{namespace}/environments/{environment}/context")
    async def get_context(
        request: Request,
        namespace: str,
        environment: str,
        authorization: Optional[str] = Header(default=None),
        x_ks_namespace: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        if len(namespace) > NAMESPACE_MAX:
            raise KsError("invalid_request", "namespace")
        princ = _principal(authorization)
        require_scope(princ, SCOPE_CONTEXT_READ)
        env_name = allow_environment(princ, environment)
        env = {"KS_NAMESPACE": x_ks_namespace} if x_ks_namespace else None
        bound = allow_namespace(
            princ, path_namespace=namespace, json_namespace=None, client_environ=env
        )

        def run() -> dict[str, Any]:
            return store.get_operational_context(bound, env_name)

        out = await _work(run)
        out["request_id"] = request_id_of(request)
        return out

    @app.put("/v1/namespaces/{namespace}/environments/{environment}/context")
    async def put_context(
        request: Request,
        namespace: str,
        environment: str,
        body: ContextPutBody,
        authorization: Optional[str] = Header(default=None),
        x_ks_namespace: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        if len(namespace) > NAMESPACE_MAX:
            raise KsError("invalid_request", "namespace")
        princ = _principal(authorization)
        require_scope(princ, SCOPE_CONTEXT_WRITE)
        env_name = allow_environment(princ, environment)
        env = {"KS_NAMESPACE": x_ks_namespace} if x_ks_namespace else None
        bound = allow_namespace(
            princ, path_namespace=namespace, json_namespace=None, client_environ=env
        )

        def run() -> dict[str, Any]:
            return store.put_operational_context(
                bound,
                env_name,
                body=body.body,
                author=princ.principal_id,
                expected_revision=body.expected_revision,
                evidence=body.evidence,
            )

        out = await _work(run)
        out["request_id"] = request_id_of(request)
        return out

    @app.get("/v1/namespaces/{namespace}/environments/{environment}/context/revisions")
    async def list_context_revisions(
        request: Request,
        namespace: str,
        environment: str,
        limit: int = Query(default=20, ge=1, le=100),
        authorization: Optional[str] = Header(default=None),
        x_ks_namespace: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        if len(namespace) > NAMESPACE_MAX:
            raise KsError("invalid_request", "namespace")
        princ = _principal(authorization)
        require_scope(princ, SCOPE_CONTEXT_READ)
        env_name = allow_environment(princ, environment)
        env = {"KS_NAMESPACE": x_ks_namespace} if x_ks_namespace else None
        bound = allow_namespace(
            princ, path_namespace=namespace, json_namespace=None, client_environ=env
        )

        def run() -> dict[str, Any]:
            return store.list_operational_context_revisions(
                bound, env_name, limit=limit
            )

        out = await _work(run)
        out["request_id"] = request_id_of(request)
        return out

    from ks.tasks_http import task_router

    app.include_router(task_router(store, principals, _work))
    if dashboard is not None:
        from ks.dashboard import dashboard_router

        app.include_router(dashboard_router(store, dashboard, _work))
    return app


def assert_local_bind(bind: str) -> None:
    if bind not in BIND_LOCAL and os.environ.get("KS_HTTP_ALLOW_NONLOCAL") != "1":
        raise RuntimeError(f"refusing non-local bind {bind!r}")


def app_from_env() -> FastAPI:
    dsn = os.environ.get("KS_PG_DSN") or ""
    if not dsn:
        raise RuntimeError("KS_PG_DSN required")
    principals_path = os.environ.get("KS_HTTP_PRINCIPALS_FILE") or ""
    if not principals_path:
        raise RuntimeError("KS_HTTP_PRINCIPALS_FILE required (no anonymous API)")
    bind = os.environ.get("KS_HTTP_BIND", "127.0.0.1")
    assert_local_bind(bind)
    dashboard = None
    if dashboard_path := os.environ.get("KS_DASHBOARD_CONFIG_FILE"):
        from ks.dashboard import DashboardConfig

        dashboard = DashboardConfig.from_file(dashboard_path)
    return create_app(dsn, PrincipalStore.from_file(principals_path),
                      dashboard=dashboard)


def main() -> None:
    import uvicorn

    bind = os.environ.get("KS_HTTP_BIND", "127.0.0.1")
    port = int(os.environ.get("KS_HTTP_PORT", "8080"))
    assert_local_bind(bind)
    uvicorn.run(app_from_env(), host=bind, port=port,
                access_log=not (enabled() or os.environ.get("KS_DASHBOARD_CONFIG_FILE")))


if __name__ == "__main__":
    main()
