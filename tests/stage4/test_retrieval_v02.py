from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from ks import RETRIEVAL_VERSION
from ks.eval_gates import promote_ready
from ks.eval_golden import eval_set
from ks.eval_nbd import eval_nbd
from ks.errors import KsError
from ks.fts import (
    CONTENT_HASH_BONUS,
    path_locator_tokens,
    pathish_tokens,
    probe_strings,
    query_content_hashes,
    query_git_shas,
    query_tokens,
    token_weight,
)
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


def _window(token: str) -> str:
    rows = [f"pad line {i} xyz" for i in range(80)]
    rows[0] = token
    return "\n".join(rows) + "\n"


def test_tokens_match_pg_simple_and_sha_not_probed() -> None:
    q = "PVE::QemuConfig lock_config nbd.c 872117cdbfa6f5544dea9303a6fcc57262e40204"
    toks = query_tokens(q)
    assert "c" not in toks
    assert "pve" in toks and "qemuconfig" in toks and "nbd" in toks
    assert "lock" in toks and "config" in toks
    assert "lock_config" not in toks
    sha = "872117cdbfa6f5544dea9303a6fcc57262e40204"
    assert sha in toks
    assert token_weight(sha) == 0.15
    probes = probe_strings(q)
    assert "lock_config" in probes
    assert sha not in probes
    assert "qemuconfig" in probes
    assert pathish_tokens("VIR_ERR_NO_DOMAIN domain not found") == []
    assert "nbd" in pathish_tokens("nbd_disconnect drivers/block/nbd.c")
    assert "nbd15" in probe_strings("nbd15 I/O error partition table")
    assert "domain" not in path_locator_tokens("VIR_ERR_NO_DOMAIN domain not found")
    assert "qemuserver" in path_locator_tokens("PVE::QemuServer")
    assert query_git_shas(q) == [sha]


def test_distributed_terms_and_skip_query_fixture(dsn: str, tmp_path: Path) -> None:
    code = tmp_path / "code"
    docs = tmp_path / "docs"
    code.mkdir()
    docs.mkdir()
    target = _window("alpha_distributed_token") + _window("beta_distributed_token")
    dump = "alpha_distributed_token beta_distributed_token whole query dump\n"
    code_sha = _git_repo(code, {"src/target.c": target.encode()})
    docs_sha = _git_repo(
        docs,
        {
            "notes/dump.md": dump.encode(),
            "experiments/demo-retries/incident_questions.json": (
                b'{"query":"alpha_distributed_token beta_distributed_token"}\n'
            ),
            "experiments/demo-retries/evidence/run1/journal.txt": b"journal kept line\n",
        },
    )
    rep = import_sources(
        dsn,
        [
            Source(
                repository="sample-org/example-code",
                commit_sha=code_sha,
                root=str(code),
                kind="upstream_code",
            ),
            Source(
                repository="fixture/research-docs",
                commit_sha=docs_sha,
                root=str(docs),
                kind="research_doc",
            ),
        ],
        notes="v02-dist-" + tmp_path.name,
    )
    store = Store(dsn)
    cid = rep["corpus_id"]
    with store.connect() as conn:
        names = [
            r["path"]
            for r in conn.execute(
                "SELECT path FROM blobs WHERE corpus_id=%s", (cid,)
            ).fetchall()
        ]
    assert "experiments/demo-retries/incident_questions.json" not in names
    assert "experiments/demo-retries/evidence/run1/journal.txt" in names
    hits = store.search(
        corpus_id=cid,
        mode="fts",
        limit=8,
        q="alpha_distributed_token beta_distributed_token",
    )
    assert hits["retrieval_version"] == RETRIEVAL_VERSION
    assert RETRIEVAL_VERSION == "ks-retr-pg-fts-0.6"
    paths = [h["path"] for h in hits["hits"]]
    assert "src/target.c" in paths
    assert "experiments/demo-retries/incident_questions.json" not in paths
    named = store.search(
        corpus_id=cid,
        mode="fts",
        limit=8,
        q="alpha_distributed_token beta_distributed_token src/target.c",
    )
    assert named["hits"][0]["path"] == "src/target.c"


