from __future__ import annotations

import json
import os
import subprocess
import uuid
from pathlib import Path

from ks.import_corpus import Source, import_sources
from ks.migrate_ops import main as upgrade
from ks.plan_sync import PlanSync, _hash
import pytest

from ks.errors import KsError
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


def _import(dsn: str, tmp: Path, name: str, namespace_id: str | None = None) -> dict:
    sha = _git_repo(tmp, {"docs/a.txt": f"{name}\nkeep-body\n".encode()})
    repo = "rnd/test-" + uuid.uuid4().hex
    rep = import_sources(
        dsn,
        [Source(repository=repo, commit_sha=sha, root=str(tmp), kind="research_doc")],
        notes="ws-" + name + "-" + uuid.uuid4().hex,
        namespace_id=namespace_id,
    )
    return {"corpus_id": rep["corpus_id"], "repository": repo, "sha": sha}


def test_migrate_does_not_rewrite_ids(isolated_dsn: str, tmp_path: Path) -> None:
    store = Store(isolated_dsn)
    store.init()
    before = _import(isolated_dsn, tmp_path / "pre", "pre")
    store.set_gates(before["corpus_id"], passed=True)
    store.promote(before["corpus_id"])
    first = store.get_fragment(
        corpus_id=before["corpus_id"],
        repository=before["repository"],
        commit_sha=before["sha"],
        path="docs/a.txt",
        start_line=1,
        end_line=2,
    )
    again = store.migrate_namespaces(additional_namespaces=("sample", "extra", "ctx"))
    assert again["ok"] is True
    store.migrate_namespaces(additional_namespaces=("sample", "extra", "ctx"))
    after = store.get_corpus(before["corpus_id"])
    assert after["corpus_id"] == before["corpus_id"]
    body = store.get_fragment(
        corpus_id=before["corpus_id"],
        repository=before["repository"],
        commit_sha=before["sha"],
        path="docs/a.txt",
        start_line=1,
        end_line=2,
    )
    assert body["body"] == first["body"]
    assert body["content_hash"] == first["content_hash"]
    ws = store.resolve_active_for_namespace("example")
    assert ws["corpus_id"] == before["corpus_id"]
    glob = store.resolve_active()
    assert glob["corpus_id"] == before["corpus_id"]
    from ks.errors import KsError

    for empty_ws in ("ctx", "extra", "sample"):
        try:
            store.resolve_active_for_namespace(empty_ws)
            raise AssertionError(f"{empty_ws} should have no active corpus")
        except KsError as exc:
            assert exc.code == "no_active"


@pytest.mark.parametrize("main_active", [False, True])
def test_promote_and_rollback_return_current_namespace(isolated_dsn, tmp_path, capsys, main_active):
    from ks.cli import main

    store = Store(isolated_dsn)
    store.init()
    store.migrate_namespaces(additional_namespaces=("sample", "extra", "ctx"))
    kvm = _import(isolated_dsn, tmp_path / "kvm", "kvm", namespace_id="example")
    sr = _import(isolated_dsn, tmp_path / "sr", "sr", namespace_id="sample")
    next_sr = _import(isolated_dsn, tmp_path / "sr-next", "sr-next", namespace_id="sample")
    if main_active:
        store.set_gates(kvm["corpus_id"], passed=True)
        store.promote(kvm["corpus_id"])
    for corpus in (sr, next_sr):
        store.set_gates(corpus["corpus_id"], passed=True)
    for op, corpus, previous in (("promote", sr, None), ("promote", next_sr, sr), ("rollback", sr, next_sr)):
        assert main(["call", "--dsn", isolated_dsn,
                     "--json", json.dumps({"op": op, "corpus_id": corpus["corpus_id"]})]) == 0
        response = json.loads(capsys.readouterr().out)
        assert response == {"ok": True, "corpus_id": corpus["corpus_id"],
                            "previous_corpus_id": previous["corpus_id"] if previous else None}
        assert store.resolve_active_for_namespace("sample")["corpus_id"] == corpus["corpus_id"]
    if main_active:
        assert store.resolve_active()["corpus_id"] == kvm["corpus_id"]
    else:
        with pytest.raises(KsError, match="no_active"):
            store.resolve_active()
    store.require_corpus_in_namespace(kvm["corpus_id"], "example")
    try:
        store.require_corpus_in_namespace(kvm["corpus_id"], "sample")
        raise AssertionError("foreign corpus must fail")
    except Exception as exc:  # noqa: BLE001
        assert getattr(exc, "code", "") == "corpus_not_in_namespace"


