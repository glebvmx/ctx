from __future__ import annotations

import os
import subprocess
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from fastapi.testclient import TestClient

from ks.chunk_id import encode_chunk_id
from ks.http_app import create_app
from ks.http_auth import PrincipalStore
from ks.import_corpus import Source, import_sources
from ks.store import Store


def _git_repo(tmp: Path, files: dict[str, bytes]) -> str:
    tmp.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["GIT_AUTHOR_DATE"] = "2026-10-28T00:00:00+00:00"
    env["GIT_COMMITTER_DATE"] = "2026-10-28T00:00:00+00:00"
    subprocess.run(["git", "init"], cwd=tmp, check=True, capture_output=True)
    for rel, data in files.items():
        p = tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    subprocess.run(["git", "add", "-A"], cwd=tmp, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "t"],
        cwd=tmp,
        check=True,
        capture_output=True,
        env=env,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=tmp,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _corpus(dsn: str, tmp: Path, name: str, namespace_id: str | None = None) -> dict:
    sha = _git_repo(tmp, {"docs/a.txt": f"{name}\nalpha_token_{name}\n".encode()})
    repo = "rnd/test-" + uuid.uuid4().hex
    rep = import_sources(
        dsn,
        [Source(repository=repo, commit_sha=sha, root=str(tmp), kind="research_doc")],
        notes="stage8-" + name + "-" + uuid.uuid4().hex,
        namespace_id=namespace_id,
    )
    return {"corpus_id": rep["corpus_id"], "repository": repo, "sha": sha, "name": name}


@contextmanager
def _client(dsn: str, **kwargs) -> Iterator[TestClient]:
    principals = PrincipalStore.from_plain(
        {
            "tok-kvm": {"id": "ops-kvm", "namespaces": ["example"]},
            "tok-sr": {"id": "ops-sr", "namespaces": ["sample"]},
            "tok-both": {"id": "ops-both", "namespaces": ["example", "sample"]},
        }
    )
    with TestClient(create_app(dsn, principals, **kwargs)) as client:
        yield client


def test_healthz_has_no_auth(isolated_dsn: str) -> None:
    with _client(isolated_dsn) as c:
        live = c.get("/healthz")
        assert live.status_code == 200
        assert live.json()["request_id"]
        ready = c.get("/readyz")
        assert ready.status_code == 200
        assert ready.json()["request_id"] == ready.headers.get("x-request-id")


def test_removed_selector_cannot_fall_back_to_principal_default(isolated_dsn: str) -> None:
    with _client(isolated_dsn) as client:
        auth = {"Authorization": "Bearer tok-kvm"}
        assert client.get("/v1/workspaces/example/active", headers=auth).status_code == 404
        assert client.post("/v1/search", headers=auth, json={
            "corpus_id": "example", "workspace": "other",
        }).status_code == 400
        assert client.post("/v1/search", headers={**auth, "X-KS-Workspace": "other"}, json={
            "corpus_id": "example",
        }).status_code == 400