def test_content_hash_locator_beats_sha256_noise(dsn: str, tmp_path: Path) -> None:
    """Exact 64-hex digest in the query must prefer the file that contains it
    over unrelated files that only mention generic sha256/helper tokens.
    Ordinary queries without a digest must keep working; garbage stays empty.
    """
    digest = "9291b014fc00b6ff6ac74504b5241ccd1f6d151b6989efbcb8d302fde43415cb"
    assert query_content_hashes(f"helper SHA256 {digest}") == [digest]
    assert CONTENT_HASH_BONUS >= 2.0

    work = tmp_path / "tree"
    work.mkdir()
    # Mirror the live helper-sha shape: exact digest + sha256/helper wording in
    # the target; noise has the same generic tokens but not the digest.
    target = (
        _window("code_version_marker")
        + f"kvm_nbd_session helper SHA256 {digest}\n"
        + _window("trailer")
    )
    noise = (
        _window("sha256 helper kvm nbd session")
        + _window("SHA256 checksum helper path")
        + _window("unrelated sev crypto noise")
    )
    ordinary = _window("VIR_ERR_NO_DOMAIN domain lookup")
    # Path must not start with skipped prefix evidence/ (see ks.paths.SKIP_PREFIXES).
    target_path = (
        "experiments/retrieval-fixture/sources/docs/operations/"
        "sample-study/evidence/run1/code-version.txt"
    )
    code = tmp_path / "code"
    docs = tmp_path / "docs"
    code.mkdir()
    docs.mkdir()
    code_sha = _git_repo(
        code,
        {
            "target/i386/sev.c": noise.encode(),
            "lib/error.c": ordinary.encode(),
        },
    )
    # .txt evidence is research_doc (upstream_code indexes .c/.h/… only).
    docs_sha = _git_repo(docs, {target_path: target.encode()})
    rep = import_sources(
        dsn,
        [
            Source(
                repository="sample-org/example-code",
                commit_sha=code_sha,
                root=str(code),
                kind="upstream_code",
            ),
            Source(
                repository="fixture/research-docs",
                commit_sha=docs_sha,
                root=str(docs),
                kind="research_doc",
            ),
        ],
        notes="v06-content-hash-" + tmp_path.name,
    )
    store = Store(dsn)
    cid = rep["corpus_id"]

    digest_hits = store.search(
        corpus_id=cid,
        mode="fts",
        limit=8,
        q=f"kvm_nbd_session helper SHA256 {digest}",
    )
    assert digest_hits["retrieval_version"] == RETRIEVAL_VERSION
    paths = [h["path"] for h in digest_hits["hits"]]
    assert target_path in paths
    assert paths.index(target_path) < paths.index("target/i386/sev.c")

    ordinary_hits = store.search(
        corpus_id=cid,
        mode="fts",
        limit=8,
        q="VIR_ERR_NO_DOMAIN domain lookup",
    )
    assert any(h["path"] == "lib/error.c" for h in ordinary_hits["hits"])

    neg = store.search(
        corpus_id=cid,
        mode="fts",
        limit=8,
        q="zzxqqemuhypervisorgatev1",
    )
    assert neg["hits"] == []


def test_file_interleave_keeps_second_file_in_topk(dsn: str, tmp_path: Path) -> None:
    work = tmp_path / "code"
    work.mkdir()
    sha = _git_repo(
        work,
        {
            "src/aaa.c": (_window("gamma_file_token") * 8).encode(),
            "src/bbb.c": _window("gamma_file_token").encode(),
        },
    )
    rep = import_sources(
        dsn,
        [
            Source(
                repository="sample-org/example-code",
                commit_sha=sha,
                root=str(work),
                kind="upstream_code",
            )
        ],
        notes="v02-interleave-" + tmp_path.name,
    )
    store = Store(dsn)
    hits = store.search(
        corpus_id=rep["corpus_id"],
        mode="fts",
        limit=8,
        q="gamma_file_token",
    )
    paths = {h["path"] for h in hits["hits"]}
    assert "src/aaa.c" in paths and "src/bbb.c" in paths


