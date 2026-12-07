from __future__ import annotations

import subprocess
from pathlib import Path

from ks.errors import KsError
from ks.text import require_sha, safe_git_path


def _git(root: Path, args: list[str], *, binary: bool = False) -> subprocess.CompletedProcess:
    # Root/CI may read mirrors owned by another unix user (git safe.directory).
    root = Path(root)
    return subprocess.run(
        ["git", "-c", f"safe.directory={root}", *args],
        cwd=root,
        capture_output=True,
        text=not binary,
        check=False,
    )


def _is_git_dir(root: Path) -> bool:
    if (root / ".git").exists():
        return True
    return (root / "HEAD").is_file() and (root / "objects").is_dir()


def ensure_commit(root: Path, sha: str) -> str:
    sha = require_sha(sha)
    root = Path(root)
    if not _is_git_dir(root):
        raise KsError("invalid_request", f"not a git checkout: {root}")
    r = _git(root, ["cat-file", "-t", sha])
    if r.returncode != 0 or (r.stdout or "").strip() != "commit":
        raise KsError("invalid_request", f"commit not found in {root}: {sha}")
    return sha


def list_blob_paths(root: Path, sha: str) -> list[str]:
    sha = ensure_commit(root, sha)
    r = _git(root, ["ls-tree", "-r", "-z", sha])
    if r.returncode != 0:
        raise KsError("invalid_request", f"ls-tree failed: {(r.stderr or '').strip()}")
    out: list[str] = []
    for rec in (r.stdout or "").split("\0"):
        if not rec.strip():
            continue
        # mode SP type SP sha TAB path
        try:
            meta, path = rec.split("\t", 1)
        except ValueError:
            continue
        parts = meta.split()
        if len(parts) >= 2 and parts[1] == "blob":
            out.append(path)
    return out


def read_blob_bytes(root: Path, sha: str, path: str) -> bytes:
    sha = ensure_commit(root, sha)
    path = safe_git_path(path)
    r = subprocess.run(
        ["git", "-c", f"safe.directory={root}", "cat-file", "blob", f"{sha}:{path}"],
        cwd=root,
        capture_output=True,
        check=False,
    )
    if r.returncode != 0:
        err = (r.stderr or b"").decode("utf-8", errors="replace").strip()
        raise KsError("unsupported_blob", f"missing blob {sha}:{path}: {err}")
    return r.stdout
