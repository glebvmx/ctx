"""FTS for ks-retr-pg-fts-0.6. Not a client-selectable dialect."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Optional

from ks.errors import KsError
from ks.http_observability import no_searchable_tokens, phase

# PostgreSQL default parser: underscore is a blank, not a letter.
# asciiword/numword ≈ [A-Za-z0-9]+. Do not keep '_' inside a scoring token.
WORD_RE = re.compile(r"[A-Za-z0-9]{2,}")
IDENT_RE = re.compile(r"[A-Za-z0-9_]+")
PATH_SPLIT = re.compile(r"[^a-z0-9]+")
PATHISH_RE = re.compile(
    r"(?:[A-Za-z0-9_.-]+/)+\.?[A-Za-z0-9_.-]+|[A-Za-z0-9_-]+\.[A-Za-z][A-Za-z0-9]*"
)
GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
CONTENT_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
SHA_WEIGHT = 0.15
# Exact 64-hex content digests in the query should dominate over generic
# "sha256"/"helper" noise when a larger tree (e.g. qemu) is added.
CONTENT_HASH_BONUS = 2.0
WORD_WEIGHT = 1.0
PER_TOKEN_LIMIT = 400


def query_tokens(q: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for m in WORD_RE.finditer((q or "").lower()):
        tok = m.group(0)
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def token_weight(tok: str) -> float:
    return SHA_WEIGHT if GIT_SHA_RE.fullmatch(tok) else WORD_WEIGHT


def probe_strings(q: str) -> list[str]:
    """Strings passed to to_tsquery('simple', …). SHA-40 is never a probe
    when any other token exists (optional locator). Underscore runs become
    PG phrases (lock_config → lock <-> config)."""
    raw = (q or "").lower()
    words = query_tokens(raw)
    content = [t for t in words if not GIT_SHA_RE.fullmatch(t)]
    out: list[str] = []
    seen: set[str] = set()

    def add(s: str) -> None:
        if s and s not in seen and not GIT_SHA_RE.fullmatch(s):
            seen.add(s)
            out.append(s)

    for m in IDENT_RE.finditer(raw):
        t = m.group(0)
        if "_" in t and len(t) >= 3:
            add(t)
    for t in content:
        if _specific_token(t):
            add(t)
    if out:
        return out
    if content:
        return content
    return words


def candidate_tokens(tokens: list[str]) -> list[str]:
    """Backward-compatible helper: probe list from already-split words."""
    q = " ".join(tokens)
    return probe_strings(q)


def or_tsquery(tokens: list[str]) -> str:
    if not tokens:
        raise KsError("invalid_request", "q has no searchable tokens")
    return " | ".join(tokens)


def pathish_tokens(q: str) -> list[str]:
    """Path-shaped spans in the query only (foo/bar or nbd.c), not every word."""
    out: list[str] = []
    seen: set[str] = set()
    for m in PATHISH_RE.finditer(q or ""):
        for tok in query_tokens(re.sub(r"[/.:]", " ", m.group(0))):
            if tok not in seen and not GIT_SHA_RE.fullmatch(tok):
                seen.add(tok)
                out.append(tok)
    return out


def _specific_token(tok: str) -> bool:
    if not tok or GIT_SHA_RE.fullmatch(tok):
        return False
    if len(tok) >= 8:
        return True
    return any(c.isalpha() for c in tok) and any(c.isdigit() for c in tok)


def path_locator_tokens(q: str) -> list[str]:
    """Path overlap uses path-shaped spans and specific tokens, not 'domain'."""
    out: list[str] = []
    seen: set[str] = set()

    def add(tok: str) -> None:
        if tok and tok not in seen and not GIT_SHA_RE.fullmatch(tok):
            seen.add(tok)
            out.append(tok)

    for tok in pathish_tokens(q):
        add(tok)
    for tok in query_tokens(q):
        if _specific_token(tok):
            add(tok)
    return out


def query_git_shas(q: str) -> list[str]:
    return [t for t in query_tokens(q) if GIT_SHA_RE.fullmatch(t)]


def query_content_hashes(q: str) -> list[str]:
    return [t for t in query_tokens(q) if CONTENT_HASH_RE.fullmatch(t)]


def path_frac(path: str, tokens: list[str]) -> float:
    if not tokens:
        return 0.0
    parts = [p for p in PATH_SPLIT.split(path.lower()) if len(p) >= 2]
    if not parts:
        return 0.0
    tokset = set(tokens)
    return sum(1 for p in parts if p in tokset) / len(parts)


def fts_search_plain(
    conn: Any, *, corpus_id: str, q: str, limit: int
) -> list[dict[str, Any]]:
    """0.1 comparison helper: plainto_tsquery AND-in-one-chunk. Not production."""
    rows = conn.execute(
        """
        SELECT corpus_id, repository, commit_sha, path, start_line, end_line,
               symbol, content_hash,
               ts_rank(body_tsv, plainto_tsquery('simple', %s)) AS score
        FROM chunks
        WHERE corpus_id=%s AND body_tsv @@ plainto_tsquery('simple', %s)
        ORDER BY score DESC, repository ASC, path ASC,
                 start_line ASC, end_line ASC
        LIMIT %s
        """,
        (q, corpus_id, q, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def _fetchall(conn: Any, name: str, sql: str, params: tuple) -> list:
    with phase(name):
        return conn.execute(sql, params).fetchall()


def fts_search(
    conn: Any,
    *,
    corpus_id: str,
    q: str,
    limit: int,
    stats: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    tokens = query_tokens(q)
    probes = probe_strings(q)
    if not probes:
        no_searchable_tokens()
        raise KsError("invalid_request", "q has no searchable tokens")
    score_tokens: list[str] = []
    seen_tok: set[str] = set()
    for t in list(probes) + [t for t in tokens if not GIT_SHA_RE.fullmatch(t)]:
        if t not in seen_tok:
            seen_tok.add(t)
            score_tokens.append(t)
    if not score_tokens:
        score_tokens = tokens

    probe_rows: dict[tuple[Any, ...], dict[str, Any]] = {}
    for p in probes:
        rows = _fetchall(
            conn, "candidate",
            """
            SELECT corpus_id, repository, commit_sha, path, start_line, end_line,
                   symbol, content_hash,
                   ts_rank(body_tsv, to_tsquery('simple', %s)) AS chunk_rank
            FROM chunks
            WHERE corpus_id=%s AND body_tsv @@ to_tsquery('simple', %s)
            ORDER BY chunk_rank DESC, repository ASC, path ASC,
                     start_line ASC, end_line ASC
            LIMIT %s
            """,
            (p, corpus_id, p, PER_TOKEN_LIMIT),
        )
        for r in rows:
            key = (
                r["repository"],
                r["commit_sha"],
                r["path"],
                r["start_line"],
                r["end_line"],
            )
            row = probe_rows.get(key)
            if row is None:
                d = dict(r)
                d["probe_hits"] = 1
                probe_rows[key] = d
            else:
                row["probe_hits"] += 1
                row["chunk_rank"] = max(float(row["chunk_rank"] or 0), float(r["chunk_rank"] or 0))
    if stats is not None:
        stats["probes"] = probes
        stats["score_tokens"] = score_tokens
        stats["n_probe_rows"] = len(probe_rows)
        stats["body_bytes"] = 0
    if not probe_rows:
        return []

    files = {(r["repository"], r["commit_sha"], r["path"]) for r in probe_rows.values()}
    file_rows = list(files)
    file_toks: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    if score_tokens and file_rows:
        found = _fetchall(
            conn, "file_scoring",
            """
            SELECT c.repository, c.commit_sha, c.path, t.tok
            FROM unnest(%s::text[]) AS t(tok)
            JOIN chunks c
              ON c.corpus_id = %s
             AND c.body_tsv @@ to_tsquery('simple', t.tok)
             AND (c.repository, c.commit_sha, c.path) IN (
                 SELECT * FROM unnest(%s::text[], %s::text[], %s::text[])
                     AS f(repository, commit_sha, path)
             )
            GROUP BY c.repository, c.commit_sha, c.path, t.tok
            """,
            (
                score_tokens,
                corpus_id,
                [f[0] for f in file_rows],
                [f[1] for f in file_rows],
                [f[2] for f in file_rows],
            ),
        )
        for r in found:
            file_toks[(r["repository"], r["commit_sha"], r["path"])].add(r["tok"])
    if stats is not None:
        stats["n_files"] = len(file_rows)

    p_toks = path_locator_tokens(q)
    shas = query_git_shas(q)
    content_hashes = query_content_hashes(q)
    w_all = sum(token_weight(t) for t in score_tokens) or 1.0
    file_score: dict[tuple[str, str, str], float] = {}
    for key in files:
        present = file_toks.get(key, set())
        content = sum(token_weight(t) for t in score_tokens if t in present) / w_all
        sha_bonus = SHA_WEIGHT if (shas and key[1] in shas) else 0.0
        hash_bonus = CONTENT_HASH_BONUS * sum(1 for h in content_hashes if h in present)
        file_score[key] = (
            content + 0.15 * path_frac(key[2], p_toks) + sha_bonus + hash_bonus
        )

    span_list = list(probe_rows.values())
    chunk_toks: dict[tuple[Any, ...], int] = defaultdict(int)
    if score_tokens and span_list:
        found_c = _fetchall(
            conn, "chunk_scoring",
            """
            SELECT c.repository, c.commit_sha, c.path, c.start_line, c.end_line
            FROM unnest(%s::text[]) AS t(tok)
            JOIN chunks c
              ON c.corpus_id = %s
             AND c.body_tsv @@ to_tsquery('simple', t.tok)
             AND (c.repository, c.commit_sha, c.path, c.start_line, c.end_line) IN (
                 SELECT * FROM unnest(
                     %s::text[], %s::text[], %s::text[], %s::int[], %s::int[]
                 ) AS s(repository, commit_sha, path, start_line, end_line)
             )
            """,
            (
                score_tokens,
                corpus_id,
                [r["repository"] for r in span_list],
                [r["commit_sha"] for r in span_list],
                [r["path"] for r in span_list],
                [r["start_line"] for r in span_list],
                [r["end_line"] for r in span_list],
            ),
        )
        for r in found_c:
            chunk_toks[
                (
                    r["repository"],
                    r["commit_sha"],
                    r["path"],
                    r["start_line"],
                    r["end_line"],
                )
            ] += 1

    by_file: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in probe_rows.values():
        key = (r["repository"], r["commit_sha"], r["path"])
        span = (
            r["repository"],
            r["commit_sha"],
            r["path"],
            r["start_line"],
            r["end_line"],
        )
        chunk_rank = float(r.get("chunk_rank") or 0.0)
        ntok = chunk_toks.get(span, int(r.get("probe_hits") or 1))
        by_file[key].append(
            {
                **{k: v for k, v in r.items() if k != "probe_hits"},
                "score": file_score.get(key, 0.0) * 1000.0 + ntok * 10.0 + chunk_rank,
            }
        )
    for key in by_file:
        by_file[key].sort(key=lambda h: (-h["score"], h["start_line"], h["end_line"]))
    files_sorted = sorted(
        by_file.keys(),
        key=lambda k: (-file_score.get(k, 0.0), k[0], k[2]),
    )
    out: list[dict[str, Any]] = []
    rnd = 0
    while len(out) < limit:
        added = False
        for key in files_sorted:
            chunks = by_file[key]
            if rnd < len(chunks):
                out.append(chunks[rnd])
                added = True
                if len(out) >= limit:
                    break
        if not added:
            break
        rnd += 1
    return out
