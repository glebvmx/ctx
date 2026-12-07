"""Read-only browser access to CTX tasks using GitLab OAuth."""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass, field
import hashlib
import hmac
from importlib.resources import files
import json
from pathlib import Path
import re
import secrets
import time
from urllib.parse import quote, urlencode, urlsplit

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
import httpx

from ks import dashboard_views as view
from ks.errors import KsError
from ks.plan_sync import PlanSync
from ks.tasks import STATES, TaskBoard


ISSUER = "https://git.example.org"


def https_origin(value: str) -> str:
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.path or url.query or url.fragment or re.search(r"[\\\s]", value)):
        raise ValueError("expected an HTTPS origin")
    return value


BASE = "/dashboard"
LOGIN_COOKIE = "__Secure-ctx-dashboard-login"
SESSION_COOKIE = "__Secure-ctx-dashboard"
LOGIN_AGE = 300
SESSION_AGE = 8 * 60 * 60
PAGE_SIZE = 30
ASSETS = {"style.css": "text/css", "clipboard.js": "text/javascript"}


@dataclass(frozen=True)
class DashboardConfig:
    origin: str
    client_id: str
    client_secret: str = field(repr=False)
    session_key: bytes = field(repr=False)
    access: dict[int, frozenset[str]]
    issuer: str = ISSUER

    @classmethod
    def from_file(cls, path: str) -> DashboardConfig:
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
            if set(raw) != {"origin", "client_id", "client_secret", "session_key", "access", "issuer"}:
                raise ValueError
            origin = https_origin(raw["origin"])
            issuer = https_origin(raw["issuer"])
            if any(not isinstance(raw[key], str) or not raw[key].strip()
                   for key in ("client_id", "client_secret")):
                raise ValueError
            if not re.fullmatch(r"[0-9a-fA-F]{64}", raw["session_key"]):
                raise ValueError
            access = {}
            for user, workspaces in raw["access"].items():
                if not re.fullmatch(r"[1-9][0-9]*", user) or not isinstance(workspaces, list):
                    raise ValueError
                allowed = frozenset(workspaces)
                if not allowed or any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", ws)
                                      for ws in allowed):
                    raise ValueError
                access[int(user)] = allowed
            return cls(origin, raw["client_id"], raw["client_secret"],
                       bytes.fromhex(raw["session_key"]), access, issuer)
        except (OSError, ValueError, TypeError, AttributeError):
            raise RuntimeError("invalid CTX dashboard configuration") from None


def encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def seal(config: DashboardConfig, purpose: str, ttl: int, **claims) -> str:
    payload = encode(json.dumps({"origin": config.origin, "purpose": purpose,
                                 "expires": int(time.time()) + ttl, **claims}).encode())
    return payload + "." + encode(hmac.digest(config.session_key, payload.encode(), "sha256"))


def unseal(config: DashboardConfig, purpose: str, cookie: str) -> dict:
    try:
        if len(cookie) > 3800:
            return {}
        payload, signature = cookie.split(".", 1)
        expected = encode(hmac.digest(config.session_key, payload.encode(), "sha256"))
        if not hmac.compare_digest(expected, signature):
            return {}
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if claims["origin"] == config.origin and claims["purpose"] == purpose and claims["expires"] > time.time():
            return claims
    except (ValueError, KeyError, TypeError, binascii.Error):
        pass
    return {}


def next_page(path: str) -> str:
    if not path.startswith(BASE) or len(path) > 1000 or re.search(r"[\\\x00-\x20]", path):
        return BASE
    parsed = urlsplit(path)
    if (not parsed.scheme and not parsed.netloc and not parsed.fragment
            and (parsed.path == BASE or parsed.path.startswith(BASE + "/projects/"))):
        return path
    return BASE


def secure(response: Response) -> Response:
    response.headers.update({
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": (
            "default-src 'none'; style-src 'self'; script-src 'self'; form-action 'self'; "
            "base-uri 'none'; frame-ancestors 'none'"
        ),
    })
    return response


def page(content: str, status: int = 200) -> Response:
    return secure(HTMLResponse(content, status_code=status))


def redirect(dest: str) -> Response:
    return secure(RedirectResponse(dest, status_code=303))


def cookie(response: Response, name: str, content: str, age: int) -> None:
    response.set_cookie(name, content, max_age=age, path=BASE, secure=True, httponly=True, samesite="lax")


async def gitlab_identity(config: DashboardConfig, code: str, verifier: str) -> int | None:
    try:
        async with httpx.AsyncClient(follow_redirects=False, timeout=5, trust_env=False) as client:
            auth = await client.post(config.issuer + "/oauth/token", data={
                "client_id": config.client_id,
                "client_secret": config.client_secret,
                "redirect_uri": config.origin + BASE + "/auth/callback",
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
            })
            if auth.status_code != 200:
                return None
            token = auth.json()["access_token"]
            identity = await client.get(config.issuer + "/api/v4/user", headers={"Authorization": f"Bearer {token}"})
            if identity.status_code == 200:
                account = identity.json()
                user = account["id"]
                if type(user) is int and account.get("state") == "active":
                    return user
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        pass
    return None