def test_short_terms_plus_absent_git_sha(dsn: str, tmp_path: Path) -> None:
    """Short words + a git SHA that is not in the blob must still find the file."""
    work = tmp_path / "code"
    work.mkdir()
    body = _window("nbd") + _window("tcp")
    sha = _git_repo(work, {"drivers/block/nbd.c": body.encode()})
    pin = "872117cdbfa6f5544dea9303a6fcc57262e40204"
    assert pin not in body
    probes = probe_strings(f"nbd tcp {pin}")
    assert pin not in probes
    assert "nbd" in probes and "tcp" in probes
    rep = import_sources(
        dsn,
        [
            Source(
                repository="sample-org/linux-stable",
                commit_sha=sha,
                root=str(work),
                kind="upstream_code",
            )
        ],
        notes="v03-short-sha-" + tmp_path.name,
    )
    store = Store(dsn)
    out = store.search(
        corpus_id=rep["corpus_id"],
        mode="fts",
        limit=8,
        q=f"nbd tcp {pin}",
    )
    assert any(h["path"] == "drivers/block/nbd.c" for h in out["hits"])


def test_sha_optional_commit_locator_prefers_matching_pin(dsn: str, tmp_path: Path) -> None:
    """SHA-40 is not a GIN probe; it locates the matching commit among same tokens."""
    linux = tmp_path / "linux"
    research = tmp_path / "research"
    linux.mkdir()
    research.mkdir()
    body = (_window("nbd") + _window("tcp")).encode()
    linux_sha = _git_repo(linux, {"drivers/block/nbd.c": body})
    research_sha = _git_repo(
        research,
        {"experiments/retrieval-fixture/upstream/drivers/block/nbd.c": body},
    )
    assert linux_sha != research_sha
    probes = probe_strings(f"nbd tcp {linux_sha}")
    assert linux_sha not in probes
    rep = import_sources(
        dsn,
        [
            Source(
                repository="sample-org/linux-stable",
                commit_sha=linux_sha,
                root=str(linux),
                kind="upstream_code",
            ),
            Source(
                repository="fixture/research-docs",
                commit_sha=research_sha,
                root=str(research),
                kind="research_doc",
            ),
        ],
        notes="v05-sha-loc-" + tmp_path.name,
    )
    store = Store(dsn)
    out = store.search(
        corpus_id=rep["corpus_id"],
        mode="fts",
        limit=8,
        q=f"nbd tcp {linux_sha}",
    )
    hits = out["hits"]
    assert any(
        h["path"] == "drivers/block/nbd.c" and h["commit_sha"] == linux_sha for h in hits
    )
    assert hits[0]["commit_sha"] == linux_sha
    assert hits[0]["path"] == "drivers/block/nbd.c"


def test_python_tokens_agree_with_pg_simple_lexemes(dsn: str) -> None:
    store = Store(dsn)
    samples = {
        "lock_config": ["lock", "config"],
        "PVE::QemuConfig": ["pve", "qemuconfig"],
        "VIR_ERR_NO_DOMAIN": ["vir", "err", "no", "domain"],
        "NBD_SET_SOCK": ["nbd", "set", "sock"],
        "872117cdbfa6f5544dea9303a6fcc57262e40204": [
            "872117cdbfa6f5544dea9303a6fcc57262e40204"
        ],
    }
    with store.connect() as conn:
        for text, expect in samples.items():
            assert query_tokens(text) == expect
            lex = {
                r["token"].lower()
                for r in conn.execute(
                    """
                    SELECT token FROM ts_debug('simple', %s)
                    WHERE alias IN ('asciiword','word','numword','file','hword','numhword')
                    """,
                    (text,),
                ).fetchall()
            }
            assert lex == set(expect), (text, lex, expect)
    # nbd.c: PG file token is 'nbd.c'; Python splits to 'nbd'. Recorded mismatch.
    with store.connect() as conn:
        lex = {
            r["token"].lower()
            for r in conn.execute(
                """
                SELECT token FROM ts_debug('simple', %s)
                WHERE alias IN ('asciiword','word','numword','file','hword','numhword')
                """,
                ("nbd.c",),
            ).fetchall()
        }
    assert "nbd.c" in lex
    assert query_tokens("nbd.c") == ["nbd"]


