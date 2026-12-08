from __future__ import annotations

from ks import WINDOW
from ks.text import content_hash, slice_lines, split_source_lines


def line_windows(text: str) -> list[tuple[int, int, str, str]]:
    """Return (start, end, body, content_hash) covering every line."""
    lines = split_source_lines(text)
    n = len(lines)
    if n == 0:
        return []
    out: list[tuple[int, int, str, str]] = []
    start = 1
    while start <= n:
        end = min(n, start + WINDOW - 1)
        body = slice_lines(lines, start, end)
        out.append((start, end, body, content_hash(body)))
        start = end + 1
    return out