def dashboard_router(store, config: DashboardConfig, work) -> APIRouter:
    router = APIRouter(prefix=BASE, include_in_schema=False)
    board, plans = TaskBoard(store), PlanSync(store)

    def authorized(request: Request) -> list[str]:
        claims = unseal(config, "session", request.cookies.get(SESSION_COOKIE, ""))
        allowed = config.access.get(claims.get("user"), frozenset())
        return sorted(allowed)

    def denied(request: Request, ws: str | None = None) -> Response | None:
        allowed = authorized(request)
        if not allowed:
            path = next_page(request.url.path + ("?" + request.url.query if request.url.query else ""))
            return redirect(BASE + "/auth/login?" + urlencode({"next": path}))
        if ws is not None and ws not in allowed:
            return page(view.notice("Нет доступа к проекту"), 403)
        return None

    async def read(fn):
        try:
            return await work(fn)
        except KsError as exc:
            if exc.code == "not_found":
                return page(view.notice("Страница не найдена"), 404)
            return page(view.notice("Не удалось загрузить данные CTX"), 503)

    @router.get("/assets/{name}")
    async def asset(name: str):
        if name not in ASSETS:
            return Response(status_code=404)
        content = files("ks").joinpath("dashboard_assets", name).read_bytes()
        return secure(Response(content, media_type=ASSETS[name]))

    @router.get("/auth/login")
    async def login(next: str = ""):
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        challenge = encode(hashlib.sha256(verifier.encode()).digest())
        url = config.issuer + "/oauth/authorize?" + urlencode({
            "client_id": config.client_id, "redirect_uri": config.origin + BASE + "/auth/callback",
            "response_type": "code", "scope": "read_user", "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256",
        })
        response = redirect(url)
        cookie(response, LOGIN_COOKIE, seal(config, "login", LOGIN_AGE, state=state, verifier=verifier,
                                            dest=next_page(next)), LOGIN_AGE)
        return response

    @router.get("/auth/callback")
    async def callback(request: Request):
        claims = unseal(config, "login", request.cookies.get(LOGIN_COOKIE, ""))
        state, code = request.query_params.get("state", ""), request.query_params.get("code", "")
        if (request.url.hostname != urlsplit(config.origin).hostname or not claims
                or not 1 <= len(code) <= 2048 or not state.isascii()
                or not hmac.compare_digest(state, claims["state"])):
            response = page(view.notice("Ссылка для входа недействительна", login=True), 400)
        else:
            user = await gitlab_identity(config, code, claims["verifier"])
            if user is None:
                response = page(view.notice("GitLab не подтвердил вход", login=True), 401)
            elif not config.access.get(user):
                response = page(view.notice("Этому аккаунту не выдан доступ к CTX"), 403)
            else:
                response = redirect(claims["dest"])
                cookie(response, SESSION_COOKIE, seal(config, "session", SESSION_AGE, user=user), SESSION_AGE)
        cookie(response, LOGIN_COOKIE, "", 0)
        return response

    @router.post("/auth/logout")
    async def logout(request: Request):
        if request.headers.get("origin") != config.origin:
            return page(view.notice("Запрос выхода отклонён"), 403)
        response = page(view.notice("Вы вышли из CTX", login=True))
        cookie(response, SESSION_COOKIE, "", 0)
        cookie(response, LOGIN_COOKIE, "", 0)
        return response

    @router.get("")
    async def overview(request: Request):
        if not (allowed := authorized(request)):
            return page(view.notice("Задачи CTX", login=True))
        counts = await read(lambda: board.counts(allowed))
        return counts if isinstance(counts, Response) else page(view.overview(allowed, counts))

    @router.get("/projects/{ws}")
    async def project(request: Request, ws: str, q: str = Query(default="", max_length=160),
                      status: str = Query(default="", max_length=20), milestone: str = Query(default="", max_length=100),
                      offset: int = Query(default=0, ge=0, le=999960)):
        if refusal := denied(request, ws):
            return refusal
        if status and status not in STATES:
            return page(view.notice("Неизвестный статус задачи"), 400)
        q = q.strip()
        rows = await read(lambda: (
            board.roadmap(ws)["milestones"],
            board.list(ws, status=status or None, limit=PAGE_SIZE + 1, offset=offset,
                       query=q, milestone_id=milestone or None)["tasks"],
        ))
        if isinstance(rows, Response):
            return rows
        milestones, tasks = rows
        return page(view.project(ws, milestones, tasks[:PAGE_SIZE], q, status, milestone,
                                 offset, PAGE_SIZE, len(tasks) > PAGE_SIZE))

    @router.get("/projects/{ws}/tasks/{task_id}")
    async def task(request: Request, ws: str, task_id: str):
        if refusal := denied(request, ws):
            return refusal
        data = await read(lambda: (board.get(ws, task_id, history=True), plans.provenance(ws)["source"]))
        if isinstance(data, Response):
            return data
        entry, source = data
        return page(view.task(ws, entry["task"], entry["events"], source, config.issuer))

    return router
