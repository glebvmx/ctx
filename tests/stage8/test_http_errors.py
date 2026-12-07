from __future__ import annotations

import time

from fastapi.testclient import TestClient

from ks.chunk_id import encode_chunk_id
from ks.http_app import create_app
from ks.http_auth import PrincipalStore
from ks.http_limits import BODY_MAX_BYTES, GET_MAX_LINES, PLAN_BODY_MAX_BYTES, Q_MAX
from ks.store import Store

from tests.stage8.test_http_acl import _client, _corpus


def _envelope(resp) -> None:
    body = resp.json()
    assert body["ok"] is False
    assert "code" in body["error"]
    assert body["request_id"]
    assert body["request_id"] == resp.headers.get("x-request-id")
    dumped = str(body)
    assert "Traceback" not in dumped
    assert "RuntimeError" not in dumped


def test_validation_and_limits_use_envelope(isolated_dsn: str, tmp_path) -> None:
    store = Store(isolated_dsn)
    store.migrate_workspaces(additional_workspaces=("sample", "extra", "ctx"))
    a = _corpus(isolated_dsn, tmp_path / "lim", "lim", workspace_id="example")
    store.set_gates(a["corpus_id"], passed=True)
    store.promote(a["corpus_id"])
    auth = {"Authorization": "Bearer tok-kvm"}
    with _client(isolated_dsn) as client:
        too_long = client.post(
            "/v1/search",
            headers=auth,
            json={
                "corpus_id": a["corpus_id"],
                "q": "x" * (Q_MAX + 1),
                "mode": "fts",
                "limit": 8,
            },
        )
        assert too_long.status_code == 400
        _envelope(too_long)
        assert too_long.json()["error"]["code"] == "invalid_request"

        missing = client.post("/v1/search", headers=auth, json={})
        assert missing.status_code == 400
        _envelope(missing)

        huge = encode_chunk_id(
            repository=a["repository"],
            commit_sha=a["sha"],
            path="docs/a.txt",
            start_line=1,
            end_line=GET_MAX_LINES + 1,
        )
        wide = client.get(
            f"/v1/corpora/{a['corpus_id']}/chunks/{huge}",
            headers=auth,
        )
        assert wide.status_code == 400
        _envelope(wide)
        assert wide.json()["error"]["code"] == "invalid_range"


def test_unexpected_error_is_internal(isolated_dsn: str, tmp_path) -> None:
    store = Store(isolated_dsn)
    store.migrate_workspaces(additional_workspaces=("sample", "extra", "ctx"))
    a = _corpus(isolated_dsn, tmp_path / "boom", "boom", workspace_id="example")
    store.set_gates(a["corpus_id"], passed=True)
    store.promote(a["corpus_id"])
    principals = PrincipalStore.from_plain(
        {"tok-kvm": {"id": "ops-kvm", "workspaces": ["example"]}}
    )
    app = create_app(isolated_dsn, principals)

    def boom(_workspace: str) -> dict:
        raise RuntimeError("secret internals")

    app.state.store.resolve_active_for_workspace = boom  # type: ignore[method-assign]
    with TestClient(app) as client:
        resp = client.get(
            "/v1/workspaces/example/active",
            headers={"Authorization": "Bearer tok-kvm"},
        )
    assert resp.status_code == 500
    _envelope(resp)
    assert resp.json()["error"]["code"] == "internal"
    assert "secret" not in str(resp.json()).lower()


def test_active_timeout_has_request_id(isolated_dsn: str, tmp_path) -> None:
    store = Store(isolated_dsn)
    store.migrate_workspaces(additional_workspaces=("sample", "extra", "ctx"))
    a = _corpus(isolated_dsn, tmp_path / "t", "t", workspace_id="example")
    store.set_gates(a["corpus_id"], passed=True)
    store.promote(a["corpus_id"])
    principals = PrincipalStore.from_plain(
        {"tok-kvm": {"id": "ops-kvm", "workspaces": ["example"]}}
    )
    app = create_app(
        isolated_dsn,
        principals,
        workers=1,
        queued=0,
        search_timeout_s=0.05,
        statement_timeout_ms=5000,
    )

    def slow(_workspace: str) -> dict:
        time.sleep(0.4)
        return {"ok": True, "corpus_id": a["corpus_id"]}

    app.state.store.resolve_active_for_workspace = slow  # type: ignore[method-assign]
    with TestClient(app) as client:
        resp = client.get(
            "/v1/workspaces/example/active",
            headers={"Authorization": "Bearer tok-kvm"},
        )
        assert resp.status_code == 504
        _envelope(resp)
        assert resp.json()["error"]["code"] == "timeout"
        deadline = time.time() + 2
        while app.state.pool.in_flight and time.time() < deadline:
            time.sleep(0.05)
        assert app.state.pool.in_flight == 0


def test_only_workspace_plan_imports_accept_large_posts() -> None:
    principals = PrincipalStore.from_plain({"test-token": {"id": "test", "workspaces": ["sample"]}})
    headers = {"Content-Type": "application/json"}
    # Valid JSON with missing fields reaches validation without accessing the DB.
    at_limit = b" " * (PLAN_BODY_MAX_BYTES - 2) + b"{}"
    over_default = b" " * (BODY_MAX_BYTES - 1) + b"{}"
    with TestClient(create_app("dbname=unused", principals)) as client:
        for route in ("preview", "apply"):
            url = "/v1/workspaces/sample/plan/" + route
            assert client.post(url, content=at_limit, headers=headers).status_code == 400
            assert client.post(url, content=at_limit + b" ", headers=headers).status_code == 413
            assert client.request("GET", url, content=over_default).status_code == 413
            assert client.post(url + "/extra", content=over_default).status_code == 413
        assert client.post("/v1/search", content=over_default).status_code == 413