def test_upgrade_preserves_existing_pointer_tasks_and_plan_receipt(isolated_dsn: str, tmp_path: Path) -> None:
    store = Store(isolated_dsn)
    corpus = _import(isolated_dsn, tmp_path / "legacy", "legacy")
    store.set_gates(corpus["corpus_id"], passed=True)
    store.promote(corpus["corpus_id"])
    plan = {"schema_version": 1, "namespace": "example",
            "source": {"project": "sample/tools", "path": "plan.yaml"}, "milestones": [], "tasks": []}
    old_plan = {**plan, "workspace": "example"}
    del old_plan["namespace"]
    digest = _hash(old_plan)
    source = {**plan["source"], "commit_sha": "a" * 40}
    with store.connect() as conn:
        conn.execute("""
            CREATE TABLE workspaces (workspace_id text PRIMARY KEY, contour text NOT NULL DEFAULT 'lab');
            INSERT INTO workspaces VALUES ('example', 'lab'), ('other', 'lab');
            ALTER TABLE corpora ADD COLUMN workspace_id text NOT NULL DEFAULT 'example';
            CREATE TABLE workspace_pointer (
                workspace_id text PRIMARY KEY REFERENCES workspaces(workspace_id),
                active_corpus_id text REFERENCES corpora(corpus_id),
                previous_corpus_id text REFERENCES corpora(corpus_id)
            );
            INSERT INTO workspace_pointer SELECT 'example', active_corpus_id, previous_corpus_id FROM pointer WHERE id=1;
            INSERT INTO workspace_pointer VALUES ('other', NULL, NULL);
            CREATE UNIQUE INDEX corpora_one_active_per_workspace ON corpora (workspace_id) WHERE status='active';
            CREATE TABLE workspace_tasks (
                workspace_id text REFERENCES workspaces(workspace_id),
                id text, version int, body jsonb, status text, PRIMARY KEY (workspace_id, id)
            );
            INSERT INTO workspace_tasks VALUES ('other', 'task-1', 17, '{"status":"done"}', 'done');
            CREATE TABLE workspace_plan_imports (
                workspace_id text REFERENCES workspaces(workspace_id),
                revision int, content_sha text, source jsonb, actor text, receipt jsonb,
                PRIMARY KEY(workspace_id, revision)
            );
        """)
        conn.execute(
            """INSERT INTO workspace_plan_imports VALUES (
                'example', 3, %s, %s::jsonb, 'tester', '{"workspace":"example","revision":3,"replayed":false}'::jsonb
            )""",
            (digest, json.dumps(source)),
        )
    bundle = tmp_path / "plan-sources.json"
    bundle.write_text(json.dumps([{"source": source, "plan": {**old_plan, "workspace": "other"}}]))
    args = ["--dsn", isolated_dsn, "--tasks", "--plan-sources", str(bundle)]
    with pytest.raises(KsError, match="digest mismatch"):
        upgrade(args)
    with store.connect() as conn:
        assert conn.execute("SELECT to_regclass('workspaces') AS name").fetchone()["name"]

    bundle.write_text(json.dumps([{"source": source, "plan": old_plan}]))
    assert upgrade(args) == upgrade(args) == 0
    assert store.resolve_active_for_namespace("example")["corpus_id"] == corpus["corpus_id"]
    with store.connect() as conn:
        assert conn.execute("SELECT namespace_id, id, version, body FROM namespace_tasks").fetchone() == {
            "namespace_id": "other", "id": "task-1", "version": 17, "body": {"status": "done"},
        }
        assert conn.execute("SELECT to_regclass('workspaces') AS name").fetchone()["name"] is None
        assert conn.execute("SELECT to_regclass('corpora_one_active_per_namespace') AS name").fetchone()["name"]
    assert PlanSync(store).apply("example", plan, expected_revision=0,
                                 source_commit="a" * 40, actor="tester") == {
        "namespace": "example", "revision": 3, "replayed": True,
    }


def test_upgrade_from_published_v013(isolated_dsn, tmp_path):
    import sys

    from ks.tasks import TaskBoard

    checkout = os.environ.get("CTX_V013_CHECKOUT")
    if not checkout:
        pytest.skip("set CTX_V013_CHECKOUT to the public v0.1.3 checkout")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checkout, text=True).strip()
    assert revision == "0d7369d359b97226f05ac202237dc94f6ce4d314"
    plan = {
        "schema_version": 1, "workspace": "example",
        "source": {"project": "example/source", "path": "plan.json"},
        "milestones": [{"id": "EX-M", "title": "Example", "goal": "Migration", "position": 0}],
        "tasks": [{
            "id": "EX-1", "title": "Verify restoration", "description": "Check recovery",
            "acceptance": ["Read by ID"], "priority": 0, "milestone": "EX-M",
            "depends_on": [], "repositories": ["example/source"],
        }],
    }
    fixture = tmp_path / "source"
    commit = _git_repo(fixture, {"plan.json": json.dumps(plan).encode(), "note.txt": b"keep-body\n"})
    result = tmp_path / "before.json"
    seed = Path(__file__).with_name("v013_seed.py").read_text()
    subprocess.run(
        [sys.executable, "-c", seed, isolated_dsn, str(fixture), commit, str(fixture / "plan.json"), str(result)],
        cwd=checkout, env={**os.environ, "PYTHONPATH": str(Path(checkout).resolve())}, check=True,
    )
    before = json.loads(result.read_text())
    bundle = tmp_path / "plans.json"
    bundle.write_text(json.dumps([{"source": before["receipt"]["source"], "plan": plan}]))
    args = ["--dsn", isolated_dsn, "--tasks", "--plan-sources", str(bundle)]
    assert upgrade(args) == upgrade(args) == 0
    store = Store(isolated_dsn)
    assert store.resolve_active_for_namespace("example") == before["active"]
    assert json.loads(json.dumps(TaskBoard(store).get("example", "task-EX-1", history=True), default=str)) == before["task"]
    before["context"]["namespace_id"] = before["context"].pop("workspace_id")
    assert store.get_operational_context("example", "stage") == before["context"]
    plan["namespace"] = plan.pop("workspace")
    sync = PlanSync(store)
    preview = sync.preview("example", plan, source_commit=commit)["preview"]
    assert preview["content_sha"] == before["receipt"]["content_sha"]
    assert preview["actions"] == []
    receipt = sync.apply("example", plan, expected_revision=0, source_commit=commit, actor="operator")
    expected = before["receipt"]
    expected["namespace"] = expected.pop("workspace")
    expected["replayed"] = True
    assert receipt == expected