def test_http_acl_and_pin(isolated_dsn: str, tmp_path: Path) -> None:
    store = Store(isolated_dsn)
    store.init()
    store.migrate_namespaces(additional_namespaces=("sample", "extra", "ctx"))
    a = _corpus(isolated_dsn, tmp_path / "a", "one", namespace_id="example")
    b = _corpus(isolated_dsn, tmp_path / "b", "two", namespace_id="example")
    store.set_gates(a["corpus_id"], passed=True)
    store.promote(a["corpus_id"])
    with _client(isolated_dsn) as client:
        auth = {"Authorization": "Bearer tok-kvm"}
        active = client.get("/v1/namespaces/example/active", headers=auth)
        assert active.status_code == 200
        assert active.json()["corpus_id"] == a["corpus_id"]
        rid = active.headers.get("x-request-id")
        assert rid
        assert active.json()["request_id"] == rid
        pinned = a["corpus_id"]
        route = f"/v1/namespaces/example/corpora/{pinned}/sources"
        inventory = client.get(route, headers=auth).json()
        assert inventory["sources"] == [{"repository": a["repository"], "commit_sha": a["sha"],
                                         "kind": "research_doc", "indexed_files": 1}]
        assert inventory["search_modes"] == {"path": True, "fts": True, "symbol": False}
        absent = client.get(route, params={"repository": "rnd/absent"}, headers=auth)
        assert absent.json()["error"]["code"] == "source_not_in_manifest"
        assert client.get(route, headers={"Authorization": "Bearer tok-sr"}).status_code == 403
        foreign = route.replace("/example/", "/sample/")
        assert client.get(foreign, headers={"Authorization": "Bearer tok-sr"}).status_code == 403
        assert client.get(route).status_code == 401
        found = client.post(
            "/v1/search",
            headers=auth,
            json={"corpus_id": pinned, "q": "alpha_token_one", "mode": "fts", "limit": 8},
        )
        assert found.status_code == 200, found.text
        hits = found.json()["hits"]
        assert hits
        assert hits[0]["corpus_id"] == pinned
        assert found.json()["request_id"] == found.headers.get("x-request-id")
        chunk_id = hits[0]["chunk_id"]
        got = client.get(
            f"/v1/corpora/{pinned}/chunks/{chunk_id}",
            headers=auth,
        )
        assert got.status_code == 200
        assert "alpha_token_one" in got.json()["body"]
        assert got.json()["citation"] == hits[0]["citation"]

        stdio = store.search(
            corpus_id=pinned, mode="fts", limit=8, q="alpha_token_one"
        )
        assert stdio["hits"][0]["citation"] == hits[0]["citation"]
        assert stdio["hits"][0]["content_hash"] == hits[0]["content_hash"]

        store.set_gates(b["corpus_id"], passed=True)
        store.promote(b["corpus_id"])
        after = client.get("/v1/namespaces/example/active", headers=auth)
        assert after.json()["corpus_id"] == b["corpus_id"]
        still = client.post(
            "/v1/search",
            headers=auth,
            json={"corpus_id": pinned, "q": "alpha_token_one", "mode": "fts", "limit": 8},
        )
        assert still.status_code == 200
        assert still.json()["corpus_id"] == pinned
        assert still.json()["hits"][0]["corpus_id"] == pinned

        foreign = client.post(
            "/v1/search",
            headers={"Authorization": "Bearer tok-sr"},
            json={"corpus_id": pinned, "q": "alpha_token_one", "mode": "fts", "limit": 8},
        )
        assert foreign.status_code == 403
        assert foreign.json()["error"]["code"] == "corpus_not_in_namespace"
        assert foreign.json()["request_id"]

        foreign_chunk = client.get(
            f"/v1/corpora/{pinned}/chunks/{chunk_id}",
            headers={"Authorization": "Bearer tok-sr"},
        )
        assert foreign_chunk.status_code == 403

        header_switch = client.post(
            "/v1/search",
            headers={"Authorization": "Bearer tok-kvm", "X-KS-Namespace": "sample"},
            json={"corpus_id": pinned, "q": "alpha_token_one", "mode": "fts", "limit": 8},
        )
        assert header_switch.status_code == 200
        assert header_switch.json()["namespace"] == "example"

        body_switch = client.post(
            "/v1/search",
            headers=auth,
            json={
                "corpus_id": pinned,
                "q": "alpha_token_one",
                "mode": "fts",
                "limit": 8,
                "namespace": "sample",
            },
        )
        assert body_switch.status_code == 403

        other_ws = client.get("/v1/namespaces/sample/active", headers=auth)
        assert other_ws.status_code == 403

        no_auth = client.post(
            "/v1/search",
            json={"corpus_id": pinned, "q": "alpha_token_one", "mode": "fts", "limit": 8},
        )
        assert no_auth.status_code == 401
        assert no_auth.json()["error"]["code"] == "unauthenticated"
        assert no_auth.json()["request_id"] == no_auth.headers.get("x-request-id")

        missing_id = client.post(
            "/v1/search",
            headers=auth,
            json={"corpus_id": "active", "q": "x", "mode": "fts", "limit": 8},
        )
        assert missing_id.status_code == 400

        both_unbound = client.post(
            "/v1/search",
            headers={"Authorization": "Bearer tok-both"},
            json={"corpus_id": pinned, "q": "alpha_token_one", "mode": "fts", "limit": 8},
        )
        assert both_unbound.status_code == 401
        assert both_unbound.json()["error"]["code"] == "unbound_namespace"

        both = client.get(
            "/v1/namespaces/example/active",
            headers={"Authorization": "Bearer tok-both"},
        )
        assert both.status_code == 200

        unknown = encode_chunk_id(
            repository=a["repository"],
            commit_sha=a["sha"],
            path="docs/missing.txt",
            start_line=1,
            end_line=2,
        )
        missing_chunk = client.get(
            f"/v1/corpora/{pinned}/chunks/{unknown}",
            headers=auth,
        )
        assert missing_chunk.status_code == 404
        assert missing_chunk.json()["error"]["code"] == "unknown_chunk"


def test_no_anonymous_and_local_bind() -> None:
    from ks.http_app import assert_local_bind, app_from_env

    assert_local_bind("127.0.0.1")
    try:
        assert_local_bind("0.0.0.0")
        raise AssertionError("nonlocal bind must fail")
    except RuntimeError:
        pass
    old = os.environ.get("KS_HTTP_PRINCIPALS_FILE")
    os.environ.pop("KS_HTTP_PRINCIPALS_FILE", None)
    try:
        try:
            app_from_env()
            raise AssertionError("anonymous API must fail")
        except RuntimeError:
            pass
    finally:
        if old is not None:
            os.environ["KS_HTTP_PRINCIPALS_FILE"] = old


def test_published_operations_cover_runtime():
    import yaml

    spec = yaml.safe_load((Path(__file__).resolve().parents[2] / "docs/openapi/v1.yaml").read_text())
    app = create_app("", PrincipalStore.from_plain({}))
    live = {(path, method) for path, ops in app.openapi()["paths"].items() for method in ops}
    published = {(path, method) for path, ops in spec["paths"].items() for method in ops
                 if method in {"get", "post", "put", "patch", "delete"}}
    assert published == live
