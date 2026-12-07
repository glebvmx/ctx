from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path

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


def _import(dsn: str, tmp: Path, name: str, workspace_id: str | None = None) -> dict:
    sha = _git_repo(tmp, {"docs/a.txt": f"{name}\nkeep-body\n".encode()})
    repo = "rnd/test-" + uuid.uuid4().hex
    rep = import_sources(
        dsn,
        [Source(repository=repo, commit_sha=sha, root=str(tmp), kind="research_doc")],
        notes="ws-" + name + "-" + uuid.uuid4().hex,
        workspace_id=workspace_id,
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
    again = store.migrate_workspaces(additional_workspaces=("sample", "extra", "ctx"))
    assert again["ok"] is True
    store.migrate_workspaces(additional_workspaces=("sample", "extra", "ctx"))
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
    ws = store.resolve_active_for_workspace("example")
    assert ws["corpus_id"] == before["corpus_id"]
    glob = store.resolve_active()
    assert glob["corpus_id"] == before["corpus_id"]
    from ks.errors import KsError

    for empty_ws in ("ctx", "extra", "sample"):
        try:
            store.resolve_active_for_workspace(empty_ws)
            raise AssertionError(f"{empty_ws} should have no active corpus")
        except KsError as exc:
            assert exc.code == "no_active"


def test_promote_is_per_workspace(isolated_dsn: str, tmp_path: Path) -> None:
    store = Store(isolated_dsn)
    store.init()
    store.migrate_workspaces(additional_workspaces=("sample", "extra", "ctx"))
    kvm = _import(isolated_dsn, tmp_path / "kvm", "kvm", workspace_id="example")
    sr = _import(isolated_dsn, tmp_path / "sr", "sr", workspace_id="sample")
    store.set_gates(kvm["corpus_id"], passed=True)
    store.promote(kvm["corpus_id"])
    store.set_gates(sr["corpus_id"], passed=True)
    store.promote(sr["corpus_id"])
    assert store.resolve_active_for_workspace("example")["corpus_id"] == kvm["corpus_id"]
    assert store.resolve_active_for_workspace("sample")["corpus_id"] == sr["corpus_id"]
    assert store.resolve_active()["corpus_id"] == kvm["corpus_id"]
    store.require_corpus_in_workspace(kvm["corpus_id"], "example")
    try:
        store.require_corpus_in_workspace(kvm["corpus_id"], "sample")
        raise AssertionError("foreign corpus must fail")
    except Exception as exc:  # noqa: BLE001
        assert getattr(exc, "code", "") == "corpus_not_in_workspace"
