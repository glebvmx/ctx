from ks.text import content_hash, slice_lines, split_source_lines
from ks.errors import KsError
import pytest


def test_splitlines_drops_trailing_newline() -> None:
    assert split_source_lines("hello\nworld\n") == ["hello", "world"]
    assert split_source_lines("hello\nworld") == ["hello", "world"]
    assert split_source_lines("") == []


def test_slice_and_hash_match_spec_example() -> None:
    body = "illustrative-only, not a git blob"
    assert content_hash(body) == (
        "18907519dca04a5b74a810a8e5ecec3c58ac93115ee2a6aecb532261c37098da"
    )
    lines = split_source_lines(body + "\n")
    assert slice_lines(lines, 1, 1) == body


def test_invalid_range() -> None:
    with pytest.raises(KsError) as ei:
        slice_lines(["a"], 1, 2)
    assert ei.value.code == "invalid_range"
