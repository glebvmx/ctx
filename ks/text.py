from __future__ import annotations

import hashlib
import re

from ks.errors import KsError

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def require_sha(sha: str) -> str:
    s = (sha or "").lower()
    if not _SHA_RE.fullmatch(s):
        raise KsError("invalid_request", "commit_sha must be 40 lowercase hex")
    return s


def decode_utf8_text(raw: bytes) -> str:
    if b"\x00" in raw:
        raise KsError("unsupported_blob", "NUL in blob")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise KsError("unsupported_blob", "not strict UTF-8") from exc
    if "\x00" in text:
        raise KsError("unsupported_blob", "NUL in decoded text")
    return text


def split_source_lines(text: str) -> list[str]:
    if text == "":
        return []
    return text.splitlines()


def slice_lines(lines: list[str], start_line: int, end_line: int) -> str:
    n = len(lines)
    if (
        not isinstance(start_line, int)
        or not isinstance(end_line, int)
        or start_line < 1
        or end_line < start_line
        or end_line > n
    ):
        raise KsError("invalid_range", f"{start_line}-{end_line} vs {n} lines")
    return "\n".join(lines[start_line - 1 : end_line])


def content_hash(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def citation_str(
    repository: str, path: str, start_line: int, end_line: int, commit_sha: str
) -> str:
    span = str(start_line) if start_line == end_line else f"{start_line}-{end_line}"
    return f"{repository}:{path}:{span}@{commit_sha}"


def safe_git_path(path: str) -> str:
    if not path or path.startswith("/") or path.startswith("./"):
        raise KsError("invalid_request", f"bad path {path!r}")
    parts = path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise KsError("invalid_request", f"bad path {path!r}")
    return path
