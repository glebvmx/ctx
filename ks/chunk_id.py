"""Stable, decodeable chunk ids. Not a grant — callers still need corpus ACL."""

from __future__ import annotations

import base64
import json
from typing import Any

from ks.errors import KsError


def encode_chunk_id(
    *,
    repository: str,
    commit_sha: str,
    path: str,
    start_line: int,
    end_line: int,
) -> str:
    raw = json.dumps(
        {
            "commit_sha": commit_sha,
            "end_line": end_line,
            "path": path,
            "repository": repository,
            "start_line": start_line,
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_chunk_id(chunk_id: str) -> dict[str, Any]:
    if not chunk_id:
        raise KsError("invalid_request", "chunk_id required")
    pad = "=" * ((4 - len(chunk_id) % 4) % 4)
    try:
        raw = base64.urlsafe_b64decode(chunk_id + pad)
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, json.JSONDecodeError) as exc:
        raise KsError("invalid_request", "chunk_id") from exc
    try:
        return {
            "repository": str(data["repository"]),
            "commit_sha": str(data["commit_sha"]),
            "path": str(data["path"]),
            "start_line": int(data["start_line"]),
            "end_line": int(data["end_line"]),
        }
    except (KeyError, TypeError, ValueError) as exc:
        raise KsError("invalid_request", "chunk_id") from exc
