"""Operational context v1: migrate, OCC, scopes, pointer stability."""

from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier

import pytest

from fastapi.testclient import TestClient

from ks.errors import KsError
from ks.http_app import create_app
from ks.http_auth import PrincipalStore
from ks.store import Store


def test_corpus_kind_changes_content_and_cross_workspace_reuse_is_refused(isolated_dsn, tmp_path):
    from tests.stage3.test_import_get import _git_repo
    from ks.import_corpus import Source, import_sources, verify_all_chunks
    store = Store(isolated_dsn)
    store.migrate_workspaces(additional_workspaces=("sample", "extra", "ctx"))
    sha = _git_repo(tmp_path, {"README.md": b"reference\n", "main.py": b"print('indexed')\n"})
    args = dict(repository="rnd/fixture", commit_sha=sha, root=str(tmp_path))
    docs = import_sources(isolated_dsn, [Source(**args, kind="research_doc")])
    code = import_sources(isolated_dsn, [Source(**args, kind="upstream_code")])
    assert docs["corpus_id"] != code["corpus_id"]
    assert (docs["blobs"], code["blobs"]) == (1, 2)
    assert verify_all_chunks(store, docs["corpus_id"])["ok"]
    assert verify_all_chunks(store, code["corpus_id"])["ok"]
    assert import_sources(isolated_dsn, [Source(**args, kind="upstream_code")])["reused"]
    with pytest.raises(KsError) as caught:
        import_sources(isolated_dsn, [Source(**args, kind="upstream_code")], workspace_id="sample")
    assert caught.value.code == "workspace_forbidden"
    with store.connect() as conn:
        assert conn.execute("SELECT workspace_id FROM corpora WHERE corpus_id=%s", (code["corpus_id"],)).fetchone()["workspace_id"] == "example"


def test_first_writers_one_commit_one_conflict(isolated_dsn):
    store = Store(isolated_dsn)
    store.migrate_workspaces(additional_workspaces=("sample", "extra", "ctx"))
    store.migrate_operational_context()
    start = Barrier(2)

    def write(author):
        start.wait(timeout=10)
        try:
            return store.put_operational_context("example", "stage", body={"progress": author},
                                                 author=author, expected_revision=0)
        except KsError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(write, ["a", "b"]))
    assert results.count("context_conflict") == 1
    success = next(r for r in results if isinstance(r, dict))
    assert success["revision"] == 1
    assert success["body"]["progress"] == success["author"]
    assert len(store.list_operational_context_revisions("example", "stage")["revisions"]) == 1


def test_put_returns_own_receipt_when_next_writer_commits_before_return(isolated_dsn, monkeypatch):
    store = Store(isolated_dsn)
    store.migrate_workspaces(additional_workspaces=("sample", "extra", "ctx"))
    store.migrate_operational_context()
    connect = store.connect

    @contextmanager
    def interleaved_connect():
        with connect() as conn:
            yield conn
        Store(isolated_dsn).put_operational_context("example", "stage", body={"progress": "b"},
                                                   author="b", expected_revision=1)

    monkeypatch.setattr(store, "connect", interleaved_connect)
    first = store.put_operational_context("example", "stage", body={"progress": "a"},
                                          author="a", expected_revision=0)
    assert (first["revision"], first["author"], first["body"]["progress"]) == (1, "a", "a")
    latest = Store(isolated_dsn).get_operational_context("example", "stage")
    assert (latest["revision"], latest["author"]) == (2, "b")


def test_pin_overflow_rejected_without_state_or_history_change(isolated_dsn):
    store = Store(isolated_dsn)
    store.migrate_workspaces(additional_workspaces=("sample", "extra", "ctx"))
    store.migrate_operational_context()
    with pytest.raises(KsError) as caught:
        store.put_operational_context("example", "stage", body={"deployed_pins": {str(i): "sha" for i in range(33)}},
                                      author="a", expected_revision=0)
    assert caught.value.code == "invalid_request"
    assert store.get_operational_context("example", "stage")["revision"] == 0
    assert store.list_operational_context_revisions("example", "stage")["revisions"] == []


