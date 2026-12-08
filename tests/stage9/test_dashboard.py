from hashlib import sha256
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi.testclient import TestClient
import httpx
import pytest

from ks import dashboard
from ks.http_app import create_app
from ks.http_auth import PrincipalStore
from ks.plan_sync import PlanSync
from ks.store import Store
from ks.tasks import TaskBoard


ORIGIN = "https://ctx.example.org"
TASK = "/dashboard/projects/example/tasks/task-D-212"
PLAN = "ctx task --namespace example get task-D-212"
CONFIG = dashboard.DashboardConfig(ORIGIN, "fixture-client", "fixture-secret", b"k" * 32,
                                   {41: frozenset({"example"})})


@pytest.fixture
def dashboard_data(isolated_dsn):
    store = Store(isolated_dsn)
    store.migrate_namespaces(additional_namespaces=("sample", "extra", "ctx"))
    board = TaskBoard(store)
    plans = PlanSync(store)
    board.migrate()
    plans.migrate()
    source = {"project": "sample-org/retry-guide", "path": "docs/planning/project.yaml"}
    milestone = {"id": "M", "title": "Надёжность", "goal": "Проверить панель", "position": 1}
    tasks = [
        {"id": f"D-{i:03}", "title": "Выключить старый шлюз <script>" if i == 212 else f"Задача {i:03}",
         "description": "Файл и журнал", "acceptance": ["Сверить результат"], "priority": 4 if i == 212 else 0,
         "milestone": "M", "depends_on": [], "repositories": [source["project"]]}
        for i in range(213)
    ]
    plans.apply("example", {"schema_version": 1, "namespace": "example", "source": source,
                           "milestones": [milestone], "tasks": tasks},
                expected_revision=0, source_commit="a" * 40, actor="fixture")
    with store.connect() as conn:
        conn.execute("INSERT INTO namespaces(namespace_id) VALUES ('ctx') ON CONFLICT DO NOTHING")
    board.create("ctx", {"title": "Чужая задача"}, actor="fixture")
    return isolated_dsn


def with_session(client, user=41, ttl=3600):
    cookie = dashboard.seal(CONFIG, "session", ttl, user=user)
    client.cookies.set(dashboard.SESSION_COOKIE, cookie, domain="ctx.example.org", path="/dashboard")


def test_dashboard_search_history_and_supervisor_copy(dashboard_data):
    with TestClient(create_app(dashboard_data, PrincipalStore({}), dashboard=CONFIG), base_url=ORIGIN) as client:
        assert "Войти через GitLab" in client.get("/dashboard").text
        assert client.get(TASK, follow_redirects=False).status_code == 303
        with_session(client)
        overview = client.get("/dashboard")
        assert overview.status_code == 200 and "/dashboard/projects/example" in overview.text
        assert overview.headers["referrer-policy"] == "same-origin"
        assert '/dashboard/projects/ctx"' not in overview.text
        first = client.get("/dashboard/projects/example")
        assert "Далее" in first.text and "старый шлюз" not in first.text
        assert first.headers["referrer-policy"] == "same-origin"
        search = client.get("/dashboard/projects/example", params={
            "q": "СТАРЫЙ ШЛЮЗ", "status": "backlog", "milestone": "milestone-M",
        })
        assert "старый шлюз" in search.text and TASK in search.text and "Далее" not in search.text
        assert "По заданным условиям задач нет" in client.get(
            "/dashboard/projects/example", params={"q": "старый шлюз", "status": "ready"}
        ).text
        details = client.get(TASK)
        assert details.status_code == 200 and "&lt;script&gt;" in details.text
        assert f'data-copy="{PLAN}"' in details.text and "История" in details.text
        assert "Сверить результат" in details.text and "git.example.org" in details.text
        assert details.headers["cache-control"] == "no-store"
        assert details.headers["referrer-policy"] == "same-origin"
        assert "frame-ancestors 'none'" in details.headers["content-security-policy"]
        assert client.get("/dashboard/projects/ctx").status_code == 403
        assert client.get("/dashboard/projects/ctx/tasks/task-any").status_code == 403
        assert client.get("/dashboard/projects/example/tasks/missing").status_code == 404
        assert client.get("/v1/namespaces/example/tasks").status_code == 401
        assert client.patch(TASK, json={"status": "done"}).status_code == 405


