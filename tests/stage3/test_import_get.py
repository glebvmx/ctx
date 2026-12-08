from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path

import pytest

from ks.errors import KsError
from ks.import_corpus import Source, import_sources, verify_all_chunks
from ks.store import Store
from ks.text import content_hash, decode_utf8_text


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


def test_import_get_and_citation_gate(dsn: str, tmp_path: Path) -> None:
    text = "aaa\nbbb\nccc\n"
    sha = _git_repo(tmp_path, {"docs/a.txt": text.encode()})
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
        notes="stage3-test-get-" + uuid.uuid4().hex,
    )
    assert rep["ok"] and rep["blobs"] == 1 and rep["chunks"] >= 1
    store = Store(dsn)
    ver = verify_all_chunks(store, rep["corpus_id"])
    assert ver["ok"] is True
    assert ver["citation_ok"] == ver["chunks"]
    # arbitrary range not equal to a full-file window if file is short (3 lines, window 80)
    got = store.get_fragment(
        corpus_id=rep["corpus_id"],
        repository=repo,
        commit_sha=sha,
        path="docs/a.txt",
        start_line=2,
        end_line=2,
    )
    assert got["body"] == "bbb"
    assert got["content_hash"] == content_hash("bbb")
    assert got["citation"].startswith(repo + ":docs/a.txt:2@")
    with pytest.raises(KsError) as ei:
        store.get_fragment(
            corpus_id=rep["corpus_id"],
            repository=repo,
            commit_sha=sha,
            path="docs/a.txt",
            start_line=1,
            end_line=99,
        )
    assert ei.value.code == "invalid_range"
    with pytest.raises(KsError) as ei:
        store.get_fragment(
            corpus_id=rep["corpus_id"],
            repository="sample-org/libvirt",
            commit_sha=sha,
            path="docs/a.txt",
            start_line=1,
            end_line=1,
        )
    assert ei.value.code == "source_not_in_manifest"
    with pytest.raises(KsError) as ei:
        store.get_fragment(
            corpus_id="active",
            repository=repo,
            commit_sha=sha,
            path="docs/a.txt",
            start_line=1,
            end_line=1,
        )
    assert ei.value.code == "corpus_id_required"
    assert store.get_corpus(rep["corpus_id"])["status"] == "candidate"
    ptr = store._pointer()
    if not ptr.get("active_corpus_id"):
        with pytest.raises(KsError) as ei:
            store.resolve_active()
        assert ei.value.code == "no_active"
    else:
        assert store.resolve_active()["corpus_id"] != rep["corpus_id"]


def test_binary_skipped_not_gettable(dsn: str, tmp_path: Path) -> None:
    sha = _git_repo(
        tmp_path,
        {"docs/ok.txt": b"ok\n", "docs/bin.dat": b"\xff\xfe\x00\x01"},
    )
    rep = import_sources(
        dsn,
        [
            Source(
                repository="rnd/example-bin",
                commit_sha=sha,
                root=str(tmp_path),
                kind="research_doc",
            )
        ],
    )
    store = Store(dsn)
    with pytest.raises(KsError) as ei:
        store.get_fragment(
            corpus_id=rep["corpus_id"],
            repository="rnd/example-bin",
            commit_sha=sha,
            path="docs/bin.dat",
            start_line=1,
            end_line=1,
        )
    assert ei.value.code == "unsupported_blob"


def test_failed_import_not_catalogued(dsn: str, tmp_path: Path) -> None:
    sha = _git_repo(tmp_path, {"docs/a.txt": b"x\n"})
    with pytest.raises(KsError):
        import_sources(
            dsn,
            [
                Source(
                    repository="rnd/missing",
                    commit_sha="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    root=str(tmp_path),
                    kind="research_doc",
                )
            ],
        )
    store = Store(dsn)
    with pytest.raises(KsError) as ei:
        store.get_corpus("ks-c-does-not-exist")
    assert ei.value.code == "unknown_corpus"
    # the bogus sha must not create a corpus row; reuse real sha id only if import succeeded
    from ks.import_corpus import assign_corpus_id
    from ks import CHUNKER_VERSION, INDEXER_VERSION, PARSER_VERSION, WINDOW

    ident = {
        "indexer_version": INDEXER_VERSION,
        "parser_version": PARSER_VERSION,
        "chunker_version": CHUNKER_VERSION,
        "build_config": {
            "newline": "splitlines-no-keepends",
            "window": WINDOW,
            "notes": "",
        },
        "sources": [
            {
                "repository": "rnd/missing",
                "commit_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            }
        ],
    }
    cid = assign_corpus_id(ident)
    with pytest.raises(KsError) as ei:
        store.get_corpus(cid)
    assert ei.value.code == "unknown_corpus"


def test_decode_rejects_nul() -> None:
    with pytest.raises(KsError) as ei:
        decode_utf8_text(b"a\x00b")
    assert ei.value.code == "unsupported_blob"


def test_import_from_bare_git_dir(dsn: str, tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    sha = _git_repo(work, {"docs/a.txt": b"hello from bare\n"})
    bare = tmp_path / "bare.git"
    subprocess.run(
        ["git", "clone", "--bare", str(work), str(bare)],
        check=True,
        capture_output=True,
    )
    repo = "rnd/bare-" + uuid.uuid4().hex
    rep = import_sources(
        dsn,
        [
            Source(
                repository=repo,
                commit_sha=sha,
                root=str(bare),
                kind="research_doc",
            )
        ],
        notes="bare-" + uuid.uuid4().hex,
    )
    assert rep["ok"] and rep["blobs"] == 1
    store = Store(dsn)
    got = store.get_fragment(
        corpus_id=rep["corpus_id"],
        repository=repo,
        commit_sha=sha,
        path="docs/a.txt",
        start_line=1,
        end_line=1,
    )
    assert got["body"] == "hello from bare"
    ver = verify_all_chunks(store, rep["corpus_id"])
    assert ver["ok"] and ver["citation_ok"] == ver["chunks"]
