from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from ks.client import Client, local_stdio_call
from ks.errors import KsError
from ks.import_corpus import Source, import_sources
from ks.store import Store
from ks.transport import stdio_call


def _repo(tmp: Path, body: str) -> str:
    tmp.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["GIT_AUTHOR_DATE"] = "2026-10-27T00:00:00+00:00"
    env["GIT_COMMITTER_DATE"] = "2026-10-27T00:00:00+00:00"
    subprocess.run(["git", "init"], cwd=tmp, check=True, capture_output=True)
    (tmp / "docs").mkdir()
    (tmp / "docs" / "a.txt").write_text(body, encoding="utf-8")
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


def _promote_one(dsn: str, tmp: Path, body: str) -> dict[str, str]:
    tmp.mkdir(parents=True, exist_ok=True)
    sha = _repo(tmp, body)
    repo = "rnd/test-" + uuid.uuid4().hex
    rep = import_sources(
        dsn,
        [Source(repository=repo, commit_sha=sha, root=str(tmp), kind="research_doc")],
        notes="stdio-" + uuid.uuid4().hex,
    )
    store = Store(dsn)
    store.init()
    store.set_gates(rep["corpus_id"], passed=True)
    store.promote(rep["corpus_id"])
    return {"corpus_id": rep["corpus_id"], "repository": repo, "sha": sha}


def test_stdio_resolve_search_get(dsn: str, tmp_path: Path) -> None:
    info = _promote_one(dsn, tmp_path, "hello pin token\n")
    c = Client(call=local_stdio_call(dsn, timeout_s=20.0), timeout_s=20.0)
    pin = c.resolve_and_pin()
    assert pin["corpus_id"] == info["corpus_id"]
    hits = c.search(mode="fts", q="hello pin token", limit=4)
    assert hits["ok"] and hits["corpus_id"] == info["corpus_id"]
    got = c.get(
        repository=info["repository"],
        commit_sha=info["sha"],
        path="docs/a.txt",
        start_line=1,
        end_line=1,
    )
    assert got["corpus_id"] == info["corpus_id"]
    assert "hello pin token" in got["body"]


def test_stdio_errors_and_timeout(dsn: str, tmp_path: Path) -> None:
    _promote_one(dsn, tmp_path, "hello pin token\n")
    c = Client(call=local_stdio_call(dsn, timeout_s=20.0))
    with pytest.raises(KsError) as ei:
        c.search(mode="fts", q="hello", limit=4)
    assert ei.value.code == "corpus_id_required"
    c.resolve_and_pin()
    with pytest.raises(KsError) as ei:
        c.request({"op": "search", "corpus_id": "ks-c-does-not-exist", "mode": "fts", "q": "x", "limit": 1})
    assert ei.value.code == "unknown_corpus"
    with pytest.raises(KsError) as ei:
        stdio_call(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            {"op": "version"},
            timeout_s=0.2,
        )
    assert ei.value.code == "timeout"


def test_stdio_pin_survives_promote(dsn: str, tmp_path: Path) -> None:
    a = _promote_one(dsn, tmp_path / "a", "alpha token\n")
    c = Client(call=local_stdio_call(dsn, timeout_s=20.0))
    pin = c.resolve_and_pin()
    assert pin["corpus_id"] == a["corpus_id"]
    (tmp_path / "b").mkdir()
    b_sha = _repo(tmp_path / "b", "beta token\n")
    b_repo = "rnd/test-" + uuid.uuid4().hex
    b = import_sources(
        dsn,
        [Source(repository=b_repo, commit_sha=b_sha, root=str(tmp_path / "b"), kind="research_doc")],
        notes="stdio-b-" + uuid.uuid4().hex,
    )
    store = Store(dsn)
    store.init()
    store.set_gates(b["corpus_id"], passed=True)
    store.promote(b["corpus_id"])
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
    assert "alpha" in got["body"]
    fresh = Client(call=local_stdio_call(dsn, timeout_s=20.0))
    assert fresh.resolve_and_pin()["corpus_id"] == b["corpus_id"]