def test_git_sha_in_query_does_not_require_sha_in_file(dsn: str, tmp_path: Path) -> None:
    body = _window("send_disconnects_token") + _window("nbd_disconnect_token")
    sha = _git_repo(tmp_path, {"drivers/block/nbd.c": body.encode()})
    repo = "sample-org/linux-stable"
    pin = "872117cdbfa6f5544dea9303a6fcc57262e40204"
    # import uses the git sha of tmp, not the pin string in the query
    rep = import_sources(
        dsn,
        [
            Source(
                repository=repo,
                commit_sha=sha,
                root=str(tmp_path),
                kind="upstream_code",
            )
        ],
        notes="v02-sha-" + tmp_path.name,
    )
    store = Store(dsn)
    out = store.search(
        corpus_id=rep["corpus_id"],
        mode="fts",
        limit=8,
        q=f"nbd_disconnect_token send_disconnects_token drivers/block/nbd.c {pin}",
    )
    assert any(h["path"] == "drivers/block/nbd.c" for h in out["hits"])


def test_eval_ok_is_not_relevance(dsn: str, tmp_path: Path) -> None:
    sha = _git_repo(
        tmp_path,
        {"experiments/demo-retries/NBD-BURST-2026-10-24.md": b"nbd_disconnect mention\n"},
    )
    repo = "fixture/research-docs"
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
        notes="v02-eval-" + tmp_path.name,
    )
    store = Store(dsn)
    questions = [
        {
            "id": "upstream-nbd-disconnect",
            "target_kind": "source",
            "query": "nbd_disconnect send_disconnects drivers/block/nbd.c",
            "repo_id": "linux-stable",
            "expect_paths": ["drivers/block/nbd.c"],
            "top_k": 8,
        }
    ]
    nbd = eval_nbd(store, rep["corpus_id"], questions)
    assert nbd["ok"] is True
    assert nbd["citation_ok"] is True
    assert nbd["relevance_ok"] is False
    assert nbd["results"][0]["ok"] is True
    assert nbd["results"][0]["relevance_ok"] is False
    golden = eval_set(
        store,
        rep["corpus_id"],
        [
            {
                "id": "h-miss",
                "kind": "semantic",
                "query": "nbd_disconnect",
                "repo_id": "linux-stable",
                "expect_paths": ["drivers/block/nbd.c"],
                "top_k": 8,
            }
        ],
    )
    assert golden["ok"] is True
    assert golden["relevance_ok"] is False
    decision = promote_ready(
        citation={"ok": True, "citation_ok": 1, "chunks": 1},
        holdout=golden,
        nbd=nbd,
        distributed={"ok": True},
    )
    assert decision["promote_ready"] is False
    assert decision["rca_closed"] is False


def test_one_letter_query_rejected(dsn: str, tmp_path: Path) -> None:
    sha = _git_repo(tmp_path, {"docs/a.txt": b"alpha unique token zebra\n"})
    rep = import_sources(
        dsn,
        [
            Source(
                repository="rnd/test-one-letter",
                commit_sha=sha,
                root=str(tmp_path),
                kind="research_doc",
            )
        ],
        notes="v02-one-" + tmp_path.name,
    )
    store = Store(dsn)
    with pytest.raises(KsError) as ei:
        store.search(corpus_id=rep["corpus_id"], mode="fts", limit=8, q="c")
    assert ei.value.code == "invalid_request"
