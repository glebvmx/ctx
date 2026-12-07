from __future__ import annotations

import os
import subprocess
import threading
import uuid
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


def _candidate(dsn: str, tmp: Path, name: str) -> dict:
    tmp.mkdir(parents=True, exist_ok=True)
    sha = _git_repo(tmp, {"docs/a.txt": f"{name}\nline2\n".encode()})
    repo = "rnd/test-" + uuid.uuid4().hex
    rep = import_sources(
        dsn,
        [
            Source(
                repository=repo,
                commit_sha=sha,
                root=str(tmp),
                kind="research_doc",
            )
        ],
        notes="stage5-" + name + "-" + uuid.uuid4().hex,
    )
    return {"corpus_id": rep["corpus_id"], "repository": repo, "sha": sha}


def test_promote_rejected_without_gates(dsn: str, tmp_path: Path) -> None:
    store = Store(dsn)
    store.init()
    c = _candidate(dsn, tmp_path, tmp_path.name + "-nogates")
    cid = c["corpus_id"]
    snap = store._pointer()
    with pytest.raises(KsError) as ei:
        store.promote(cid)
    assert ei.value.code == "promote_rejected"
    assert store._pointer() == snap
    assert store.get_corpus(cid)["status"] == "candidate"


def test_promote_and_inflight_pin(dsn: str, tmp_path: Path) -> None:
    store = Store(dsn)
    store.init()
    a = _candidate(dsn, tmp_path / "a", tmp_path.name + "-a")
    b = _candidate(dsn, tmp_path / "b", tmp_path.name + "-b")
    handle(store, {"op": "set_gates", "corpus_id": a["corpus_id"], "passed": True})
    handle(store, {"op": "set_gates", "corpus_id": b["corpus_id"], "passed": True})
    ra = handle(store, {"op": "promote", "corpus_id": a["corpus_id"]})
    assert ra["corpus_id"] == a["corpus_id"]
    man_a = store.get_corpus(a["corpus_id"])
    assert man_a["status"] == "active" and man_a["gates"] == "passed"
    rb = store.promote(b["corpus_id"])
    assert rb["corpus_id"] == b["corpus_id"]
    assert rb["previous_corpus_id"] == a["corpus_id"]
    assert store.get_corpus(a["corpus_id"])["status"] == "retired"
    assert store.get_corpus(b["corpus_id"])["status"] == "active"
    got = store.get_fragment(
        corpus_id=a["corpus_id"],
        repository=a["repository"],
        commit_sha=a["sha"],
        path="docs/a.txt",
        start_line=1,
        end_line=1,
    )
    assert got["corpus_id"] == a["corpus_id"]
    with pytest.raises(KsError) as ei:
        store.search(corpus_id="active", mode="fts", limit=1, q="line2")
    assert ei.value.code == "corpus_id_required"


def test_rollback_rejects_candidate_and_failed(dsn: str, tmp_path: Path) -> None:
    store = Store(dsn)
    store.init()
    prev = _candidate(dsn, tmp_path / "p", tmp_path.name + "-p")
    cur = _candidate(dsn, tmp_path / "c", tmp_path.name + "-c")
    never = _candidate(dsn, tmp_path / "n", tmp_path.name + "-n")
    failed = _candidate(dsn, tmp_path / "f", tmp_path.name + "-f")
    store.set_gates(prev["corpus_id"], passed=True)
    store.set_gates(cur["corpus_id"], passed=True)
    store.set_gates(never["corpus_id"], passed=True)
    store.set_gates(failed["corpus_id"], passed=False)
    store.promote(prev["corpus_id"])
    store.promote(cur["corpus_id"])
    snap = store._pointer()
    with pytest.raises(KsError) as ei:
        store.rollback(never["corpus_id"])
    assert ei.value.code == "rollback_rejected"
    with pytest.raises(KsError) as ei:
        store.rollback(failed["corpus_id"])
    assert ei.value.code == "rollback_rejected"
    with pytest.raises(KsError) as ei:
        store.rollback(cur["corpus_id"])
    assert ei.value.code == "rollback_rejected"
    assert store._pointer() == snap
    assert store.get_corpus(cur["corpus_id"])["status"] == "active"
    out = store.rollback(prev["corpus_id"])
    assert out["corpus_id"] == prev["corpus_id"]
    assert out["previous_corpus_id"] == cur["corpus_id"]
    assert store.get_corpus(prev["corpus_id"])["status"] == "active"
    assert store.get_corpus(cur["corpus_id"])["status"] == "retired"


def test_concurrent_promote_one_active(dsn: str, tmp_path: Path) -> None:
    store = Store(dsn)
    store.init()
    c1 = _candidate(dsn, tmp_path / "1", tmp_path.name + "-1")
    c2 = _candidate(dsn, tmp_path / "2", tmp_path.name + "-2")
    store.set_gates(c1["corpus_id"], passed=True)
    store.set_gates(c2["corpus_id"], passed=True)
    barrier = threading.Barrier(2)

    def worker(cid: str) -> None:
        barrier.wait()
        try:
            Store(dsn).promote(cid)
        except KsError:
            pass

    t1 = threading.Thread(target=worker, args=(c1["corpus_id"],))
    t2 = threading.Thread(target=worker, args=(c2["corpus_id"],))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    active = [
        r["corpus_id"]
        for r in (store.get_corpus(c1["corpus_id"]), store.get_corpus(c2["corpus_id"]))
        if r["status"] == "active"
    ]
    assert len(active) == 1
    assert store.resolve_active()["corpus_id"] == active[0]