def test_context_migrate_idempotent_and_crud(isolated_dsn: str) -> None:
    store = Store(isolated_dsn)
    store.init()
    store.migrate_workspaces(additional_workspaces=("sample", "extra", "ctx"))
    assert store.migrate_operational_context()["ok"] is True
    assert store.migrate_operational_context()["ok"] is True
    empty = store.get_operational_context("example", "stage")
    assert empty["revision"] == 0
    assert empty["empty"] is True
    body = {
        "goal": "close wrap sudo deviation",
        "confirmed_state": {
            "kind": "observed",
            "value": "active ks-c-e5e21bae",
            "evidence_refs": ["examples/demo-report.md"],
        },
        "deployed_pins": {
            "code_sha": {"kind": "unknown", "value": None, "evidence_refs": []}
        },
        "next_action": "apply ADR-005 on stage",
        "gitlab_links": {
            "mrs": ["https://git.example.org/demo/project/-/merge_requests/1"]
        },
        "handoff": "wrap sync grant to be removed; context v1 landing",
    }
    put = store.put_operational_context(
        "example",
        "stage",
        body=body,
        author="test",
        expected_revision=0,
        evidence=["tests/stage9/test_operational_context.py"],
    )
    assert put["revision"] == 1
    try:
        store.put_operational_context(
            "example",
            "stage",
            body=body,
            author="test",
            expected_revision=0,
        )
        raise AssertionError("expected conflict")
    except KsError as exc:
        assert exc.code == "context_conflict"
    put2 = store.put_operational_context(
        "example",
        "stage",
        body={**body, "progress": "occ ok"},
        author="test",
        expected_revision=1,
    )
    assert put2["revision"] == 2
    hist = store.list_operational_context_revisions("example", "stage", limit=10)
    assert [r["revision"] for r in hist["revisions"]] == [2, 1]


def test_http_context_scopes_fail_closed_and_isolation(isolated_dsn: str) -> None:
    store = Store(isolated_dsn)
    store.init()
    store.migrate_workspaces(additional_workspaces=("sample", "extra", "ctx"))
    store.migrate_operational_context()
    principals = PrincipalStore.from_plain(
        {
            "tok-ro": {"id": "ops-ro", "workspaces": ["example"]},
            "tok-ctx": {
                "id": "ops-ctx",
                "workspaces": ["example"],
                "scopes": ["context:read", "context:write"],
                "environments": ["stage"],
            },
            "tok-sr": {
                "id": "ops-sr",
                "workspaces": ["sample"],
                "scopes": ["context:read", "context:write"],
                "environments": ["stage"],
            },
        }
    )
    with TestClient(create_app(isolated_dsn, principals, workers=2, queued=2)) as client:
        # RO token may use workspace routes; empty pointer → no_active 404 is fine.
        active = client.get(
            "/v1/workspaces/example/active",
            headers={"Authorization": "Bearer tok-ro"},
        )
        assert active.status_code in (200, 404)
        denied = client.get(
            "/v1/workspaces/example/environments/stage/context",
            headers={"Authorization": "Bearer tok-ro"},
        )
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "scope_forbidden"

        r0 = client.get(
            "/v1/workspaces/example/environments/stage/context",
            headers={"Authorization": "Bearer tok-ctx"},
        )
        assert r0.status_code == 200
        rev = r0.json()["revision"]
        put = client.put(
            "/v1/workspaces/example/environments/stage/context",
            headers={"Authorization": "Bearer tok-ctx"},
            json={
                "expected_revision": rev,
                "body": {
                    "goal": "stage verify",
                    "confirmed_state": {
                        "kind": "unknown",
                        "value": None,
                        "evidence_refs": [],
                    },
                },
                "evidence": [],
            },
        )
        assert put.status_code == 200
        assert put.json()["revision"] == rev + 1
        conflict = client.put(
            "/v1/workspaces/example/environments/stage/context",
            headers={"Authorization": "Bearer tok-ctx"},
            json={"expected_revision": rev, "body": {"goal": "stale"}, "evidence": []},
        )
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "context_conflict"
        bad_env = client.get(
            "/v1/workspaces/example/environments/prod/context",
            headers={"Authorization": "Bearer tok-ctx"},
        )
        assert bad_env.status_code == 403
        assert bad_env.json()["error"]["code"] == "environment_forbidden"
        cross = client.get(
            "/v1/workspaces/example/environments/stage/context",
            headers={"Authorization": "Bearer tok-sr"},
        )
        assert cross.status_code == 403
        assert cross.json()["error"]["code"] == "workspace_forbidden"
        assert client.get(
            "/v1/workspaces/example/environments/stage/context"
        ).status_code == 401


def test_context_edit_does_not_change_corpus_pointer(isolated_dsn: str) -> None:
    store = Store(isolated_dsn)
    store.init()
    store.migrate_workspaces(additional_workspaces=("sample", "extra", "ctx"))
    store.migrate_operational_context()
    with store.connect() as conn:
        before = conn.execute(
            "SELECT active_corpus_id, previous_corpus_id FROM workspace_pointer WHERE workspace_id=%s",
            ("example",),
        ).fetchone()
        corpora_n_before = conn.execute("SELECT count(*) AS n FROM corpora").fetchone()["n"]
    cur = store.get_operational_context("example", "dev")
    store.put_operational_context(
        "example",
        "dev",
        body={"goal": "pointer stable", "handoff": "no corpus mutate"},
        author="test",
        expected_revision=cur["revision"],
    )
    with store.connect() as conn:
        after = conn.execute(
            "SELECT active_corpus_id, previous_corpus_id FROM workspace_pointer WHERE workspace_id=%s",
            ("example",),
        ).fetchone()
        corpora_n_after = conn.execute("SELECT count(*) AS n FROM corpora").fetchone()["n"]
    assert dict(before) == dict(after)
    assert corpora_n_before == corpora_n_after
