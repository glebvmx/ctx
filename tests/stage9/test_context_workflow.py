"""Unit tests for context workflow three-way merge / finish OCC (no live HTTP)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from ks.context_workflow import (
    BodyLimitError,
    ContextConflict,
    ContextWorkflow,
    Session,
    SessionFileConflict,
    UnresolvedMergeConflict,
    apply_context_patch,
    default_session_path,
    load_session_file,
    save_session_file,
    three_way_merge_context,
    validate_body_bounds,
)


@pytest.fixture(autouse=True)
def private_files(tmp_path, monkeypatch):
    monkeypatch.setattr("ks.context_workflow.LOCAL_HANDOFF_DIR", tmp_path / "handoff")
    monkeypatch.setattr("ks.context_workflow.SESSION_DIR", tmp_path / "sessions")


def _wf() -> ContextWorkflow:
    return ContextWorkflow(
        base="https://example.test",
        namespace="example",
        environment="stage",
        token="test-token-not-real",
        retries=1,
    )


def test_three_way_different_fields_auto_merges() -> None:
    base = {"progress": "p0", "next_action": "n0", "goal": "g"}
    remote = {"progress": "writer-b", "next_action": "n0", "goal": "g"}
    patch = {"next_action": "writer-a"}
    out, conflicts = three_way_merge_context(base, remote, patch)
    assert conflicts == []
    assert out["progress"] == "writer-b"
    assert out["next_action"] == "writer-a"
    assert out["goal"] == "g"


def test_three_way_same_field_conflict_preserves_caller_duty() -> None:
    base = {"progress": "p0"}
    remote = {"progress": "writer-b"}
    patch = {"progress": "writer-a"}
    out, conflicts = three_way_merge_context(base, remote, patch)
    assert conflicts == ["progress"]
    assert out["progress"] == "writer-b"  # remote untouched in result skeleton


def test_three_way_identical_values_ok() -> None:
    base = {"progress": "p0"}
    remote = {"progress": "same"}
    patch = {"progress": "same"}
    out, conflicts = three_way_merge_context(base, remote, patch)
    assert conflicts == []
    assert out["progress"] == "same"


def test_observed_vs_observed_divergence_is_conflict() -> None:
    base = {
        "confirmed_state": {
            "kind": "observed",
            "value": {"active": "a"},
            "evidence_refs": ["e0"],
        }
    }
    remote = {
        "confirmed_state": {
            "kind": "observed",
            "value": {"active": "b"},
            "evidence_refs": ["e1"],
        }
    }
    patch = {
        "confirmed_state": {
            "kind": "observed",
            "value": {"active": "c"},
            "evidence_refs": ["e2"],
        }
    }
    _, conflicts = three_way_merge_context(base, remote, patch)
    assert conflicts == ["confirmed_state"]


def test_local_only_change_when_remote_unchanged() -> None:
    base = {"progress": "p0", "next_action": "n0"}
    remote = dict(base)
    patch = {"progress": "p1"}
    out, conflicts = three_way_merge_context(base, remote, patch)
    assert conflicts == []
    assert out == {"progress": "p1", "next_action": "n0"}


def test_decisions_over_limit_no_silent_truncate() -> None:
    decisions = [{"summary": f"d{i}", "evidence_refs": []} for i in range(33)]
    with pytest.raises(BodyLimitError, match="decisions"):
        validate_body_bounds({"decisions": decisions})
    with pytest.raises(BodyLimitError):
        apply_context_patch({}, {"decisions": decisions})
    with pytest.raises(BodyLimitError):
        three_way_merge_context({}, {}, {"decisions": decisions})


def test_finish_auto_merges_non_overlapping_after_409() -> None:
    wf = _wf()
    base_body = {"progress": "p0", "next_action": "n0", "goal": "g"}
    session = Session(
        namespace="example",
        environment="stage",
        base=wf.base,
        revision=1,
        body=dict(base_body),
    )
    remote_after = {"progress": "remote-progress", "next_action": "n0", "goal": "g"}
    puts: list[dict[str, Any]] = []

    def put_context(*, expected_revision: int, body: dict[str, Any], evidence=None):
        puts.append({"expected_revision": expected_revision, "body": dict(body)})
        if len(puts) == 1:
            raise ContextConflict("stale")
        assert body["progress"] == "remote-progress"
        assert body["next_action"] == "local-next"
        return {"revision": 3, "body": body, "author": "t", "updated_at": "now"}

    wf.put_context = put_context  # type: ignore[method-assign]
    wf.read_context = MagicMock(  # type: ignore[method-assign]
        return_value={"revision": 2, "body": remote_after}
    )
    out = wf.finish(session, patch={"next_action": "local-next"}, max_conflict_retries=3)
    assert out.revision == 3
    assert out.body["progress"] == "remote-progress"
    assert out.body["next_action"] == "local-next"
    assert len(puts) == 2


def test_finish_same_field_conflict_no_put_over_remote() -> None:
    wf = _wf()
    base_body = {"progress": "p0", "next_action": "n0"}
    session = Session(
        namespace="example",
        environment="stage",
        base=wf.base,
        revision=1,
        body=dict(base_body),
    )
    remote_after = {"progress": "remote-wins", "next_action": "n0"}
    puts: list[dict[str, Any]] = []

    def put_context(*, expected_revision: int, body: dict[str, Any], evidence=None):
        puts.append({"expected_revision": expected_revision, "body": dict(body)})
        raise ContextConflict("stale")

    wf.put_context = put_context  # type: ignore[method-assign]
    wf.read_context = MagicMock(  # type: ignore[method-assign]
        return_value={"revision": 2, "body": remote_after}
    )
    with pytest.raises(UnresolvedMergeConflict) as ei:
        wf.finish(session, patch={"progress": "local-stale"}, max_conflict_retries=3)
    assert ei.value.conflicts == ["progress"]
    assert ei.value.remote["body"]["progress"] == "remote-wins"
    assert ei.value.handoff_path is not None
    assert ei.value.handoff_path.is_file()
    # Only the initial stale PUT — never a second PUT that would overwrite remote.
    assert len(puts) == 1
    assert puts[0]["body"]["progress"] == "local-stale"


def test_finish_bounded_retry_gives_up() -> None:
    wf = _wf()
    session = Session(
        namespace="example",
        environment="stage",
        base=wf.base,
        revision=1,
        body={"progress": "p0"},
    )
    puts = 0

    def put_context(*, expected_revision: int, body: dict[str, Any], evidence=None):
        nonlocal puts
        puts += 1
        raise ContextConflict("always")

    wf.put_context = put_context  # type: ignore[method-assign]
    # Remote always matches base for patched field so three-way would succeed —
    # but every PUT 409s; ensure we stop after bounded retries.
    wf.read_context = MagicMock(  # type: ignore[method-assign]
        return_value={"revision": 1, "body": {"progress": "p0"}}
    )
    with pytest.raises(ContextConflict, match="gave up"):
        wf.finish(session, patch={"progress": "p1"}, max_conflict_retries=2)
    assert puts == 3  # initial + 2 retries


def test_verify_citation_ok_and_mismatch() -> None:
    hit = {
        "repository": "r",
        "commit_sha": "abc",
        "path": "p",
        "start_line": 1,
        "end_line": 2,
        "content_hash": "h1",
        "citation": "r:p:1-2@abc",
    }
    frag = dict(hit)
    ok = ContextWorkflow.verify_citation(hit=hit, fragment=frag)
    assert ok["verified"] is True
    assert ok["mismatches"] == []

    bad = dict(hit)
    bad["content_hash"] = "other"
    fail = ContextWorkflow.verify_citation(hit=hit, fragment=bad)
    assert fail["verified"] is False
    assert "content_hash" in fail["mismatches"]


def test_verify_citation_refuses_empty_hash() -> None:
    hit = {"repository": "r", "content_hash": None, "citation": "c"}
    frag = {"repository": "r", "content_hash": None, "citation": "c"}
    out = ContextWorkflow.verify_citation(hit=hit, fragment=frag)
    assert out["verified"] is False


def test_session_persist_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "ks.context_workflow.SESSION_DIR", tmp_path / "sessions"
    )
    session = Session(
        namespace="example",
        environment="stage",
        base="https://example.test",
        revision=9,
        body={"goal": "g", "progress": "p"},
        corpus_id="ks-c-pinned",
        previous_corpus_id="ks-c-prev",
    )
    path = save_session_file(session)
    assert path == default_session_path("example", "stage", session.session_id)
    assert path.is_file()
    loaded = load_session_file(path)
    assert loaded.corpus_id == "ks-c-pinned"
    assert loaded.previous_corpus_id == "ks-c-prev"
    assert loaded.revision == 9
    assert "Bearer" not in path.read_text(encoding="utf-8")
    assert "token" not in path.read_text(encoding="utf-8").lower()


def test_concurrent_handoffs_same_second_preserve_all_intents(monkeypatch):
    monkeypatch.setattr("ks.context_workflow.time.strftime", lambda *args: "same-second")
    session = Session("example", "stage", "https://example.test", 3, {})
    with ThreadPoolExecutor(max_workers=8) as pool:
        paths = list(pool.map(lambda i: _wf().save_local_handoff(
            session, patch={"progress": str(i)}, reason="offline"), range(20)))
    assert len(set(paths)) == 20
    assert {json.loads(p.read_text())["pending_patch"]["progress"] for p in paths} == {str(i) for i in range(20)}
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in paths)


def test_default_sessions_are_independent_and_begin_cannot_overwrite(tmp_path):
    a = Session("example", "stage", "https://example.test", 3, {})
    b = Session("example", "stage", "https://example.test", 3, {})
    pa, pb = save_session_file(a), save_session_file(b)
    assert pa != pb
    with pytest.raises(SessionFileConflict):
        save_session_file(b, pa)
    assert load_session_file(pa).session_id == a.session_id


def test_late_writer_preserves_newer_session_and_recovers_own_state(tmp_path):
    path = save_session_file(Session("example", "stage", "https://example.test", 3, {}))
    a, b = load_session_file(path), load_session_file(path)
    b.revision, b.body = 8, {"progress": "new"}
    save_session_file(b, path)
    a.body = {"progress": "late"}
    with pytest.raises(SessionFileConflict):
        save_session_file(a, path)
    assert load_session_file(path).revision == 8
    recovery = list(path.parent.glob("*-recovery-*.json"))
    assert len(recovery) == 1
    assert load_session_file(recovery[0]).body == {"progress": "late"}


def test_failed_atomic_replace_keeps_readable_previous_session(monkeypatch):
    path = save_session_file(Session("example", "stage", "https://example.test", 3, {}))
    original = path.read_bytes()
    session = load_session_file(path)
    session.revision = 4
    def fail(*args):
        raise OSError("injected publish failure")
    monkeypatch.setattr("ks.context_workflow.os.replace", fail)
    with pytest.raises(OSError):
        save_session_file(session, path)
    assert path.read_bytes() == original


def test_legacy_session_reads_and_upgrades_atomically(tmp_path):
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps({"namespace": "example", "environment": "stage", "revision": 1, "body": {}}))
    session = load_session_file(path)
    save_session_file(session, path)
    assert load_session_file(path).session_id == session.session_id


def test_crash_during_put_leaves_recoverable_intent(tmp_path):
    wf = _wf()
    def crash(**kwargs):
        raise KeyboardInterrupt()
    wf.put_context = crash
    with pytest.raises(KeyboardInterrupt):
        wf.finish(Session("example", "stage", wf.base, 3, {}), patch={"progress": "pending"})
    pending = list((tmp_path / "handoff").glob("*.json"))
    assert len(pending) == 1
    data = json.loads(pending[0].read_text())
    assert data["pending_patch"] == {"progress": "pending"}
    assert data["reason"] == "write_outcome_unknown"


def test_refresh_context_keeps_pin() -> None:
    wf = _wf()
    session = Session(
        namespace="example",
        environment="stage",
        base=wf.base,
        revision=1,
        body={"progress": "old"},
        corpus_id="ks-c-pinned",
        previous_corpus_id="ks-c-prev",
    )
    wf.read_context = MagicMock(  # type: ignore[method-assign]
        return_value={
            "revision": 5,
            "body": {"progress": "new"},
            "author": "a",
            "updated_at": "t",
        }
    )
    out = wf.refresh_context_keep_pin(session)
    assert out.revision == 5
    assert out.body["progress"] == "new"
    assert out.corpus_id == "ks-c-pinned"
    assert out.previous_corpus_id == "ks-c-prev"


def test_search_refuses_active_corpus_id() -> None:
    wf = _wf()
    with pytest.raises(RuntimeError, match="refuse corpus_id=active"):
        wf.search(corpus_id="active", q="x")
    with pytest.raises(RuntimeError, match="corpus_id required"):
        wf.get_chunk(corpus_id="", chunk_id="c1")


def test_checkpoint_without_corpus(tmp_path, monkeypatch):
    from ks.context_workflow import _main

    wf = _wf()
    monkeypatch.setattr("ks.context_workflow._workflow_from_args", lambda args: wf)
    monkeypatch.setattr(wf, "put_context", lambda **kwargs: {"revision": 1, "body": kwargs["body"]})
    session = Session(base=wf.base, namespace="example", environment="stage", revision=0, body={})
    path = tmp_path / "empty.json"
    save_session_file(session, path)
    args = ["--environment", "stage"]
    assert _main(args + ["checkpoint", "--session", str(path), "--progress", "ready"]) == 0
    assert load_session_file(path).body["progress"] == "ready"
    assert _main(args + ["search", "--session", str(path), "--q", "example"]) == 2


def test_russian_search_preserves_anchor_and_pin(tmp_path, monkeypatch, capsys):
    from ks.context_workflow import _main

    wf = _wf()
    session = Session(base=wf.base, namespace="example", environment="stage",
                      revision=0, body={}, corpus_id="ks-c-fixture")
    path = tmp_path / "ru.json"
    save_session_file(session, path)
    monkeypatch.setattr("ks.context_workflow._workflow_from_args", lambda args: wf)
    search = MagicMock(return_value={"hits": []})
    monkeypatch.setattr(wf, "search", search)
    command = ["--environment", "stage", "search", "--session", str(path)]

    query = "Где подключается сокет в NBD_SET_SOCK?"
    assert _main(command + ["--q", query]) == 0
    search.assert_called_once_with(corpus_id="ks-c-fixture", q=query, mode="fts", limit=8)
    assert "translation" not in json.loads(capsys.readouterr().out)

    search.reset_mock()
    assert _main(command + ["--q", query, "--translate-ru"]) == 0
    search.assert_called_once_with(corpus_id="ks-c-fixture", q="NBD_SET_SOCK socket", mode="fts", limit=8)
    assert json.loads(capsys.readouterr().out)["translation"] == "glossary"


def test_russian_translation_unavailable_reports_fallback(tmp_path, monkeypatch, capsys):
    from ks.context_workflow import _main

    wf = _wf()
    session = Session(base=wf.base, namespace="example", environment="stage",
                      revision=0, body={}, corpus_id="ks-c-fixture")
    path = tmp_path / "ru.json"
    save_session_file(session, path)
    monkeypatch.setattr("ks.context_workflow._workflow_from_args", lambda args: wf)
    search = MagicMock(return_value={"hits": []})
    monkeypatch.setattr(wf, "search", search)
    command = ["--environment", "stage", "search", "--session", str(path),
               "--translate-ru"]

    assert _main(command + ["--q", "Где это написано"]) == 2
    search.assert_not_called()
    assert json.loads(capsys.readouterr().out)["error"] == "translation_unavailable"

    assert _main(command + ["--q", "Где это в `include/uapi/linux/nbd.h`?"]) == 0
    search.assert_called_once_with(corpus_id="ks-c-fixture", q="include/uapi/linux/nbd.h", mode="fts", limit=8)
    assert json.loads(capsys.readouterr().out)["translation"] == "anchors"


def test_russian_query_keeps_identifier_and_path_prefixes():
    from ks.query_ru import prepare_ru_query

    anchors = "_do_setsock __init__ /usr/lib/ks/store.py ./drivers/block/nbd.c ../include/block/nbd.h ~/.config/ctx"
    query, method = prepare_ru_query("Где находится " + anchors + "?")
    assert query == anchors
    assert method == "anchors"


def test_russian_query_does_not_treat_preposition_as_kubernetes_term():
    from ks.query_ru import TranslationUnavailable, prepare_ru_query

    with pytest.raises(TranslationUnavailable):
        prepare_ru_query("Проверка под нагрузкой")
    assert prepare_ru_query("Что делает планировщик для пода?") == ("scheduler pod", "glossary")


def test_session_migration_preserves_data_and_detects_mixed_namespace(tmp_path):
    from ks.migrate_namespace import migrate_sessions

    legacy = tmp_path / "session.json"
    payload = {
        "session": {
            "workspace": "sample",
            "environment": "stage",
            "revision": 12,
            "session_id": "previous-session",
            "body": {"progress": "keep this"},
            "notes": ["evidence"],
        }
    }
    legacy.write_text(json.dumps(payload))
    conflict = tmp_path / "mixed.json"
    conflict.write_text(json.dumps({"namespace": "other", "workspace": "sample"}))
    with pytest.raises(ValueError, match="conflicting session namespace"):
        migrate_sessions(tmp_path)
    assert json.loads(legacy.read_bytes()) == payload
    conflict.unlink()
    assert migrate_sessions(tmp_path) == 1
    assert migrate_sessions(tmp_path) == 0
    expected = payload["session"]
    expected["namespace"] = expected.pop("workspace")
    assert json.loads(legacy.read_bytes()) == payload
    assert load_session_file(legacy).session_id == "previous-session"
