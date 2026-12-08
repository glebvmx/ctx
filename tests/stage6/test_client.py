from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path

import pytest

from ks.client import Client
from ks.errors import KsError
from ks.import_corpus import Source, import_sources
from ks.store import Store


def test_client_requires_pin_then_search(dsn: str, tmp_path: Path) -> None:
    env = os.environ.copy()
    env["GIT_AUTHOR_DATE"] = "2026-10-27T00:00:00+00:00"
    env["GIT_COMMITTER_DATE"] = "2026-10-27T00:00:00+00:00"
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.txt").write_text("hello pin token\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "t"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        env=env,
    )
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    repo = "rnd/test-" + uuid.uuid4().hex
    rep = import_sources(
        dsn,
        [
            Source(
                repository=repo,
                commit_sha=sha,
                root=str(tmp_path),
                kind="research_doc",
            )
        ],
        notes="stage6-client-" + uuid.uuid4().hex,
    )
    store = Store(dsn)
    store.init()
    store.set_gates(rep["corpus_id"], passed=True)
    store.promote(rep["corpus_id"])
    c = Client(dsn)
    with pytest.raises(KsError) as ei:
        c.search(mode="fts", q="hello", limit=4)
    assert ei.value.code == "corpus_id_required"
    pin = c.resolve_and_pin()
    assert pin["corpus_id"] == rep["corpus_id"]
    hits = c.search(mode="fts", q="hello pin token", limit=4)
    assert hits["ok"] and hits["corpus_id"] == rep["corpus_id"]
    assert hits.get("retrieval_version")
    assert c.retrieval_version == hits["retrieval_version"]
    got = c.get(
        repository=repo,
        commit_sha=sha,
        path="docs/a.txt",
        start_line=1,
        end_line=1,
    )
    assert got["corpus_id"] == rep["corpus_id"]
    assert "hello pin token" in got["body"]


def test_client_pin_survives_promote(dsn: str, tmp_path: Path) -> None:
    env = os.environ.copy()
    env["GIT_AUTHOR_DATE"] = "2026-10-27T00:00:00+00:00"
    env["GIT_COMMITTER_DATE"] = "2026-10-27T00:00:00+00:00"

    def one(folder: Path, text: str) -> dict:
        folder.mkdir()
        subprocess.run(["git", "init"], cwd=folder, check=True, capture_output=True)
        (folder / "docs").mkdir()
        (folder / "docs" / "a.txt").write_text(text, encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=folder, check=True, capture_output=True)
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "t"],
            cwd=folder,
            check=True,
            capture_output=True,
            env=env,
        )
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=folder,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        repo = "rnd/test-" + uuid.uuid4().hex
        rep = import_sources(
            dsn,
            [Source(repository=repo, commit_sha=sha, root=str(folder), kind="research_doc")],
            notes="client-pin-" + uuid.uuid4().hex,
        )
        store = Store(dsn)
        store.init()
        store.set_gates(rep["corpus_id"], passed=True)
        store.promote(rep["corpus_id"])
        return {"corpus_id": rep["corpus_id"], "repository": repo, "sha": sha}

    a = one(tmp_path / "a", "alpha token\n")
    c = Client(dsn)
    assert c.resolve_and_pin()["corpus_id"] == a["corpus_id"]
    b = one(tmp_path / "b", "beta token\n")
    hits = c.search(mode="fts", q="alpha token", limit=4)
    assert hits["corpus_id"] == a["corpus_id"]
    got = c.get(
        repository=a["repository"],
        commit_sha=a["sha"],
        path="docs/a.txt",
        start_line=1,
        end_line=1,
    )
    assert got["corpus_id"] == a["corpus_id"]
    assert Client(dsn).resolve_and_pin()["corpus_id"] == b["corpus_id"]
