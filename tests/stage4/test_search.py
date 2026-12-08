from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from ks.api import handle
from ks.errors import KsError
from ks.import_corpus import Source, import_sources
from ks.store import Store


def _git_repo(tmp: Path, files: dict[str, bytes]) -> str:
    env = os.environ.copy()
    env["GIT_AUTHOR_DATE"] = "2026-10-27T00:00:00+00:00"
    env["GIT_COMMITTER_DATE"] = "2026-10-27T00:00:00+00:00"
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


@pytest.fixture
def corpus(dsn: str, tmp_path: Path) -> dict:
    sha = _git_repo(
        tmp_path,
        {
            "docs/a.txt": b"alpha unique token zebra\nsecond line\n",
            "docs/b.txt": b"beta other content\n",
            "docs/lib.txt": b"int virExample(void) {\n  return 1;\n}\n",
        },
    )
    repo = "rnd/test-" + tmp_path.name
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
        notes="stage4-test-" + tmp_path.name,
    )
    store = Store(dsn)
    store.init()
    with store.connect() as conn:
        conn.execute(
            "UPDATE chunks SET symbol='virExample' WHERE path=%s AND corpus_id=%s",
            ("docs/lib.txt", rep["corpus_id"]),
        )
        conn.commit()
    return {
        "dsn": dsn,
        "corpus_id": rep["corpus_id"],
        "sha": sha,
        "store": store,
        "repository": repo,
    }


def test_search_rejects_active(corpus: dict) -> None:
    with pytest.raises(KsError) as ei:
        corpus["store"].search(corpus_id="active", mode="fts", limit=8, q="alpha")
    assert ei.value.code == "corpus_id_required"


def test_fts_and_path_exact_not_prefix(corpus: dict) -> None:
    store: Store = corpus["store"]
    cid = corpus["corpus_id"]
    fts = store.search(corpus_id=cid, mode="fts", limit=8, q="unique token")
    assert fts["ok"] and fts["retrieval_version"] == "ks-retr-pg-fts-0.6"
    assert fts["query"]["mode"] == "fts" and fts["query"]["q"] == "unique token"
    assert fts["hits"] and all(h["corpus_id"] == cid for h in fts["hits"])
    assert any(h["path"] == "docs/a.txt" for h in fts["hits"])
    ranks = [h["rank"] for h in fts["hits"]]
    assert ranks == list(range(1, len(ranks) + 1))
    exact = store.search(corpus_id=cid, mode="path", limit=8, path="docs/a.txt")
    assert exact["hits"] and all(h["path"] == "docs/a.txt" for h in exact["hits"])
    assert store.search(corpus_id=cid, mode="path", limit=8, path="docs")["hits"] == []
    assert store.search(corpus_id=cid, mode="path", limit=8, path="docs/a")["hits"] == []
    got = store.get_fragment(
        corpus_id=cid,
        repository=corpus["repository"],
        commit_sha=corpus["sha"],
        path=fts["hits"][0]["path"],
        start_line=fts["hits"][0]["start_line"],
        end_line=fts["hits"][0]["end_line"],
    )
    assert got["content_hash"] == fts["hits"][0]["content_hash"]
    assert got["citation"] == fts["hits"][0]["citation"]


def test_symbol_exact(corpus: dict) -> None:
    store: Store = corpus["store"]
    cid = corpus["corpus_id"]
    hit = store.search(corpus_id=cid, mode="symbol", limit=8, symbol="virExample")
    assert hit["hits"] and hit["hits"][0]["symbol"] == "virExample"
    miss = store.search(corpus_id=cid, mode="symbol", limit=8, symbol="virEx")
    assert miss["hits"] == []


def test_call_envelope(corpus: dict) -> None:
    store: Store = corpus["store"]
    out = handle(
        store,
        {
            "op": "search",
            "corpus_id": corpus["corpus_id"],
            "mode": "fts",
            "q": "zebra",
            "limit": 4,
        },
    )
    assert out["ok"] is True
    with pytest.raises(KsError) as ei:
        handle(store, {"op": "search", "corpus_id": "active", "mode": "fts", "q": "x", "limit": 1})
    assert ei.value.code == "corpus_id_required"