def test_gitlab_callback_grants_session_and_logout(monkeypatch):
    requests = []
    real_async_client = httpx.AsyncClient

    def fake_gitlab(req):
        requests.append(req)
        if req.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "temporary-oauth-token"})
        assert req.headers["authorization"] == "Bearer temporary-oauth-token"
        return httpx.Response(200, json={"id": 41, "state": "active"})

    monkeypatch.setattr(dashboard.httpx, "AsyncClient",
                        lambda **kwargs: real_async_client(transport=httpx.MockTransport(fake_gitlab), **kwargs))
    app = create_app("postgresql://invalid/db", PrincipalStore({}), dashboard=CONFIG)
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
        login = client.get("/dashboard/auth/login", params={"next": TASK})
        assert login.status_code == 303
        target = urlsplit(login.headers["location"])
        fields = parse_qs(target.query)
        assert target.hostname == "git.example.org" and fields["scope"] == ["read_user"]
        assert fields["code_challenge_method"] == ["S256"]
        result = client.get("/dashboard/auth/callback", params={"state": fields["state"][0], "code": "test-code"})
        assert result.status_code == 303 and result.headers["location"] == TASK
        assert result.headers["referrer-policy"] == "no-referrer"
        body = parse_qs(requests[0].content.decode())
        assert fields["code_challenge"] == [dashboard.encode(sha256(body["code_verifier"][0].encode()).digest())]
        assert body["redirect_uri"] == [ORIGIN + "/dashboard/auth/callback"]
        header = next(cookie for cookie in result.headers.get_list("set-cookie")
                      if cookie.startswith(dashboard.SESSION_COOKIE + "="))
        assert all(flag in header for flag in ("HttpOnly", "Secure", "SameSite=lax", "Max-Age=28800"))
        assert "temporary-oauth-token" not in header and "test-code" not in result.text
        assert client.post("/dashboard/auth/logout", headers={"Origin": dashboard.ISSUER}).status_code == 403
        assert client.post("/dashboard/auth/logout", headers={"Origin": ORIGIN}).status_code == 200
        assert not client.cookies.get(dashboard.SESSION_COOKIE)

        login = client.get("/dashboard/auth/login", params={"next": "//example.com"})
        fields = parse_qs(urlsplit(login.headers["location"]).query)
        denied = client.get("/dashboard/auth/callback?" + urlencode({"state": "wrong", "code": "test-code"}))
        assert denied.status_code == 400 and len(requests) == 2
        login = client.get("/dashboard/auth/login", params={"next": "//example.com"})
        fields = parse_qs(urlsplit(login.headers["location"]).query)
        result = client.get("/dashboard/auth/callback", params={"state": fields["state"][0], "code": "test-code"})
        assert result.headers["location"] == "/dashboard"


def test_expiry_unlisted_account_and_default_disabled(monkeypatch):
    async def unknown(*args):
        return 99

    monkeypatch.setattr(dashboard, "gitlab_identity", unknown)
    app = create_app("postgresql://invalid/db", PrincipalStore({}), dashboard=CONFIG)
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
        with_session(client, ttl=-1)
        assert client.get(TASK).status_code == 303
        with_session(client, user=99)
        assert client.get(TASK).status_code == 303
        login = client.get("/dashboard/auth/login")
        state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]
        assert client.get("/dashboard/auth/callback", params={"state": state, "code": "test-code"}).status_code == 403
    with TestClient(create_app("postgresql://invalid/db", PrincipalStore({}))) as client:
        assert client.get("/dashboard").status_code == 404


@pytest.mark.parametrize("proxy", [None, "http://proxy.example.org:3128"])
def test_github_callback_is_one_use_and_keeps_provider_access_separate(monkeypatch, proxy):
    from dataclasses import replace

    credentials = {"client_id": "example-client", "client_secret": "example-secret"}
    if proxy:
        credentials["proxy"] = proxy
    config = replace(CONFIG, github=dashboard.GitHubConfig.from_access({"43": ["example"]}, credentials))
    real_client = httpx.AsyncClient
    requests = []
    user = 43

    def provider(request):
        requests.append(request)
        if request.url.host == "github.com":
            assert request.url.path == "/login/oauth/access_token"
            fields = parse_qs(request.content.decode())
            assert fields["redirect_uri"] == [ORIGIN + "/dashboard/auth/github/callback"]
            assert fields["code_verifier"]
            return httpx.Response(200, json={"access_token": "fixture-access"})
        assert request.url.host == "api.github.com"
        assert request.url.path == "/user"
        assert request.headers["authorization"] == "Bearer fixture-access"
        return httpx.Response(200, json={"id": user, "login": "same-login", "email": "same@example.org"})

    def mock_client(**kwargs):
        assert kwargs.pop("proxy") == proxy
        assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
        return real_client(transport=httpx.MockTransport(provider), **kwargs)

    monkeypatch.setattr(dashboard.httpx, "AsyncClient", mock_client)
    app = create_app("postgresql://invalid/db", PrincipalStore({}), dashboard=config)
    login, callback = "/dashboard/auth/github/login", "/dashboard/auth/github/callback"
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
        assert "Sign in with GitHub" in client.get("/dashboard").text

        def start():
            target = urlsplit(client.get(login).headers["location"])
            assert target.hostname == "github.com"
            fields = parse_qs(target.query, keep_blank_values=True)
            assert fields["scope"] == [""] and fields["code_challenge_method"] == ["S256"]
            return fields["state"][0], client.cookies.get(dashboard.LOGIN_COOKIE)

        state, _ = start()
        assert client.get(callback, params={"state": "wrong", "code": "unused"}).status_code == 400
        state, _ = start()
        assert client.get(callback, params={"state": state, "error": "access_denied"}).status_code == 400
        assert not requests
        state, original_cookie = start()
        assert client.get(callback, params={"state": state, "code": "example"}).status_code == 303
        assert client.get("/dashboard/projects/ctx").status_code == 403
        claims = dashboard.unseal(config, "session", client.cookies.get(dashboard.SESSION_COOKIE))
        assert claims["provider"] == "github" and claims["user"] == 43
        client.cookies.set(dashboard.LOGIN_COOKIE, original_cookie, domain=urlsplit(ORIGIN).hostname,
                           path="/dashboard")
        assert client.get(callback, params={"state": state, "code": "example"}).status_code == 400
        assert len(requests) == 2
        assert client.post("/dashboard/auth/logout", headers={"Origin": ORIGIN}).status_code == 200
        assert not client.cookies.get(dashboard.SESSION_COOKIE)
        user = 41  # Same ID as the GitLab grant, with no GitHub grant.
        state, _ = start()
        assert client.get(callback, params={"state": state, "code": "example"}).status_code == 403
        assert not client.cookies.get(dashboard.SESSION_COOKIE)
