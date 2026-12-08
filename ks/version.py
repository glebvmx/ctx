"""Running code identity. Not a retrieval corpus id."""

from __future__ import annotations

import os
from pathlib import Path

from ks import CHUNKER_VERSION, INDEXER_VERSION, PARSER_VERSION, RETRIEVAL_VERSION

ROOT = Path(__file__).resolve().parent.parent
COMMIT_FILE = ROOT / ".ks-commit"


def read_commit() -> str:
    env = (os.environ.get("KS_COMMIT") or "").strip()
    if env:
        return env
    try:
        text = COMMIT_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"
    return text or "unknown"


def payload() -> dict[str, str]:
    req = ROOT / "requirements.txt"
    req_text = ""
    try:
        req_text = req.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return {
        "ok": True,
        "commit": read_commit(),
        "indexer_version": INDEXER_VERSION,
        "parser_version": PARSER_VERSION,
        "chunker_version": CHUNKER_VERSION,
        "retrieval_version": RETRIEVAL_VERSION,
        "requirements": req_text,
        "environment_note": (
            "commit is the git SHA of this release directory (git archive). "
            "Python packages come from this release's pinned requirements.txt "
            "inside its venv. Marker does not pin CPython or the OS."
        ),
    }
